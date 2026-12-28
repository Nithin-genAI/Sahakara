# app/services/masking.py
import hashlib
import re
from pathlib import Path
from typing import Literal

# Patterns for complainant/victim sensitive ID redaction
_ID_PATTERNS: dict[str, tuple[re.Pattern, str]] = {
    "aadhaar": (re.compile(r"\b\d{4}[\s-]?\d{4}[\s-]?\d{4}\b"), "[AADHAAR_MASKED]"),
    "pan": (re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b"), "[PAN_MASKED]"),
    "card_number": (re.compile(r"\b(?:\d{4}[\s-]?){3}\d{4}\b"), "[CARD_MASKED]"),
    "bank_account": (re.compile(r"\b\d{13,18}\b"), "[ACCOUNT_MASKED]"),
}

# Exact special characters disallowed by cybercrime.gov.in Incident Details box
_NCRP_DISALLOWED = re.compile(r"[#$@^*`'\"’~|!]")

ALLOWED_IMAGE_EXTS = {".jpeg", ".jpg", ".png"}
MAX_ID_PHOTO_BYTES = 5 * 1024 * 1024      # 5 MB (National ID & Suspect Photo)
MAX_EVIDENCE_BYTES = 10 * 1024 * 1024     # 10 MB (Relevant Cybercrime Evidence)


def compute_sha256(data: bytes) -> str:
    """Compute immutable SHA-256 hash on raw captured evidence bytes."""
    return hashlib.sha256(data).hexdigest()


def mask_sensitive_ids(text: str, preserve_utr: bool = True) -> tuple[str, list[str]]:
    """
    Mask sensitive government/financial IDs before LLM prompts or DB storage.
    Protects 12-digit UTRs when preceded by transaction keywords.
    """
    if not text:
        return "", []

    masked_text = text
    found_types: list[str] = []

    for label, (pattern, replacement) in _ID_PATTERNS.items():
        if label == "aadhaar" and preserve_utr:
            def _conditional_mask(match: re.Match) -> str:
                start = max(0, match.start() - 25)
                prefix = masked_text[start:match.start()].lower()
                if any(k in prefix for k in ("utr", "ref", "txn", "transaction", "rrn")):
                    return match.group(0)
                if label not in found_types:
                    found_types.append(label)
                return replacement

            masked_text = pattern.sub(_conditional_mask, masked_text)
        else:
            if pattern.search(masked_text):
                found_types.append(label)
                masked_text = pattern.sub(replacement, masked_text)

    return masked_text, found_types


def sanitize_for_ncrp(description: str) -> str:
    """Strip exact special characters rejected by cybercrime.gov.in (#$@^*`'~|!)."""
    cleaned = _NCRP_DISALLOWED.sub(" ", description or "")
    return re.sub(r"\s+", " ", cleaned).strip()


def check_ncrp_file_constraints(
    filename: str,
    size_bytes: int,
    kind: Literal["national_id", "suspect_photo", "evidence"] = "evidence",
) -> list[str]:
    """Non-blocking file format/size checker matching cybercrime.gov.in upload rules."""
    warnings: list[str] = []
    ext = Path(filename or "").suffix.lower()

    if kind in {"national_id", "suspect_photo"}:
        if ext and ext not in ALLOWED_IMAGE_EXTS:
            warnings.append(f"{kind} must be .jpeg/.jpg/.png for NCRP (got {ext}).")
        if size_bytes > MAX_ID_PHOTO_BYTES:
            warnings.append(f"{kind} exceeds 5 MB NCRP limit ({size_bytes / (1024 * 1024):.1f} MB).")
    else:
        if size_bytes > MAX_EVIDENCE_BYTES:
            warnings.append(f"Evidence file exceeds 10 MB NCRP limit ({size_bytes / (1024 * 1024):.1f} MB).")

    return warnings
