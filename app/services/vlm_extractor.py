# app/services/vlm_extractor.py
import asyncio
import base64
import json
import re
from typing import Optional

from openai import AsyncOpenAI

from app.config import get_settings
from app.services.masking import mask_sensitive_ids, sanitize_for_ncrp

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


def _parse_json_safe(raw_text: str) -> dict:
    """Safely parse JSON even if an open-weight model wraps it in markdown fences."""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw_text or "").strip())
    try:
        return json.loads(cleaned) if cleaned else {}
    except json.JSONDecodeError:
        return {}


EXTRACTION_SYSTEM_PROMPT = """
You are a golden-hour cybercrime intake extractor aligned with India's cybercrime.gov.in (NCRP) portal.
Analyze the victim's transcript and any uploaded image in ONE pass.
Return ONLY valid JSON matching this exact structure:
{
  "category": "financial_fraud | identity_theft | extortion | unauthorized_access | other_cybercrime",
  "sub_category": "string or null (e.g., UPI Fraud, Phishing, Sextortion)",
  "incident_timestamp": "ISO-8601 string or null",
  "incident_details": "Clear, factual English narrative of what happened. Target 200+ characters using ONLY plain words, commas, and periods. NEVER use #$@^*`'~|! characters.",
  "uploaded_image_type": "transaction_evidence | national_id | suspect_photo | other | null",
  "complainant_id_type": "Voter ID | Driving License | Passport | PAN Card | Aadhaar Card | null",
  "bank_wallet_merchant": "string or null (e.g., PhonePe, Google Pay, Paytm, SBI)",
  "utr_number": "string or null (12-digit Transaction ID / UTR No.)",
  "transaction_date": "ISO-8601 date/time string or null",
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
- NEVER output complainant government ID numbers (mask as [AADHAAR_MASKED] or [PAN_MASKED] if seen).
- Prefer screenshot values over spoken estimates for UTR, amount, bank/wallet, and transaction date.
- Do not fabricate facts. Return null for unknown fields.
""".strip()


async def extract_incident_single_pass(
    masked_transcript: str,
    image_bytes_list: list[bytes] | None = None,
    existing_context: dict | None = None,
) -> dict:
    """Single-pass Vision + Text extraction via AMD Token Lab open-weight VLM."""
    settings = get_settings()
    client = _get_vlm_client()

    user_content: list[dict] = [
        {
            "type": "text",
            "text": (
                f"Existing known fields: {json.dumps(existing_context or {})}\n"
                f"New victim message/transcript:\n{masked_transcript}"
            ),
        }
    ]

    for img_bytes in (image_bytes_list or [])[:3]:
        b64 = base64.b64encode(img_bytes).decode("utf-8")
        user_content.append(
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}
        )

    async with _get_semaphore():
        resp = await client.chat.completions.create(
            model=settings.amd_vlm_model,
            messages=[
                {"role": "system", "content": EXTRACTION_SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            temperature=0.1,
            response_format={"type": "json_object"},
        )

    parsed = _parse_json_safe(resp.choices[0].message.content or "{}")

    # Defense-in-depth masking + NCRP symbol sanitization on narrative
    details_masked, extra_ids = mask_sensitive_ids(parsed.get("incident_details") or "")
    parsed["incident_details"] = sanitize_for_ncrp(details_masked)
    parsed["_extra_masked_ids"] = extra_ids
    return parsed


async def draft_native_followup(
    missing_fields: list[str],
    language_code: str,
    category: str,
) -> str:
    """Ask ONLY for the few core missing golden-hour fields in the victim's detected language."""
    settings = get_settings()
    client = _get_vlm_client()

    prompt = (
        f"Write a calm, empathetic, 2-sentence cybercrime intake follow-up in language '{language_code}'. "
        f"Incident category: {category}. Ask ONLY for these missing details: {', '.join(missing_fields)}. "
        "Keep it under 35 words, easy to answer by voice or screenshot. Plain text only."
    )

    async with _get_semaphore():
        resp = await client.chat.completions.create(
            model=settings.amd_vlm_model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.2,
        )
    return (resp.choices[0].message.content or "").strip()
