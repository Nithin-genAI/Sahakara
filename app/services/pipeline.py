"""End-to-end orchestrator tying Steps 1–6 together."""

# app/services/pipeline.py
import logging
import re
import tempfile
import uuid
from pathlib import Path
from typing import Optional

from app.schemas import ExtractedCaseRecord, SuspectDetails
from app.services.masking import check_ncrp_file_constraints, mask_sensitive_ids, sanitize_for_ncrp
from app.services.storage import (
    get_case,
    get_or_create_session,
    log_case_audit_event,
    persist_raw_evidence,
    save_session,
    upsert_case_record,
)
from app.services.stt_tts import SUPPORTED_TTS_LANGS, synthesize_speech, transcribe_audio
from app.services.validator import CORE_GOLDEN_HOUR_FIELDS, evaluate_ncrp_readiness
from app.services.vlm_extractor import draft_native_reply, extract_incident_single_pass

logger = logging.getLogger(__name__)

# Human-readable labels so Gnani TTS never reads raw schema keys aloud
FIELD_LABELS: dict[str, str] = {
    "incident_timestamp": "date and time of the incident",
    "incident_details": "brief description of what happened",
    "complainant_id_uri": "photo of your government ID",
    "media_uris": "screenshot or photo evidence",
    "bank_wallet_merchant": "bank or payment app name",
    "utr_number": "UTR or transaction reference number",
    "transaction_date": "date of the transaction",
    "monetary_loss": "amount lost",
}


def _humanize_fields(fields: list[str]) -> list[str]:
    return [FIELD_LABELS.get(f, f.replace("_", " ")) for f in fields]


def _compact_context(case_data: dict) -> dict:
    """Keep VLM context focused on extracted facts without noisy URI/hash arrays."""
    skip_keys = {"media_uris", "file_hashes", "ncrp_warnings", "missing_fields"}
    return {k: v for k, v in case_data.items() if k not in skip_keys and v not in (None, "", [], {})}


def _merge_suspect_details(existing: dict, incoming: dict) -> SuspectDetails:
    """Merge optional suspect details across turns without overwriting captured values."""
    merged = {**existing}
    for key in ("mobile_no", "email_id", "bank_account_no", "address", "photo_uri"):
        if incoming.get(key):
            merged[key] = incoming[key]
    merged["urls_or_handles"] = sorted(
        set(existing.get("urls_or_handles") or []) | set(incoming.get("urls_or_handles") or [])
    )
    merged["other_doc_uris"] = sorted(
        set(existing.get("other_doc_uris") or []) | set(incoming.get("other_doc_uris") or [])
    )
    return SuspectDetails(**merged)


