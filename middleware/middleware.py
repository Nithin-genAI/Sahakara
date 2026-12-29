"""Minimal, modular middleware for request validation, prompt security, and LLM usage telemetry."""

# middleware/middleware.py
from collections import defaultdict
from contextvars import ContextVar
from datetime import datetime, timezone
import hmac
import json
import logging
import re
import time
import uuid
from typing import Any, Optional

from fastapi import HTTPException, Request

from app.config import get_settings
from app.services.storage import log_case_audit_event

audit_logger = logging.getLogger("sahakara.audit")

# Defaults (centralized here to keep config minimal)
DEFAULT_MAX_PROMPT_CHARS = 2000
DEFAULT_RATE_MAX_HITS = 8
DEFAULT_RATE_WINDOW_SEC = 60

_RATE_WINDOW: dict[str, list[float]] = defaultdict(list)

# Per-request audit context so nested LLM calls log user_id / username / chat_id automatically
_AUDIT_CTX: ContextVar[dict[str, Any]] = ContextVar("sahakara_audit_ctx", default={})

# Control chars (C0 except \t/\n, plus DEL and C1) and zero-width invisibles
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
# Special chat-template delimiter tokens used in prompt injection
_CHAT_TOKEN_RE = re.compile(r"<\|[^|>]{0,40}\|>")
# Heuristic prompt-injection detector (flagged for audit, not blindly dropped on victim quotes)
_INJECTION_PATTERNS = re.compile(
    r"(ignore\s+(all\s+|previous\s+|prior\s+)?instructions|"
    r"disregard\s+(all\s+|previous\s+|system\s+)?(instructions|prompt)|"
    r"reveal\s+(the\s+|your\s+)?system\s+prompt|"
    r"you\s+are\s+now\s+(a\s+|an\s+)?|"
    r"override\s+system)",
    flags=re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Context & Actor Identity Auditing
# ---------------------------------------------------------------------------

def bind_audit_context(
    *,
    user_id: Optional[str] = None,
    username: Optional[str] = None,
    display_name: Optional[str] = None,
    chat_id: Optional[str] = None,
    case_id: Optional[str] = None,
    is_bot: bool = False,
    source: str = "telegram",
) -> None:
    """Attach caller identity to the current async execution context."""
    _AUDIT_CTX.set(
        {
            "user_id": str(user_id) if user_id is not None else None,
            "username": username,
            "display_name": display_name,
            "chat_id": str(chat_id) if chat_id is not None else None,
            "case_id": case_id,
            "is_bot": is_bot,
            "source": source,
        }
    )


def get_audit_context() -> dict[str, Any]:
    return dict(_AUDIT_CTX.get() or {})


def extract_telegram_actor(update: dict) -> dict[str, Any]:
    """Extract Telegram user_id, @username, display_name, and chat_id from an update."""
    container = update.get("callback_query") or update.get("message") or {}
    sender = container.get("from") or {}
    chat = (
        (container.get("message") or {}).get("chat")
        if "callback_query" in update
        else container.get("chat")
    ) or {}
    first = (sender.get("first_name") or "").strip()
    last = (sender.get("last_name") or "").strip()
    display_name = " ".join(p for p in (first, last) if p) or None
    return {
        "user_id": str(sender["id"]) if sender.get("id") is not None else None,
        "username": sender.get("username"),
        "display_name": display_name,
        "chat_id": str(chat["id"]) if chat.get("id") is not None else None,
        "is_bot": bool(sender.get("is_bot", False)),
    }


def _actor_label(actor: dict[str, Any]) -> str:
    uid = actor.get("user_id") or actor.get("chat_id") or "unknown"
    uname = actor.get("username")
    return f"tg:{uid}:@{uname}" if uname else f"tg:{uid}"


def record_user_audit(
    actor: dict[str, Any],
    action: str,
    *,
    case_id: Optional[str] = None,
    meta: Optional[dict[str, Any]] = None,
) -> None:
    """Persist who used the bot (user_id, username, display_name) and when."""
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event": "user_activity",
        "action": action,
        "user_id": actor.get("user_id"),
        "username": actor.get("username"),
        "display_name": actor.get("display_name"),
        "chat_id": actor.get("chat_id"),
        "meta": meta or {},
    }
    audit_logger.info("[AUDIT:USER] %s", json.dumps(payload, ensure_ascii=False))
    log_case_audit_event(
        case_id=case_id or actor.get("case_id") or "SYSTEM",
        event_type="user_activity",
        details=payload,
        actor=_actor_label(actor),
    )


# ---------------------------------------------------------------------------
# Pillar 1: Request Validation (Auth + Allowlist + Rate Limiting)
# ---------------------------------------------------------------------------

