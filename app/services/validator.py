"""NCRP mandatory readiness validator enforcing National ID, applicant name, and confirmation."""

# app/services/validator.py
from pathlib import Path

from app.schemas import ExtractedCaseRecord, ValidationVerdict

# Mandatory fields that must be collected before moving to user confirmation
CORE_GOLDEN_HOUR_FIELDS: dict[str, list[str]] = {
    "financial_fraud": [
        "applicant_name",
        "incident_timestamp",
        "incident_details",
        "complainant_id_uri",
        "bank_wallet_merchant",
        "utr_number",
        "transaction_date",
        "monetary_loss",
        "media_uris",
    ],
    "identity_theft": ["applicant_name", "incident_timestamp", "incident_details", "complainant_id_uri", "media_uris"],
    "extortion": ["applicant_name", "incident_timestamp", "incident_details", "complainant_id_uri", "media_uris"],
    "unauthorized_access": ["applicant_name", "incident_timestamp", "incident_details", "complainant_id_uri", "media_uris"],
    "other_cybercrime": ["applicant_name", "incident_timestamp", "incident_details", "complainant_id_uri", "media_uris"],
}

NCRP_MANDATORY_BASE = ["applicant_name", "incident_timestamp", "incident_details", "complainant_id_uri", "media_uris"]
NCRP_MANDATORY_FINANCIAL = ["bank_wallet_merchant", "utr_number", "transaction_date", "monetary_loss"]

_EVIDENCE_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


def _is_filled(value) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (int, float)):
        return value > 0
    if isinstance(value, list):
        return len(value) > 0
    return True


def _has_evidence_attachment(record: ExtractedCaseRecord) -> bool:
    """Audio voice notes alone do not satisfy NCRP screenshot/evidence attachment #5."""
    for uri in record.media_uris or []:
        if uri == record.complainant_id_uri:
            continue
        if Path(uri).suffix.lower() in _EVIDENCE_IMAGE_EXTS:
            return True
    return False


def evaluate_ncrp_readiness(
    record: ExtractedCaseRecord,
    followup_count: int = 0,
) -> ValidationVerdict:
    """
    Strict-mandatory NCRP validation:
    - Never advances past intake without applicant_name and complainant National ID soft copy.
    - Requires payment screenshot/evidence image + all financial fields for financial_fraud.
    - Routes to `confirm` once every mandatory field is captured (inline confirmation before submission).
    """
    warnings = list(record.ncrp_warnings)

    mandatory_keys = list(NCRP_MANDATORY_BASE)
    if record.category == "financial_fraud":
        mandatory_keys.extend(NCRP_MANDATORY_FINANCIAL)

    missing_mandatory: list[str] = []
    for key in mandatory_keys:
        if key == "media_uris":
            if not _has_evidence_attachment(record):
                missing_mandatory.append(key)
        elif not _is_filled(getattr(record, key, None)):
            missing_mandatory.append(key)

    if record.incident_details and len(record.incident_details) < 200:
        warnings.append(
            f"Incident details has {len(record.incident_details)} chars (NCRP requires >=200 chars)."
        )

    suspect = record.suspect_details
    missing_optional = [
        f"suspect.{k}"
        for k in ("urls_or_handles", "mobile_no", "email_id", "bank_account_no", "address", "photo_uri")
        if not _is_filled(getattr(suspect, k, None))
    ]

    filled_mandatory = len(mandatory_keys) - len(missing_mandatory)
    score = round(filled_mandatory / max(len(mandatory_keys), 1), 2)

    if not missing_mandatory:
        route = "confirm"
    else:
        route = "followup"

    return ValidationVerdict(
        is_ready_for_handoff=(route == "confirm"),
        readiness_score=score,
        missing_mandatory=missing_mandatory,
        missing_optional=missing_optional,
        ncrp_warnings=sorted(set(warnings)),
        route_to=route,
    )
