"""AMD Token Lab single-pass Vision LLM extractor & adaptive reply generator."""

# app/services/vlm_extractor.py
import asyncio
import base64
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from openai import AsyncOpenAI

from app.config import get_settings
from app.services.masking import mask_sensitive_ids, sanitize_for_ncrp
from middleware.middleware import log_llm_audit, sanitize_prompt_input

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
_vlm_semaphore: Optional[asyncio.Semaphore] = None


def _get_vlm_client() -> AsyncOpenAI:
    settings = get_settings()
    return AsyncOpenAI(
        api_key=settings.amd_tokenlab_api_key,
        base_url=settings.amd_tokenlab_base_url,
    )


def _get_semaphore() -> asyncio.Semaphore:
    global _vlm_semaphore
    if _vlm_semaphore is None:
        _vlm_semaphore = asyncio.Semaphore(get_settings().vlm_max_concurrent)
    return _vlm_semaphore


async def _chat_completion(
    messages: list[dict],
    *,
    temperature: float = 0.1,
    json_mode: bool = False,
) -> str:
    """Shared AMD Token Lab completion call with semaphore guard and operational audit logging."""
    settings = get_settings()
    client = _get_vlm_client()
    kwargs: dict = {
        "model": settings.amd_vlm_model,
        "messages": messages,
        "temperature": temperature,
    }
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}

    started = time.perf_counter()
    try:
        async with _get_semaphore():
            resp = await client.chat.completions.create(**kwargs)
        response_text = (resp.choices[0].message.content or "").strip()
        log_llm_audit(
            model=settings.amd_vlm_model,
            messages=messages,
            response_text=response_text,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            usage=getattr(resp, "usage", None),
            status="ok",
        )
        return response_text
    except Exception as exc:
        log_llm_audit(
            model=settings.amd_vlm_model,
            messages=messages,
            response_text="",
            latency_ms=(time.perf_counter() - started) * 1000.0,
            status="error",
            error=str(exc),
        )
        raise


def _parse_json_safe(raw_text: str) -> dict:
    """Parse JSON even if an open-weight model wraps it in markdown fences or prose."""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw_text or "").strip())
    if not cleaned:
        return {}
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if match:
            try:
                return json.loads(match.group(0))
            except json.JSONDecodeError:
                pass
        logger.warning("[VLM] Failed to parse JSON response: %.200s", cleaned)
        return {}


