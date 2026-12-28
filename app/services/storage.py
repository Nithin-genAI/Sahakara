"""Non-blocking Supabase upload + JSONB/case/audit/profile/conversation store (+ local fallback)."""

# app/services/storage.py
import logging
import mimetypes
from functools import lru_cache
from typing import Optional

from supabase import Client, create_client

from app.config import get_settings
from app.schemas import ExtractedCaseRecord, RawEvidenceArtifact
from app.services.masking import compute_sha256

logger = logging.getLogger(__name__)

# Local fallback / fast sliding-window memory caches
_MEM_RAW_INGEST: list[dict] = []
_MEM_CASES: dict[str, dict] = {}
_MEM_AUDIT_LOG: list[dict] = []
_MEM_PROFILES: dict[str, dict] = {}
_MEM_CONVERSATIONS: dict[str, list[dict]] = {}  # case_id -> messages
_MEM_SESSIONS: dict[str, dict] = {}  # chat_id -> {case_id, followup_count, language, applicant_name, history}

SLIDING_WINDOW_SIZE = 6


@lru_cache
def get_supabase() -> Optional[Client]:
    settings = get_settings()
    if not settings.supabase_url or not settings.supabase_service_role_key:
        return None
    # Guard against accidentally pasting /rest/v1/ or trailing slashes into SUPABASE_URL
    base_url = settings.supabase_url.strip().rstrip("/")
    for suffix in ("/rest/v1", "/storage/v1", "/auth/v1"):
        if base_url.endswith(suffix):
            base_url = base_url[: -len(suffix)]
    return create_client(base_url, settings.supabase_service_role_key)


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
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    sb = get_supabase()

    if sb:
        sb.storage.from_(settings.supabase_bucket).upload(
            path=storage_path,
            file=raw_bytes,
            file_options={"upsert": "true", "content-type": content_type},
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
            {
                "case_id": case_id,
                "media_type": media_type,
                "storage_uri": storage_uri,
                "file_hash": file_hash,
                "raw_payload": raw_payload,
            }
        )

    return RawEvidenceArtifact(
        case_id=case_id,
        media_type=media_type,
        storage_uri=storage_uri,
        file_hash=file_hash,
        size_bytes=len(raw_bytes),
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


def log_case_audit_event(
    case_id: str,
    event_type: str,
    details: dict,
    actor: str = "pipeline",
) -> None:
    """Append an immutable event to case_audit_log without breaking intake flow."""
    entry = {
        "case_id": case_id,
        "event_type": event_type,
        "actor": actor,
        "details": details,
    }
    sb = get_supabase()
    if sb:
        try:
            sb.table("case_audit_log").insert(entry).execute()
        except Exception:
            logger.warning("[Storage] Failed to write audit event %s for %s", event_type, case_id)
    else:
        _MEM_AUDIT_LOG.append(entry)


def get_applicant_profile(chat_id: str) -> Optional[dict]:
    """Fetch stored applicant name, preferred language, and active case for a Telegram ID."""
    sb = get_supabase()
    if sb:
        try:
            res = (
                sb.table("applicant_profiles")
                .select("*")
                .eq("telegram_chat_id", chat_id)
                .maybe_single()
                .execute()
            )
            return res.data if res else None
        except Exception:
            logger.warning("[Storage] Could not read applicant_profiles for %s", chat_id)
            return _MEM_PROFILES.get(chat_id)
    return _MEM_PROFILES.get(chat_id)


def upsert_applicant_profile(
    chat_id: str,
    applicant_name: Optional[str] = None,
    preferred_language: Optional[str] = None,
    active_case_id: Optional[str] = None,
    clear_active_case: bool = False,
) -> dict:
    """Persist applicant name, preferred language, and active case ID per Telegram ID."""
    existing = get_applicant_profile(chat_id) or {}
    payload = {
        "telegram_chat_id": chat_id,
        "applicant_name": applicant_name if applicant_name else existing.get("applicant_name"),
        "preferred_language": preferred_language or existing.get("preferred_language") or "en-IN",
        "active_case_id": None if clear_active_case else (active_case_id or existing.get("active_case_id")),
    }
    _MEM_PROFILES[chat_id] = payload
    sb = get_supabase()
    if sb:
        try:
            sb.table("applicant_profiles").upsert(payload, on_conflict="telegram_chat_id").execute()
        except Exception:
            logger.warning("[Storage] Failed to upsert applicant_profiles for %s", chat_id)
    return payload


def append_conversation_message(
    case_id: str,
    chat_id: str,
    role: str,
    content: str,
    message_type: str = "text",
) -> None:
    """Persist a masked turn to case_conversations and update the fast sliding window."""
    if not content:
        return
    entry = {
        "case_id": case_id,
        "telegram_chat_id": chat_id,
        "role": role,
        "message_type": message_type,
        "content": content[:2000],
    }
    _MEM_CONVERSATIONS.setdefault(case_id, []).append(entry)
    sb = get_supabase()
    if sb:
        try:
            sb.table("case_conversations").insert(entry).execute()
        except Exception:
            logger.warning("[Storage] Failed to insert case_conversations for %s", case_id)


def get_recent_conversation(case_id: str, limit: int = SLIDING_WINDOW_SIZE) -> list[dict]:
    """Hydrate fast sliding window from persistent Postgres case_conversations."""
    sb = get_supabase()
    if sb:
        try:
            res = (
                sb.table("case_conversations")
                .select("role, content")
                .eq("case_id", case_id)
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            )
            rows = list(reversed(res.data or []))
            return [{"role": r["role"], "text": r["content"][:500]} for r in rows]
        except Exception:
            logger.warning("[Storage] Failed to read case_conversations for %s", case_id)
    rows = _MEM_CONVERSATIONS.get(case_id, [])[-limit:]
    return [{"role": r["role"], "text": r["content"][:500]} for r in rows]


def get_or_create_session(chat_id: str) -> dict:
    """Return fast in-memory session, hydrating from Supabase profiles/conversations on miss."""
    if chat_id in _MEM_SESSIONS:
        return _MEM_SESSIONS[chat_id]

    profile = get_applicant_profile(chat_id) or {}
    active_case_id = profile.get("active_case_id")
    history = get_recent_conversation(active_case_id) if active_case_id else []
    session = {
        "case_id": active_case_id,
        "followup_count": len([h for h in history if h["role"] == "assistant"]),
        "language": profile.get("preferred_language") or "en-IN",
        "applicant_name": profile.get("applicant_name"),
        "history": history,
    }
    _MEM_SESSIONS[chat_id] = session
    return session


def save_session(chat_id: str, session_data: dict) -> None:
    if "history" in session_data:
        session_data = {**session_data, "history": session_data["history"][-SLIDING_WINDOW_SIZE:]}
    _MEM_SESSIONS[chat_id] = session_data


def get_case(case_id: str) -> Optional[dict]:
    sb = get_supabase()
    if sb:
        res = sb.table("cybercrime_cases").select("*").eq("case_id", case_id).maybe_single().execute()
        return res.data if res else None
    return _MEM_CASES.get(case_id)
