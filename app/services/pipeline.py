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
    SLIDING_WINDOW_SIZE,
    append_conversation_message,
    get_applicant_profile,
    get_case,
    get_or_create_session,
    log_case_audit_event,
    persist_raw_evidence,
    save_session,
    upsert_applicant_profile,
    upsert_case_record,
)
from app.services.stt_tts import (
    SUPPORTED_TTS_LANGS,
    add_vachana_prosody,
    synthesize_speech,
    transcribe_audio,
)
from app.services.validator import CORE_GOLDEN_HOUR_FIELDS, evaluate_ncrp_readiness
from app.services.vlm_extractor import draft_native_reply, extract_incident_single_pass

logger = logging.getLogger(__name__)

# Human-readable labels so Gnani TTS never reads raw schema keys aloud
FIELD_LABELS: dict[str, str] = {
    "applicant_name": "your full name",
    "incident_timestamp": "date and time of the incident",
    "incident_details": "brief description of what happened",
    "complainant_id_uri": "clear photo of your government ID",
    "media_uris": "payment screenshot or relevant evidence photo",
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


def build_confirmation_card(record: ExtractedCaseRecord) -> tuple[str, dict]:
    """Build structured case confirmation summary + Telegram InlineKeyboardMarkup."""
    lines = [
        f"Case Review ({record.case_id})",
        f"Applicant: {record.applicant_name or '-'}",
        f"Category: {record.category.replace('_', ' ').title()}",
        f"Incident Date/Time: {record.incident_timestamp or '-'}",
    ]
    if record.category == "financial_fraud":
        lines.extend([
            f"Bank/Wallet: {record.bank_wallet_merchant or '-'}",
            f"UTR / Txn ID: {record.utr_number or '-'}",
            f"Transaction Date: {record.transaction_date or '-'}",
            f"Fraud Amount: INR {record.monetary_loss if record.monetary_loss is not None else '-'}",
        ])
    id_status = f"Uploaded ({record.complainant_id_type or 'ID'})" if record.complainant_id_uri else "Missing"
    evidence_count = len([u for u in record.media_uris if u != record.complainant_id_uri])
    lines.extend([
        f"National ID: {id_status}",
        f"Evidence Files: {evidence_count}",
        f"Details: {record.incident_details[:400]}",
    ])
    suspect = record.suspect_details
    if suspect.mobile_no or suspect.email_id or suspect.urls_or_handles or suspect.bank_account_no:
        lines.append(
            f"Suspect: {suspect.mobile_no or ''} {suspect.email_id or ''} "
            f"{suspect.bank_account_no or ''} {', '.join(suspect.urls_or_handles)}".strip()
        )
    lines.append("\nPlease verify the details above before submitting.")

    keyboard = {
        "inline_keyboard": [
            [
                {"text": "✅ Confirm & Submit", "callback_data": f"confirm_case:{record.case_id}"},
                {"text": "✏️ Edit / Add More", "callback_data": f"edit_case:{record.case_id}"},
            ]
        ]
    }
    return "\n".join(lines), keyboard


async def _synthesize_safe(case_id: str, text: str, language_code: str, mode: str) -> Optional[bytes]:
    """Apply sparse Vachana prosody tags and synthesize speech without blocking persistence."""
    spoken_plain = re.sub(r"\s*\(GH-[A-Z0-9]+\)\s*$", "", text or "").strip()
    spoken_tagged = add_vachana_prosody(spoken_plain, mode=mode)
    try:
        return await synthesize_speech(spoken_tagged, language_code=language_code)
    except Exception:
        logger.warning("[TTS] Failed for case=%s lang=%s; falling back to text", case_id, language_code, exc_info=True)
        log_case_audit_event(case_id=case_id, event_type="tts_fallback", details={"language": language_code})
        return None


async def start_new_case(chat_id: str) -> dict:
    """Create a fresh case ID while preserving applicant name & language for this Telegram ID."""
    profile = get_applicant_profile(chat_id) or {}
    applicant_name = profile.get("applicant_name")
    lang = profile.get("preferred_language") or "en-IN"
    new_case_id = f"GH-{uuid.uuid4().hex[:8].upper()}"

    upsert_applicant_profile(
        chat_id,
        applicant_name=applicant_name,
        preferred_language=lang,
        active_case_id=new_case_id,
    )
    save_session(
        chat_id,
        {
            "case_id": new_case_id,
            "followup_count": 0,
            "language": lang,
            "applicant_name": applicant_name,
            "history": [],
        },
    )
    log_case_audit_event(new_case_id, "case_started", {"chat_id": chat_id, "applicant_name": applicant_name})

    reply_text = await draft_native_reply(
        mode="new_case",
        language_code=lang,
        category="other_cybercrime",
        case_id=new_case_id,
        applicant_name=applicant_name,
    )
    append_conversation_message(new_case_id, chat_id, "assistant", reply_text, "system")
    reply_audio = await _synthesize_safe(new_case_id, reply_text, lang, mode="new_case")
    return {"case_id": new_case_id, "reply_text": reply_text, "reply_audio_bytes": reply_audio}


async def confirm_and_submit_case(case_id: str, chat_id: str) -> dict:
    """Finalize case upon user tapping Confirm & Submit inline button."""
    existing = get_case(case_id)
    if not existing:
        return {"ok": False, "message": "Case not found. Use /new_case to start a report."}
    if existing.get("telegram_chat_id") and existing["telegram_chat_id"] != chat_id:
        return {"ok": False, "message": "This case does not belong to your chat."}
    if existing.get("status") == "ready_for_handoff":
        return {"ok": True, "already_submitted": True, "case_id": case_id, "message": f"Report ({case_id}) is already submitted."}

    existing["status"] = "ready_for_handoff"
    record = ExtractedCaseRecord(**existing)
    saved_case = upsert_case_record(record)
    log_case_audit_event(
        case_id,
        "case_confirmed_submitted",
        {"chat_id": chat_id, "applicant_name": record.applicant_name, "category": record.category},
    )

    lang = record.detected_language or "en-IN"
    reply_text = await draft_native_reply(
        mode="handoff",
        language_code=lang,
        category=record.category,
        case_id=case_id,
        applicant_name=record.applicant_name,
    )
    append_conversation_message(case_id, chat_id, "assistant", reply_text, "callback")
    reply_audio = await _synthesize_safe(case_id, reply_text, lang, mode="handoff")

    # Clear active case ID so next message starts fresh, while keeping applicant name & language
    upsert_applicant_profile(
        chat_id,
        applicant_name=record.applicant_name,
        preferred_language=lang,
        clear_active_case=True,
    )
    save_session(
        chat_id,
        {
            "case_id": None,
            "followup_count": 0,
            "language": lang,
            "applicant_name": record.applicant_name,
            "history": [],
        },
    )
    return {
        "ok": True,
        "case": saved_case,
        "reply_text": reply_text,
        "reply_audio_bytes": reply_audio,
    }


async def reopen_case_for_edit(case_id: str, chat_id: str) -> dict:
    """Keep case open so applicant can send updated voice, text, or screenshot."""
    existing = get_case(case_id)
    if not existing:
        return {"ok": False, "message": "Case not found. Use /new_case to start a report."}
    if existing.get("telegram_chat_id") and existing["telegram_chat_id"] != chat_id:
        return {"ok": False, "message": "This case does not belong to your chat."}

    existing["status"] = "needs_followup"
    record = ExtractedCaseRecord(**existing)
    upsert_case_record(record)
    log_case_audit_event(case_id, "case_reopened_for_edit", {"chat_id": chat_id})
    upsert_applicant_profile(
        chat_id,
        applicant_name=record.applicant_name,
        preferred_language=record.detected_language,
        active_case_id=case_id,
    )
    session = get_or_create_session(chat_id)
    save_session(chat_id, {**session, "case_id": case_id})
    return {
        "ok": True,
        "message": f"Okay, send the updated details for {case_id} by voice note, text, or screenshot.",
    }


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
    stored_applicant_name = session.get("applicant_name") or existing_case.get("applicant_name")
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

    # Persist masked user message in dedicated Postgres conversation table
    user_msg_type = "audio" if audio_bytes else ("image" if image_bytes else "text")
    user_log_text = masked_text or ("[screenshot uploaded]" if image_bytes else "")
    append_conversation_message(case_id, chat_id, "user", user_log_text, user_msg_type)

    # Single-pass VLM extraction (AMD Token Lab) with IST date/day/time & sliding window
    extracted = await extract_incident_single_pass(
        masked_transcript=masked_text or "See attached screenshot.",
        image_bytes_list=[image_bytes] if image_bytes else [],
        existing_context=_compact_context(existing_case),
        conversation_history=history[-SLIDING_WINDOW_SIZE:],
    )
    vlm_lang = extracted.pop("detected_language", None)
    if audio_bytes is None and isinstance(vlm_lang, str) and vlm_lang in SUPPORTED_TTS_LANGS:
        detected_lang = vlm_lang

    extracted_name = extracted.pop("applicant_name", None)
    applicant_name = (
        extracted_name.strip()
        if isinstance(extracted_name, str) and extracted_name.strip()
        else stored_applicant_name
    )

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
        telegram_chat_id=chat_id,
        applicant_name=applicant_name,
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

    # --- STEP 3: Strict-Mandatory NCRP Validation ---
    verdict = evaluate_ncrp_readiness(record, followup_count=followup_count)
    record.missing_fields = verdict.missing_mandatory
    record.ncrp_warnings = verdict.ncrp_warnings
    record.readiness_score = verdict.readiness_score

    # --- STEP 4: Draft Adaptive Native-Language Reply / Confirmation Card ---
    reply_markup: Optional[dict] = None
    summary_text: Optional[str] = None
    prosody_mode = "followup"

    if verdict.route_to == "confirm":
        record.status = "awaiting_confirmation"
        prosody_mode = "confirm"
        summary_text, reply_markup = build_confirmation_card(record)
        reply_text = await draft_native_reply(
            mode="confirm",
            language_code=detected_lang,
            category=record.category,
            case_id=case_id,
            applicant_name=applicant_name,
        )
    else:
        record.status = "needs_followup"
        core_keys = CORE_GOLDEN_HOUR_FIELDS.get(record.category, list(FIELD_LABELS.keys()))
        ask_fields = [f for f in core_keys if f in verdict.missing_mandatory] or verdict.missing_mandatory
        reply_text = await draft_native_reply(
            mode="followup",
            language_code=detected_lang,
            category=record.category,
            case_id=case_id,
            missing_phrases=_humanize_fields(ask_fields),
            captured_summary=record.incident_details[:240],
            applicant_name=applicant_name,
            is_first_turn=(followup_count == 0),
        )

    history.append({"role": "user", "text": user_log_text[:500]})
    history.append({"role": "assistant", "text": reply_text[:500]})

    # --- STEP 5: Persist Profile, Conversation, Case & Audit Log BEFORE TTS ---
    upsert_applicant_profile(
        chat_id,
        applicant_name=applicant_name,
        preferred_language=detected_lang,
        active_case_id=case_id,
    )
    append_conversation_message(case_id, chat_id, "assistant", reply_text, "text")
    save_session(
        chat_id,
        {
            "case_id": case_id,
            "followup_count": followup_count + 1,
            "language": detected_lang,
            "applicant_name": applicant_name,
            "history": history[-SLIDING_WINDOW_SIZE:],
        },
    )
    saved_case = upsert_case_record(record)
    log_case_audit_event(
        case_id=case_id,
        event_type=f"turn_{verdict.route_to}",
        details={
            "loop": followup_count,
            "applicant_name": applicant_name,
            "detected_language": detected_lang,
            "readiness_score": verdict.readiness_score,
            "missing_fields": verdict.missing_mandatory,
            "masked_id_types_found": all_masked_types,
            "has_audio": bool(audio_bytes),
            "has_image": bool(image_bytes),
        },
    )

    logger.info(
        "[Pipeline] case=%s name=%s lang=%s category=%s route=%s missing=%s loop=%d",
        case_id,
        applicant_name,
        detected_lang,
        record.category,
        verdict.route_to,
        verdict.missing_mandatory,
        followup_count,
    )

    # --- STEP 6: Non-Blocking Vachana TTS (fallback to text reply if TTS fails) ---
    reply_audio = await _synthesize_safe(case_id, reply_text, detected_lang, mode=prosody_mode)

    return {
        "case": saved_case,
        "verdict": verdict.model_dump(),
        "reply_text": reply_text,
        "reply_audio_bytes": reply_audio,
        "summary_text": summary_text,
        "reply_markup": reply_markup,
    }