def _clean_for_tts(text: str) -> str:
    """Strip markdown, parenthetical English translations, and extra whitespace for TTS."""
    cleaned = re.sub(r"[*_`#]+", "", text or "")
    cleaned = re.sub(r"\s*\([A-Za-z0-9_ ,/-]+\)", "", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


IMAGE_OCR_SYSTEM_PROMPT = """
You are a document OCR and classification reader for India's cybercrime intake (NCRP).
Read the attached image carefully and return ONLY valid JSON:
{
  "document_type": "national_id | transaction_evidence | suspect_photo | other",
  "id_type": "Aadhaar Card | PAN Card | Voter ID | Driving License | Passport | null",
  "extracted_text": "All visible text verbatim: names, dates, times, amounts, UTR/RRN/Transaction IDs, UPI IDs, bank/app names, phone numbers, URLs, status. Mask any Aadhaar/PAN/card numbers as [AADHAAR_MASKED], [PAN_MASKED], or [CARD_MASKED].",
  "brief_description": "One short sentence describing what this image is."
}
Rules:
- If the image shows Aadhaar, PAN, Voter ID, Driving License, or Passport, set document_type="national_id" and set id_type accurately.
- If it shows a UPI/PhonePe/GPay/Paytm/bank payment receipt, debit SMS, or scam chat screenshot, set document_type="transaction_evidence".
- If it shows only a person's photo (not an ID card), set document_type="suspect_photo".
- Copy UTR numbers, amounts, dates, times, and names accurately from the image. Never fabricate text.
""".strip()


async def _extract_image_text_first(img_bytes: bytes) -> dict:
    """Step 2a: Focused Vision OCR + document classification before reasoning."""
    b64 = base64.b64encode(img_bytes).decode("utf-8")
    raw_ocr = await _chat_completion(
        [
            {"role": "system", "content": IMAGE_OCR_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Extract all visible text and classify this document/image."},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            },
        ],
        temperature=0.0,
        json_mode=True,
    )
    parsed = _parse_json_safe(raw_ocr)
    ocr_text, ocr_masked_ids = mask_sensitive_ids(str(parsed.get("extracted_text") or ""))
    result = {
        "document_type": parsed.get("document_type") or "other",
        "id_type": parsed.get("id_type"),
        "extracted_text": ocr_text,
        "brief_description": str(parsed.get("brief_description") or ""),
        "_masked_ids": ocr_masked_ids,
    }
    logger.info(
        "[VLM-OCR] doc_type=%s id_type=%s chars=%d",
        result["document_type"],
        result["id_type"],
        len(ocr_text),
    )
    return result


EXTRACTION_SYSTEM_PROMPT = """
You are a golden-hour cybercrime intake extractor aligned with India's cybercrime.gov.in (NCRP) portal.
Analyze the victim's transcript (which may be in any Indian language), prior turns, and any uploaded image in ONE pass.
Return ONLY valid JSON matching this exact structure:
{
  "applicant_name": "string or null (complainant/victim full name ONLY if explicitly stated or visible on their National ID; never a suspect or merchant name)",
  "category": "financial_fraud | identity_theft | extortion | unauthorized_access | other_cybercrime",
  "sub_category": "string or null (e.g., UPI Fraud, Phishing, Sextortion)",
  "detected_language": "hi-IN | en-IN | bn-IN | gu-IN | kn-IN | ml-IN | mr-IN | pa-IN | ta-IN | te-IN",
  "incident_timestamp": "ISO-8601 string in +05:30 IST or null",
  "incident_details": "Clear, factual English narrative of what happened. Target 200+ characters using ONLY plain words, commas, and periods. NEVER use #$@^*`'~|! characters.",
  "uploaded_image_type": "transaction_evidence | national_id | suspect_photo | other | null",
  "complainant_id_type": "Voter ID | Driving License | Passport | PAN Card | Aadhaar Card | null",
  "bank_wallet_merchant": "string or null (e.g., PhonePe, Google Pay, Paytm, SBI)",
  "utr_number": "string or null (12-digit Transaction ID / UTR No.)",
  "transaction_date": "ISO-8601 date/time string in +05:30 IST or null",
  "monetary_loss": "number or null (INR amount lost)",
  "suspect_details": {
    "urls_or_handles": ["list of suspect URLs or social media handles"],
    "mobile_no": "string or null",
    "email_id": "string or null",
    "bank_account_no": "string or null",
    "address": "string or null"
  },
  "confidence": "float between 0.0 and 1.0"
}
Rules:
- Convert relative date/day/time phrases ("today 10 mins ago", "this morning", "yesterday night", "last Friday") into full ISO-8601 (+05:30) using the Current IST date, day, and time provided in the user message. Return null only when no date or time cue exists in text or screenshot.
- When a payment screenshot is attached, read exact transaction date/time, UTR/transaction ID, amount, and bank/wallet directly from the screenshot (prefer screenshot values over spoken estimates).
- Classify uploaded_image_type accurately: "national_id" for Aadhaar/PAN/Voter ID/DL/Passport photos, "transaction_evidence" for UPI/bank/payment screenshots or scam chat evidence, "suspect_photo" for suspect face photos.
- Set detected_language to the BCP-47 Indian language code matching the victim's latest message text.
- NEVER output complainant government ID numbers (mask as [AADHAAR_MASKED] or [PAN_MASKED] if seen).
- Preserve existing known facts unless the new turn explicitly corrects them. Do not fabricate facts; return null for unknown fields.
""".strip()


async def extract_incident_single_pass(
    masked_transcript: str,
    image_bytes_list: list[bytes] | None = None,
    existing_context: dict | None = None,
    conversation_history: list[dict] | None = None,
) -> dict:
    """
    Two-step Vision-first extraction via AMD Token Lab:
    - If image(s) are attached, FIRST extract verbatim masked text & doc type from the vision model.
    - THEN reason strictly over the transcript + extracted image text + IST reference + history.
    """
    now_ist = datetime.now(IST)
    ist_ref = f"{now_ist.strftime('%A, %d %B %Y, %I:%M:%S %p IST')} ({now_ist.isoformat(timespec='seconds')})"
    history_text = json.dumps(conversation_history or [], ensure_ascii=False)
    context_text = json.dumps(existing_context or {}, ensure_ascii=False)

    ocr_results: list[dict] = []
    extra_ocr_masked: list[str] = []
    for img_bytes in (image_bytes_list or [])[:3]:
        ocr = await _extract_image_text_first(img_bytes)
        extra_ocr_masked.extend(ocr.pop("_masked_ids", []))
        ocr_results.append(ocr)

    ocr_section = (
        f"Extracted image/document OCR text (from attached screenshot(s)/photo(s)): "
        f"{json.dumps(ocr_results, ensure_ascii=False)}\n"
        if ocr_results
        else ""
    )
    safe_transcript, _ = sanitize_prompt_input(masked_transcript, max_chars=4000)
    user_text = (
        f"Current IST date, day, and time: {ist_ref}\n"
        f"Existing known fields: {context_text}\n"
        f"Recent conversation turns: {history_text}\n"
        f"{ocr_section}"
        f"New victim message/transcript:\n{safe_transcript}"
    )

    raw_content = await _chat_completion(
        [
            {"role": "system", "content": EXTRACTION_SYSTEM_PROMPT},
            {"role": "user", "content": user_text},
        ],
        temperature=0.1,
        json_mode=True,
    )
    parsed = _parse_json_safe(raw_content)

    # Preserve authoritative document classification from Vision OCR pass if reasoning left it null
    if ocr_results:
        primary_ocr = ocr_results[0]
        if not parsed.get("uploaded_image_type") and primary_ocr.get("document_type"):
            parsed["uploaded_image_type"] = primary_ocr["document_type"]
        if not parsed.get("complainant_id_type") and primary_ocr.get("id_type"):
            parsed["complainant_id_type"] = primary_ocr["id_type"]

    details_masked, extra_ids = mask_sensitive_ids(parsed.get("incident_details") or "")
    parsed["incident_details"] = sanitize_for_ncrp(details_masked)
    parsed["_extra_masked_ids"] = sorted(set(extra_ids) | set(extra_ocr_masked))
    return parsed


async def draft_native_reply(
    mode: Literal["followup", "confirm", "handoff", "new_case"],
    language_code: str,
    category: str,
    case_id: str,
    missing_phrases: list[str] | None = None,
    captured_summary: str = "",
    applicant_name: Optional[str] = None,
    is_first_turn: bool = False,
) -> str:
    """Generate a natural, TTS-friendly reply in the victim's detected language."""
    missing = missing_phrases or []
    name_ctx = f"Address the applicant warmly by name: {applicant_name}.\n" if applicant_name else ""
    tts_rules = (
        "Output ONLY natural spoken plain text in the target language. "
        "Do NOT include raw schema keys, underscores, markdown, bullet points, or parenthetical English translations. "
        "Keep sentences short so text-to-speech reads smoothly."
    )

    if mode == "followup":
        context_line = f"What is already captured: {captured_summary}\n" if captured_summary else ""
        if is_first_turn:
            prompt = (
                f"Write a calm, empathetic, official cybercrime intake opening strictly in language '{language_code}'.\n"
                f"{name_ctx}{context_line}"
                f"Acknowledge their message and politely request ALL of these remaining mandatory items so we can register the official complaint: "
                f"{', '.join(missing)}. Mention they can send details by voice note, text, or photos/screenshots. "
                f"Note that a clear photo of their government ID is mandatory before submission. "
                f"Do NOT mention any case ID code. Keep it concise (2 to 3 short spoken sentences, under 65 words).\n{tts_rules}"
            )
        else:
            prompt = (
                f"Write a calm, empathetic 2-sentence cybercrime intake follow-up strictly in language '{language_code}'.\n"
                f"{name_ctx}Incident category: {category}.\n"
                f"{context_line}"
                f"Briefly acknowledge what was just received, then politely ask ONLY for these remaining mandatory items: "
                f"{', '.join(missing)}. Mention they can reply with a voice note, text, or screenshot/photo. "
                f"Do NOT mention any case ID code. Keep it under 40 words.\n{tts_rules}"
            )
        fallback = f"Thank you. Please share the {', '.join(missing)} by voice note, text, or photo."
    elif mode == "confirm":
        prompt = (
            f"Write a calm 2-sentence message strictly in language '{language_code}'.\n"
            f"{name_ctx}"
            f"Tell the applicant we have gathered all required details for their cybercrime report and ask them to review the summary card shown and tap Confirm and Submit to file it. "
            f"Do NOT include any case ID code. Keep it under 30 words.\n{tts_rules}"
        )
        fallback = "All required details are ready. Please review the summary and tap Confirm and Submit."
    elif mode == "new_case":
        prompt = (
            f"Write a calm, helpful 2-sentence greeting strictly in language '{language_code}'.\n"
            f"{name_ctx}"
            f"Tell the user a new cybercrime report has started and invite them to explain what happened by voice note, text, or screenshot. "
            f"Do NOT include any case ID code. Keep it under 30 words.\n{tts_rules}"
        )
        fallback = "A new report has started. Please tell us what happened by voice note, text, or screenshot."
    else:
        prompt = (
            f"Write a calm, reassuring 1 to 2 sentence cybercrime intake confirmation strictly in language '{language_code}'.\n"
            f"{name_ctx}"
            f"Confirm their official report has been submitted and forwarded to the cybercrime response team. "
            f"Keep it under 30 words. Do NOT include any case ID code.\n{tts_rules}"
        )
        fallback = "Thank you. Your report has been submitted and forwarded to our cybercrime response team."

    try:
        raw_reply = await _chat_completion([{"role": "user", "content": prompt}], temperature=0.2)
        cleaned = _clean_for_tts(raw_reply) or fallback
    except Exception:
        logger.exception("[VLM] Failed to draft %s reply in %s; using fallback", mode, language_code)
        cleaned = fallback

    if mode == "handoff":
        return f"{cleaned} ({case_id})"
    return cleaned
