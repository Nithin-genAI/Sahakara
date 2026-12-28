"""Non-blocking Supabase upload + JSONB/case upsert (+ local fallback)."""

# app/services/storage.py
from functools import lru_cache
from typing import Optional
from supabase import Client, create_client

from app.config import get_settings
from app.schemas import ExtractedCaseRecord, RawEvidenceArtifact
from app.services.masking import compute_sha256

# Local hackathon fallback store (used only when Supabase env vars are unset)
_MEM_RAW_INGEST: list[dict] = []
_MEM_CASES: dict[str, dict] = {}
_MEM_SESSIONS: dict[str, dict] = {}  # chat_id -> {case_id, followup_count, language}


@lru_cache
def get_supabase() -> Optional[Client]:
    settings = get_settings()
    if not settings.supabase_url or not settings.supabase_service_role_key:
        return None
    return create_client(settings.supabase_url, settings.supabase_service_role_key)


def persist_raw_evidence(
    case_id: str,
    raw_bytes: bytes,
    filename: str,
    media_type: str,
    raw_payload: dict,
) -> RawEvidenceArtifact:
    """Step 1: Non-blocking raw binary upload + raw JSONB ingest BEFORE AI runs."""
    settings = get_settings()
    file_hash = compute_sha256(raw_bytes)
    storage_path = f"cases/{case_id}/{file_hash[:12]}_{filename}"
    sb = get_supabase()

    if sb:
        sb.storage.from_(settings.supabase_bucket).upload(
            path=storage_path,
            file=raw_bytes,
            file_options={"upsert": "true"},
        )
        storage_uri = f"storage://{settings.supabase_bucket}/{storage_path}"
        sb.table("raw_ingest_events").insert(
            {
                "case_id": case_id,
                "media_type": media_type,
                "storage_uri": storage_uri,
                "file_hash": file_hash,
                "raw_payload": raw_payload,
            }
        ).execute()
    else:
        storage_uri = f"local://{storage_path}"
        _MEM_RAW_INGEST.append(
            {"case_id": case_id, "storage_uri": storage_uri, "file_hash": file_hash}
        )

    return RawEvidenceArtifact(
        case_id=case_id,
        media_type=media_type,
        storage_uri=storage_uri,
        file_hash=file_hash,
    )


def upsert_case_record(record: ExtractedCaseRecord) -> dict:
    """Commit validated/flagged structured case to normalized Supabase table."""
    payload = record.model_dump()
    sb = get_supabase()
    if sb:
        sb.table("cybercrime_cases").upsert(payload, on_conflict="case_id").execute()
    else:
        _MEM_CASES[record.case_id] = payload
    return payload


def get_or_create_session(chat_id: str) -> dict:
    """Track active case & follow-up loop count per Telegram user."""
    return _MEM_SESSIONS.get(chat_id, {})


def save_session(chat_id: str, session_data: dict) -> None:
    _MEM_SESSIONS[chat_id] = session_data


def get_case(case_id: str) -> Optional[dict]:
    sb = get_supabase()
    if sb:
        res = sb.table("cybercrime_cases").select("*").eq("case_id", case_id).maybe_single().execute()
        return res.data
    return _MEM_CASES.get(case_id)