async def process_intake_turn(
    chat_id: str,
    text_message: Optional[str] = None,
    audio_bytes: Optional[bytes] = None,
    audio_filename: str = "voice.ogg",
    image_bytes: Optional[bytes] = None,
    image_filename: str = "screenshot.jpg",
    raw_metadata: Optional[dict] = None,
) -> dict:
    """
    End-to-end Golden-Hour Intake Pipeline (Steps 1–6).
    Channel-agnostic: callable from Telegram webhook, Swagger test endpoint, or local script.
    """
    session = get_or_create_session(chat_id)
    case_id = session.get("case_id") or f"GH-{uuid.uuid4().hex[:8].upper()}"
    followup_count = session.get("followup_count", 0)
    history = list(session.get("history", []))
    existing_case = get_case(case_id) or {}

    media_uris = list(existing_case.get("media_uris", []))
    file_hashes = list(existing_case.get("file_hashes", []))
    ncrp_warnings = list(existing_case.get("ncrp_warnings", []))
    detected_lang = session.get("language", "en-IN")
    combined_text_parts = [text_message] if text_message else []
    latest_image_uri: Optional[str] = None

    # --- STEP 1: Non-Blocking Raw Capture (Chain of Custody) ---
    if audio_bytes:
        art = persist_raw_evidence(case_id, audio_bytes, audio_filename, "audio", raw_metadata or {})
        media_uris.append(art.storage_uri)
        file_hashes.append(art.file_hash)
        ncrp_warnings.extend(check_ncrp_file_constraints(audio_filename, len(audio_bytes), "evidence"))

    if image_bytes:
        art = persist_raw_evidence(case_id, image_bytes, image_filename, "image", raw_metadata or {})
        latest_image_uri = art.storage_uri
        media_uris.append(art.storage_uri)
        file_hashes.append(art.file_hash)

    if text_message and not audio_bytes and not image_bytes:
        persist_raw_evidence(
            case_id, text_message.encode("utf-8"), "message.txt", "text", raw_metadata or {}
        )

    # --- STEP 2: Multilingual STT (Chunk-Loop) & ID Masking ---
    if audio_bytes:
        suffix = Path(audio_filename).suffix or ".ogg"
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(audio_bytes)
            tmp_audio_path = tmp.name
        try:
            transcript, detected_lang = await transcribe_audio(tmp_audio_path)
            if transcript:
                combined_text_parts.append(transcript)
        finally:
            Path(tmp_audio_path).unlink(missing_ok=True)

    raw_text = "\n".join(combined_text_parts).strip()
    masked_text, found_id_types = mask_sensitive_ids(raw_text)

    # Single-pass VLM extraction (AMD Token Lab) with IST reference & turn history
    extracted = await extract_incident_single_pass(
        masked_transcript=masked_text or "See attached screenshot.",
        image_bytes_list=[image_bytes] if image_bytes else [],
        existing_context=_compact_context(existing_case),
        conversation_history=history[-6:],
    )
    vlm_lang = extracted.pop("detected_language", None)
    if audio_bytes is None and isinstance(vlm_lang, str) and vlm_lang in SUPPORTED_TTS_LANGS:
        detected_lang = vlm_lang

    all_masked_types = sorted(
        set(existing_case.get("masked_id_types_found", []))
        | set(found_id_types)
        | set(extracted.pop("_extra_masked_ids", []))
    )

    uploaded_img_type = extracted.pop("uploaded_image_type", None)
    complainant_id_uri = existing_case.get("complainant_id_uri")
    incoming_suspect = extracted.pop("suspect_details", None) or {}

    if image_bytes and latest_image_uri:
        if uploaded_img_type in {"national_id", "suspect_photo"}:
            if uploaded_img_type == "national_id":
                complainant_id_uri = latest_image_uri
            else:
                incoming_suspect["photo_uri"] = latest_image_uri
            ncrp_warnings.extend(check_ncrp_file_constraints(image_filename, len(image_bytes), uploaded_img_type))
        else:
            ncrp_warnings.extend(check_ncrp_file_constraints(image_filename, len(image_bytes), "evidence"))

    merged = {**existing_case}
    for key, val in extracted.items():
        if val is not None and val != "":
            merged[key] = val

    suspect_details = _merge_suspect_details(
        existing_case.get("suspect_details") or {}, incoming_suspect
    )

    record = ExtractedCaseRecord(
        case_id=case_id,
        category=merged.get("category", "other_cybercrime"),
        sub_category=merged.get("sub_category"),
        incident_timestamp=merged.get("incident_timestamp"),
        incident_details=merged.get("incident_details") or sanitize_for_ncrp(masked_text[:500]),
        complainant_id_type=merged.get("complainant_id_type"),
        complainant_id_uri=complainant_id_uri,
        bank_wallet_merchant=merged.get("bank_wallet_merchant"),
        utr_number=merged.get("utr_number"),
        transaction_date=merged.get("transaction_date") or merged.get("incident_timestamp"),
        monetary_loss=merged.get("monetary_loss"),
        media_uris=media_uris,
        file_hashes=file_hashes,
        suspect_details=suspect_details,
        detected_language=detected_lang,
        confidence=float(merged.get("confidence", 0.5)),
        masked_id_types_found=all_masked_types,
        ncrp_warnings=sorted(set(ncrp_warnings)),
    )

    # --- STEP 3: Adaptive NCRP Validation ---
    verdict = evaluate_ncrp_readiness(record, followup_count=followup_count)
    record.missing_fields = verdict.missing_mandatory
    record.ncrp_warnings = verdict.ncrp_warnings
    record.readiness_score = verdict.readiness_score

    # --- STEP 4: Draft Adaptive Native-Language Reply ---
    if verdict.route_to == "followup":
        record.status = "needs_followup"
        core_keys = CORE_GOLDEN_HOUR_FIELDS.get(record.category, ["incident_timestamp", "incident_details"])
        ask_fields = [f for f in core_keys if f in verdict.missing_mandatory] or ["incident_details"]
        ask_phrases = _humanize_fields(ask_fields)
        reply_text = await draft_native_reply(
            mode="followup",
            language_code=detected_lang,
            category=record.category,
            case_id=case_id,
            missing_phrases=ask_phrases,
            captured_summary=record.incident_details[:240],
        )
        history.append({"role": "user", "text": masked_text[:500]})
        history.append({"role": "assistant", "text": reply_text[:500]})
        save_session(
            chat_id,
            {
                "case_id": case_id,
                "followup_count": followup_count + 1,
                "language": detected_lang,
                "history": history[-6:],
            },
        )
    else:
        record.status = "manual_review" if verdict.route_to == "manual_review" else "ready_for_handoff"
        reply_text = await draft_native_reply(
            mode="handoff",
            language_code=detected_lang,
            category=record.category,
            case_id=case_id,
            missing_phrases=_humanize_fields(verdict.missing_mandatory),
        )
        save_session(chat_id, {})

    logger.info(
        "[Pipeline] case=%s lang=%s category=%s conf=%.2f route=%s missing=%s loop=%d reply_chars=%d",
        case_id,
        detected_lang,
        record.category,
        record.confidence,
        verdict.route_to,
        verdict.missing_mandatory,
        followup_count,
        len(reply_text),
    )

    # --- STEP 5: Persist Case & Audit Log BEFORE TTS ---
    saved_case = upsert_case_record(record)
    log_case_audit_event(
        case_id=case_id,
        event_type=f"turn_{verdict.route_to}",
        details={
            "loop": followup_count,
            "detected_language": detected_lang,
            "readiness_score": verdict.readiness_score,
            "missing_fields": verdict.missing_mandatory,
            "masked_id_types_found": all_masked_types,
            "has_audio": bool(audio_bytes),
            "has_image": bool(image_bytes),
        },
    )

    # --- STEP 6: Non-Blocking TTS (fallback to text reply if Gnani TTS fails) ---
    spoken_text = re.sub(r"\s*\(GH-[A-Z0-9]+\)\s*$", "", reply_text).strip()
    reply_audio: Optional[bytes] = None
    try:
        reply_audio = await synthesize_speech(spoken_text, language_code=detected_lang)
    except Exception:
        logger.warning("[TTS] Failed for case=%s lang=%s; falling back to text reply", case_id, detected_lang, exc_info=True)
        log_case_audit_event(case_id=case_id, event_type="tts_fallback", details={"language": detected_lang})

    return {
        "case": saved_case,
        "verdict": verdict.model_dump(),
        "reply_text": reply_text,
        "reply_audio_bytes": reply_audio,
    }
