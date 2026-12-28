"""Soft cybercrime.gov.in readiness check + follow-up builder."""

# app/services/validator.py
from app.config import get_settings
from app.schemas import ExtractedCaseRecord, ValidationVerdict

# Soft golden-hour blockers (trigger at most 1 follow-up loop)
CORE_GOLDEN_HOUR_FIELDS: dict[str, list[str]] = {
    "financial_fraud": ["bank_wallet_merchant", "utr_number", "monetary_loss"],
    "identity_theft": ["incident_details"],
    "extortion": ["incident_details"],
    "unauthorized_access": ["incident_details"],
    "other_cybercrime": ["incident_details"],
}

# Full NCRP mandatory checklist (flagged for investigator, does NOT block fast handoff)
NCRP_MANDATORY_BASE = ["incident_timestamp", "incident_details", "complainant_id_uri", "media_uris"]
NCRP_MANDATORY_FINANCIAL = ["bank_wallet_merchant", "utr_number", "transaction_date", "monetary_loss"]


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


def evaluate_ncrp_readiness(
    record: ExtractedCaseRecord,
    followup_count: int = 0,
) -> ValidationVerdict:
    """
    Soft NCRP validation:
    - Audits all cybercrime.gov.in mandatory + optional fields and flags gaps clearly.
    - Passes cases rapidly to handoff as soon as minimal golden-hour facts exist
      (e.g., 2 of 3 core financial details + summary, OR max follow-up loops reached).
    """
    settings = get_settings()
    warnings = list(record.ncrp_warnings)

    mandatory_keys = list(NCRP_MANDATORY_BASE)
    if record.category == "financial_fraud":
        mandatory_keys.extend(NCRP_MANDATORY_FINANCIAL)

    missing_mandatory = [k for k in mandatory_keys if not _is_filled(getattr(record, k, None))]

    # Soft warning for NCRP 200-char narrative rule (never blocks handoff)
    if record.incident_details and len(record.incident_details) < 200:
        warnings.append(
            f"Incident details has {len(record.incident_details)} chars (NCRP requires >=200 chars)."
        )

    # Track optional/desirable suspect fields
    suspect = record.suspect_details
    missing_optional = [
        f"suspect.{k}"
        for k in ("urls_or_handles", "mobile_no", "email_id", "bank_account_no", "address", "photo_uri")
        if not _is_filled(getattr(suspect, k, None))
    ]

    # Readiness score based on mandatory portal fields
    filled_mandatory = len(mandatory_keys) - len(missing_mandatory)
    score = round(filled_mandatory / max(len(mandatory_keys), 1), 2)

    # Golden-hour fast-pass logic (not overly strict)
    core_keys = CORE_GOLDEN_HOUR_FIELDS.get(record.category, ["incident_details"])
    missing_core = [k for k in core_keys if not _is_filled(getattr(record, k, None))]

    if record.category == "financial_fraud":
        fast_pass = (len(missing_core) <= 1 and _is_filled(record.incident_details)) or (
            followup_count >= settings.max_followup_loops
        )
    else:
        fast_pass = (len(missing_core) == 0) or (followup_count >= settings.max_followup_loops)

    if record.confidence < 0.45 and followup_count >= settings.max_followup_loops:
        route = "manual_review"
    elif fast_pass:
        route = "handoff"
    else:
        route = "followup"

    return ValidationVerdict(
        is_ready_for_handoff=(route == "handoff"),
        readiness_score=score,
        missing_mandatory=missing_mandatory,
        missing_optional=missing_optional,
        ncrp_warnings=sorted(set(warnings)),
        route_to=route,
    )
