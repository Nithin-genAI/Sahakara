"""AMD Token Lab single-pass Vision LLM extractor & adaptive reply generator."""

# app/services/vlm_extractor.py
import asyncio
import base64
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from openai import AsyncOpenAI

from app.config import get_settings
from app.services.masking import mask_sensitive_ids, sanitize_for_ncrp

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
    """Shared AMD Token Lab completion call guarded by the concurrency semaphore."""
    settings = get_settings()
    client = _get_vlm_client()
    kwargs: dict = {
        "model": settings.amd_vlm_model,
        "messages": messages,
        "temperature": temperature,
    }
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}

    async with _get_semaphore():
        resp = await client.chat.completions.create(**kwargs)
    return (resp.choices[0].message.content or "").strip()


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


EXTRACTION_SYSTEM_PROMPT = """
You are a golden-hour cybercrime intake extractor aligned with India's cybercrime.gov.in (NCRP) portal.
Analyze the victim's transcript (which may be in any Indian language), prior turns, and any uploaded image in ONE pass.
Return ONLY valid JSON matching this exact structure:
{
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
- Convert relative time phrases ("10 mins ago", "today morning", "yesterday", "last night") into ISO-8601 (+05:30) using the Current IST reference time provided in the user message. Return null only when no date or time cue is given.
- Set detected_language to the BCP-47 Indian language code matching the victim's latest message text.
- NEVER output complainant government ID numbers (mask as [AADHAAR_MASKED] or [PAN_MASKED] if seen).
- Prefer screenshot values over spoken estimates for UTR, amount, bank/wallet, and transaction date.
- Preserve existing known facts unless the new turn explicitly corrects them. Do not fabricate facts; return null for unknown fields.
""".strip()


async def extract_incident_single_pass(
    masked_transcript: str,
    image_bytes_list: list[bytes] | None = None,
    existing_context: dict | None = None,
    conversation_history: list[dict] | None = None,
) -> dict:
    """Single-pass Vision + Text extraction via AMD Token Lab open-weight VLM."""
    now_ist = datetime.now(IST).isoformat(timespec="seconds")
    history_text = json.dumps(conversation_history or [], ensure_ascii=False)
    context_text = json.dumps(existing_context or {}, ensure_ascii=False)

    user_content: list[dict] = [
        {
            "type": "text",
            "text": (
                f"Current IST reference datetime: {now_ist}\n"
                f"Existing known fields: {context_text}\n"
                f"Recent conversation turns: {history_text}\n"
                f"New victim message/transcript:\n{masked_transcript}"
            ),
        }
    ]

    for img_bytes in (image_bytes_list or [])[:3]:
        b64 = base64.b64encode(img_bytes).decode("utf-8")
        user_content.append(
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
        )

    raw_content = await _chat_completion(
        [
            {"role": "system", "content": EXTRACTION_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        temperature=0.1,
        json_mode=True,
    )
    parsed = _parse_json_safe(raw_content)

    details_masked, extra_ids = mask_sensitive_ids(parsed.get("incident_details") or "")
    parsed["incident_details"] = sanitize_for_ncrp(details_masked)
    parsed["_extra_masked_ids"] = extra_ids
    return parsed


async def draft_native_reply(
    mode: Literal["followup", "handoff"],
    language_code: str,
    category: str,
    case_id: str,
    missing_phrases: list[str] | None = None,
    captured_summary: str = "",
) -> str:
    """Generate a natural, TTS-friendly reply in the victim's detected language."""
    missing = missing_phrases or []
    tts_rules = (
        "Output ONLY natural spoken plain text in the target language. "
        "Do NOT include raw schema keys, underscores, markdown, bullet points, or parenthetical English translations. "
        "Keep sentences short so text-to-speech reads smoothly."
    )

    if mode == "followup":
        context_line = f"What the victim already told us: {captured_summary}\n" if captured_summary else ""
        prompt = (
            f"Write a calm, empathetic 2-sentence cybercrime intake reply strictly in language '{language_code}'.\n"
            f"Incident category: {category}.\n"
            f"{context_line}"
            f"Briefly acknowledge the details already shared, then politely ask ONLY for these missing items: "
            f"{', '.join(missing)}. Mention they can reply with a voice note or screenshot. "
            f"Do NOT read out any case ID code. Keep it under 35 words.\n{tts_rules}"
        )
        fallback = f"We received your report. Please share the {', '.join(missing)} by voice note or screenshot."
    else:
        id_note = (
            " Gently add that they can send a photo of their government ID later if available."
            if any("government ID" in m.lower() for m in missing)
            else ""
        )
        prompt = (
            f"Write a calm, reassuring 1 to 2 sentence cybercrime intake confirmation strictly in language '{language_code}'. "
            f"Confirm the report has been saved and forwarded to the cybercrime response team.{id_note} "
            f"Keep it under 30 words. Do NOT include the case reference code in the spoken sentence.\n{tts_rules}"
        )
        fallback = "Thank you. Your report has been saved and forwarded to our cybercrime response team."

    try:
        raw_reply = await _chat_completion([{"role": "user", "content": prompt}], temperature=0.2)
        cleaned = _clean_for_tts(raw_reply) or fallback
    except Exception:
        logger.exception("[VLM] Failed to draft %s reply in %s; using fallback", mode, language_code)
        cleaned = fallback

    if mode == "handoff":
        return f"{cleaned} ({case_id})"
    return cleaned
