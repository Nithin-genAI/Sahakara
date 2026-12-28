"""End-to-end orchestrator tying Steps 1–6 together."""

# app/services/pipeline.py
import tempfile
import uuid
from pathlib import Path
from typing import Optional

from app.schemas import ExtractedCaseRecord, SuspectDetails
from app.services.masking import check_ncrp_file_constraints, mask_sensitive_ids, sanitize_for_ncrp
from app.services.storage import (
    get_case,
    get_or_create_session,
    persist_raw_evidence,
    save_session,
    upsert_case_record,
)
from app.services.stt_tts import synthesize_speech, transcribe_audio
from app.services.validator import evaluate_ncrp_readiness
from app.services.vlm_extractor import draft_native_followup, extract_incident_single_pass


def _merge_suspect_details(existing: dict, incoming: dict) -> SuspectDetails:
    """Merge optional suspect details across turns without overwriting captured values."""
    merged_urls = sorted(
        set(existing.get("urls_or_handles") or []) | set(incoming.get("urls_or_handles") or [])
    )
    merged_docs = sorted(
        set(existing.get("other_doc_uris") or []) | set(incoming.get("other_doc_uris") or [])
    )
    merged = {**existing}
    for key in ("mobile_no", "email_id", "bank_account_no", "address", "photo_uri"):
        if incoming.get(key):
            merged[key] = incoming[key]
    merged["urls_or_handles"] = merged_urls
    merged["other_doc_uris"] = merged_docs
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

    # --- STEP 2: Multilingual STT (Auto-Detect + Chunk/Batch) & ID Masking ---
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

    # Single-pass VLM extraction (AMD Token Lab)
    extracted = await extract_incident_single_pass(
        masked_transcript=masked_text or "See attached screenshot.",
        image_bytes_list=[image_bytes] if image_bytes else [],
        existing_context=existing_case,
    )
    all_masked_types = sorted(
        set(existing_case.get("masked_id_types_found", []))
        | set(found_id_types)
        | set(extracted.pop("_extra_masked_ids", []))
    )

    # Auto-route uploaded image URI based on VLM classification + check NCRP file caps
    uploaded_img_type = extracted.pop("uploaded_image_type", None)
    complainant_id_uri = existing_case.get("complainant_id_uri")
    incoming_suspect = extracted.pop("suspect_details", None) or {}

    if image_bytes and latest_image_uri:
        if uploaded_img_type == "national_id":
            complainant_id_uri = latest_image_uri
            ncrp_warnings.extend(check_ncrp_file_constraints(image_filename, len(image_bytes), "national_id"))
        elif uploaded_img_type == "suspect_photo":
            incoming_suspect["photo_uri"] = latest_image_uri
            ncrp_warnings.extend(check_ncrp_file_constraints(image_filename, len(image_bytes), "suspect_photo"))
        else:
            ncrp_warnings.extend(check_ncrp_file_constraints(image_filename, len(image_bytes), "evidence"))

    # Merge flat fields safely across turns
    merged = {**existing_case}
    for key, val in extracted.items():
        if val is not None and val != "":
            merged[key] = val

    suspect_details = _merge_suspect_details(
        existing_case.get("suspect_details") or {}, incoming_suspect
    )

    fallback_details = sanitize_for_ncrp(masked_text[:500])
    record = ExtractedCaseRecord(
        case_id=case_id,
        category=merged.get("category", "other_cybercrime"),
        sub_category=merged.get("sub_category"),
        incident_timestamp=merged.get("incident_timestamp"),
        incident_details=merged.get("incident_details") or fallback_details,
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

    # --- STEP 3: Soft NCRP Validation & Threshold Check ---
    verdict = evaluate_ncrp_readiness(record, followup_count=followup_count)
    record.missing_fields = verdict.missing_mandatory
    record.ncrp_warnings = verdict.ncrp_warnings
    record.readiness_score = verdict.readiness_score

    # --- STEP 4 & 5: Native-Language Follow-Up Loop OR Fast Handoff ---
    reply_text: str
    reply_audio: Optional[bytes] = None

    if verdict.route_to == "followup":
        record.status = "needs_followup"
        # Ask only for core missing details so the victim responds fast
        ask_fields = [f for f in ("bank_wallet_merchant", "utr_number", "monetary_loss") if f in verdict.missing_mandatory]
        reply_text = await draft_native_followup(
            ask_fields or ["incident_details"], detected_lang, record.category
        )
        reply_audio = await synthesize_speech(reply_text, language_code=detected_lang)
        save_session(
            chat_id,
            {"case_id": case_id, "followup_count": followup_count + 1, "language": detected_lang},
        )
    else:
        record.status = "manual_review" if verdict.route_to == "manual_review" else "ready_for_handoff"
        reply_text = (
            f"Thank you. Your report ({case_id}) has been logged and forwarded to our cybercrime response team."
        )
        reply_audio = await synthesize_speech(reply_text, language_code=detected_lang)
        save_session(chat_id, {})

    saved_case = upsert_case_record(record)
    return {
        "case": saved_case,
        "verdict": verdict.model_dump(),
        "reply_text": reply_text,
        "reply_audio_bytes": reply_audio,
    }