def validate_telegram_webhook(request: Request, actor: Optional[dict[str, Any]] = None) -> None:
    """Verify Telegram webhook secret header (when configured) and optional user allowlist."""
    settings = get_settings()
    secret = (settings.telegram_webhook_secret or "").strip()
    if secret:
        provided = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not provided or not hmac.compare_digest(provided, secret):
            audit_logger.warning("[AUDIT:AUTH] Rejected webhook request with invalid secret token")
            raise HTTPException(status_code=401, detail="Invalid webhook secret token")

    allowlist_raw = (settings.allowed_telegram_user_ids or "").strip()
    if allowlist_raw and actor and actor.get("user_id"):
        allowed = {x.strip() for x in allowlist_raw.split(",") if x.strip()}
        if actor["user_id"] not in allowed:
            record_user_audit(actor, "auth_denied", meta={"reason": "not_in_allowlist"})
            raise HTTPException(status_code=403, detail="User is not authorized")


def validate_api_request(request: Request) -> None:
    """Verify Bearer / X-API-Key token on local API endpoints when API_AUTH_TOKEN is set."""
    settings = get_settings()
    expected = (settings.api_auth_token or "").strip()
    if not expected:
        return
    auth_header = request.headers.get("Authorization", "")
    bearer = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
    provided = bearer or request.headers.get("X-API-Key", "").strip()
    if not provided or not hmac.compare_digest(provided, expected):
        audit_logger.warning("[AUDIT:AUTH] Rejected API request to %s", request.url.path)
        raise HTTPException(status_code=401, detail="Invalid or missing API auth token")


def check_rate_limit(
    key: str,
    max_hits: int = DEFAULT_RATE_MAX_HITS,
    window_sec: int = DEFAULT_RATE_WINDOW_SEC,
) -> bool:
    """Return True if caller exceeded max_hits within window_sec."""
    now = time.time()
    recent = [t for t in _RATE_WINDOW[key] if now - t < window_sec]
    if len(recent) >= max_hits:
        _RATE_WINDOW[key] = recent
        return True
    recent.append(now)
    _RATE_WINDOW[key] = recent
    return False


# ---------------------------------------------------------------------------
# Pillar 2: Prompt Security & Input Sanitization
# ---------------------------------------------------------------------------

def sanitize_prompt_input(
    text: Optional[str],
    max_chars: int = DEFAULT_MAX_PROMPT_CHARS,
) -> tuple[str, list[str]]:
    """
    Strip control chars, invisible Unicode, chat-template tokens, and excessive whitespace;
    enforce strict max_chars cap; flag heuristic prompt-injection patterns.
    Returns (sanitized_text, flags).
    """
    if not text:
        return "", []

    flags: list[str] = []
    cleaned = _CONTROL_CHARS_RE.sub("", text)
    if cleaned != text:
        flags.append("control_chars_stripped")

    if _CHAT_TOKEN_RE.search(cleaned):
        cleaned = _CHAT_TOKEN_RE.sub("", cleaned)
        flags.append("chat_tokens_stripped")

    # Collapse excessive spaces/tabs & normalize line breaks
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()

    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip()
        flags.append(f"truncated_to_{max_chars}")

    if _INJECTION_PATTERNS.search(cleaned):
        flags.append("prompt_injection_pattern")
        audit_logger.warning("[AUDIT:SECURITY] Injection pattern flagged: %.120s", cleaned)

    return cleaned, flags


# ---------------------------------------------------------------------------
# Pillar 3: LLM Usage Telemetry & Operational Audit Trail
# ---------------------------------------------------------------------------

def format_messages_for_audit(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Serialize prompts for audit logs while omitting huge base64 image payloads."""
    sanitized: list[dict[str, Any]] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            parts = []
            for part in content:
                if part.get("type") == "image_url":
                    url = (part.get("image_url") or {}).get("url") or ""
                    parts.append({"type": "image_url", "omitted": True, "url_chars": len(url)})
                else:
                    parts.append(part)
            sanitized.append({"role": msg.get("role"), "content": parts})
        else:
            sanitized.append({"role": msg.get("role"), "content": content})
    return sanitized


def log_llm_audit(
    *,
    model: str,
    messages: list[dict[str, Any]],
    response_text: str,
    latency_ms: float,
    usage: Any = None,
    status: str = "ok",
    error: Optional[str] = None,
) -> dict[str, Any]:
    """Log raw input prompt, full LLM response, latency, token counts & caller identity."""
    actor = get_audit_context()
    prompt_tokens = getattr(usage, "prompt_tokens", None) if usage is not None else None
    completion_tokens = getattr(usage, "completion_tokens", None) if usage is not None else None
    total_tokens = getattr(usage, "total_tokens", None) if usage is not None else None

    entry = {
        "request_id": uuid.uuid4().hex[:12],
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event": "llm_call",
        "status": status,
        "error": error,
        "model": model,
        "latency_ms": round(latency_ms, 2),
        "tokens": {
            "prompt": prompt_tokens,
            "completion": completion_tokens,
            "total": total_tokens,
        },
        "user_id": actor.get("user_id"),
        "username": actor.get("username"),
        "display_name": actor.get("display_name"),
        "chat_id": actor.get("chat_id"),
        "raw_input_prompt": format_messages_for_audit(messages),
        "llm_response": response_text,
    }
    audit_logger.info("[AUDIT:LLM] %s", json.dumps(entry, ensure_ascii=False))
    log_case_audit_event(
        case_id=actor.get("case_id") or "SYSTEM",
        event_type="llm_audit",
        details=entry,
        actor=_actor_label(actor),
    )
    return entry
