# app/schemas.py
from datetime import datetime, timezone
from typing import Literal, Optional
from pydantic import BaseModel, Field


CategoryType = Literal[
    "financial_fraud",
    "identity_theft",
    "extortion",
    "unauthorized_access",
    "other_cybercrime",
]


class RawEvidenceArtifact(BaseModel):
    case_id: str
    media_type: Literal["audio", "image", "text"]
    storage_uri: str
    file_hash: str
    size_bytes: int = 0
    captured_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class SuspectDetails(BaseModel):
    """Optional/Desirable NCRP suspect fields."""
    urls_or_handles: list[str] = Field(default_factory=list)
    mobile_no: Optional[str] = None
    email_id: Optional[str] = None
    bank_account_no: Optional[str] = None
    address: Optional[str] = None
    photo_uri: Optional[str] = None
    other_doc_uris: list[str] = Field(default_factory=list)


class ExtractedCaseRecord(BaseModel):
    case_id: str
    telegram_chat_id: Optional[str] = None
    applicant_name: Optional[str] = None
    category: CategoryType = "other_cybercrime"
    sub_category: Optional[str] = None

    # NCRP Mandatory: Incident Info
    incident_timestamp: Optional[str] = None          # ISO-8601 Date & Time
    incident_details: str = ""                        # Target >=200 chars, no #$@^*`'~|!

    # NCRP Mandatory: Complainant National ID Soft Copy (<=5 MB, jpg/jpeg/png)
    complainant_id_type: Optional[str] = None         # Voter ID / DL / Passport / PAN / Aadhaar
    complainant_id_uri: Optional[str] = None

    # NCRP Mandatory (Financial Crime)
    bank_wallet_merchant: Optional[str] = None        # e.g., PhonePe, GPay, SBI
    utr_number: Optional[str] = None                  # 12-digit Transaction ID / UTR No.
    transaction_date: Optional[str] = None            # ISO-8601 Date of Transaction
    monetary_loss: Optional[float] = None             # Fraud Amount (INR)

    # NCRP Mandatory: Relevant Evidence Soft Copies (<=10 MB each)
    media_uris: list[str] = Field(default_factory=list)
    file_hashes: list[str] = Field(default_factory=list)

    # NCRP Optional/Desirable: Suspect Details
    suspect_details: SuspectDetails = Field(default_factory=SuspectDetails)

    # Pipeline Metadata & Soft-Validation Flags
    detected_language: str = "en-IN"
    confidence: float = 0.0
    masked_id_types_found: list[str] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    ncrp_warnings: list[str] = Field(default_factory=list)
    readiness_score: float = 0.0
    status: Literal[
        "needs_followup", "awaiting_confirmation", "ready_for_handoff", "manual_review"
    ] = "needs_followup"


class ValidationVerdict(BaseModel):
    is_ready_for_handoff: bool
    readiness_score: float
    missing_mandatory: list[str]
    missing_optional: list[str]
    ncrp_warnings: list[str]
    route_to: Literal["confirm", "handoff", "followup", "manual_review"]
