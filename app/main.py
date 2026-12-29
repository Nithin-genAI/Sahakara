"""FastAPI app: Telegram webhook (+ callback queries & /new_case) + local /test endpoint."""

# app/main.py
import logging
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile

from middleware.middleware import (
    bind_audit_context,
    check_rate_limit,
    extract_telegram_actor,
    record_user_audit,
    sanitize_prompt_input,
    validate_api_request,
    validate_telegram_webhook,
)
from app.services.pipeline import (
    confirm_and_submit_case,
    process_intake_turn,
    reopen_case_for_edit,
    start_new_case,
)
from app.services.telegram_client import (
    answer_callback_query,
    download_telegram_file,
    edit_message_text,
    register_bot_commands,
    send_document_reply,
    send_text_reply,
    send_voice_reply,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        await register_bot_commands()
        logger.info("[Telegram] Registered /new_case menu button command")
    except Exception:
        logger.warning("[Telegram] Could not register bot commands at startup", exc_info=True)
    yield


app = FastAPI(title="Golden-Hour Cybercrime Intake API", version="0.1.0", lifespan=lifespan)


async def _handle_callback_query(cb: dict, actor: dict) -> None:
    cb_id = cb.get("id", "")
    data = cb.get("data", "")
    msg = cb.get("message") or {}
    chat_id = str(msg.get("chat", {}).get("id", ""))
    message_id = msg.get("message_id")
    if not cb_id or not chat_id:
        return

    bind_audit_context(**actor, source="telegram_callback")
    record_user_audit(actor, "callback_query", meta={"data": data[:80]})
    try:
        if data.startswith("confirm_case:"):
            case_id = data.split(":", 1)[1]
            await answer_callback_query(cb_id, "Submitting report...")
            res = await confirm_and_submit_case(case_id, chat_id)
            if not res.get("ok"):
                await send_text_reply(chat_id, res["message"])
                return
            if res.get("already_submitted"):
                return
            if message_id:
                await edit_message_text(
                    chat_id,
                    message_id,
                    f"✅ Report {case_id} confirmed & submitted.\nUse /new_case anytime to file another report.",
                    reply_markup={"inline_keyboard": []},
                )
            if res.get("reply_audio_bytes"):
                await send_voice_reply(chat_id, res["reply_audio_bytes"], res["reply_text"])
            else:
                await send_text_reply(chat_id, res["reply_text"])
            if res.get("receipt_pdf_bytes"):
                await send_document_reply(
                    chat_id,
                    res["receipt_pdf_bytes"],
                    res["receipt_filename"],
                    caption=f"Acknowledgement receipt for {case_id}",
                )

        elif data.startswith("edit_case:"):
            case_id = data.split(":", 1)[1]
            await answer_callback_query(cb_id, "Ready for updates")
            res = await reopen_case_for_edit(case_id, chat_id)
            if message_id:
                await edit_message_text(
                    chat_id,
                    message_id,
                    f"✏️ Editing {case_id}. Please send updates below.",
                    reply_markup={"inline_keyboard": []},
                )
            await send_text_reply(chat_id, res["message"])

        else:
            await answer_callback_query(cb_id)
    except Exception:
        logger.exception("[Telegram] Failed callback_query data=%s chat_id=%s", data, chat_id)
        try:
            await answer_callback_query(cb_id, "Could not process action.")
            await send_text_reply(chat_id, "Sorry, I could not process that button right now. Please try again.")
        except Exception:
            logger.warning("[Telegram] Failed sending callback error notice for chat_id=%s", chat_id)


async def _handle_telegram_update(update: dict, actor: Optional[dict] = None) -> None:
    actor = actor or extract_telegram_actor(update)
    if cb := update.get("callback_query"):
        await _handle_callback_query(cb, actor)
        return

    msg = update.get("message") or {}
    chat_id = str(msg.get("chat", {}).get("id", ""))
    rate_key = actor.get("user_id") or chat_id
    if not chat_id:
        return
    if check_rate_limit(rate_key):
        record_user_audit(actor, "rate_limited")
        return

    bind_audit_context(**actor, source="telegram")
    try:
        raw_text_msg = msg.get("text") or msg.get("caption")
        text_msg, security_flags = sanitize_prompt_input(raw_text_msg)
        if not text_msg and raw_text_msg is None:
            text_msg = None
        record_user_audit(
            actor,
            "telegram_message",
            meta={
                "has_audio": bool(msg.get("voice") or msg.get("audio")),
                "has_photo": bool(msg.get("photo")),
                "security_flags": security_flags,
            },
        )
        # Lower-left Menu command (/new_case) or button text starts a fresh case
        if text_msg and text_msg.strip().split()[0].split("@")[0].lower() in {"/new_case", "new_case"}:
            started = await start_new_case(chat_id)
            if started.get("reply_audio_bytes"):
                await send_voice_reply(chat_id, started["reply_audio_bytes"], started["reply_text"])
            else:
                await send_text_reply(chat_id, started["reply_text"])
            return

        audio_bytes, audio_name = None, "voice.ogg"
        image_bytes, image_name = None, "screenshot.jpg"

        if voice := msg.get("voice") or msg.get("audio"):
            audio_bytes, audio_name = await download_telegram_file(voice["file_id"])
        if photos := msg.get("photo"):
            # Telegram sends multiple resolutions; last item is highest quality
            image_bytes, image_name = await download_telegram_file(photos[-1]["file_id"])

        result = await process_intake_turn(
            chat_id=chat_id,
            text_message=text_msg,
            audio_bytes=audio_bytes,
            audio_filename=audio_name,
            image_bytes=image_bytes,
            image_filename=image_name,
            raw_metadata={"telegram_message_id": msg.get("message_id")},
        )

        # Send paired voice + text reply
        if result.get("reply_audio_bytes"):
            await send_voice_reply(chat_id, result["reply_audio_bytes"], result["reply_text"])
        else:
            await send_text_reply(chat_id, result["reply_text"])

        # Send inline confirmation review card once all mandatory data is collected
        if result.get("summary_text") and result.get("reply_markup"):
            await send_text_reply(chat_id, result["summary_text"], reply_markup=result["reply_markup"])
    except Exception:
        logger.exception("[Telegram] Failed processing update for chat_id=%s", chat_id)
        try:
            await send_text_reply(
                chat_id,
                "Sorry, something went wrong while processing that message. Please try again in a moment.",
            )
        except Exception:
            logger.warning("[Telegram] Failed sending error fallback message for chat_id=%s", chat_id)


@app.post("/webhook/telegram")
async def telegram_webhook(request: Request, background_tasks: BackgroundTasks):
    update = await request.json()
    actor = extract_telegram_actor(update)
    validate_telegram_webhook(request, actor)
    background_tasks.add_task(_handle_telegram_update, update, actor)
    return {"ok": True}


@app.post("/api/intake/test")
async def test_intake_endpoint(
    request: Request,
    chat_id: str = Form("demo-user-1"),
    username: Optional[str] = Form(None),
    text: Optional[str] = Form(None),
    audio: Optional[UploadFile] = File(None),
    image: Optional[UploadFile] = File(None),
):
    """Test the full Gnani + AMD Token Lab + Masking pipeline directly in Swagger UI."""
    validate_api_request(request)
    if check_rate_limit(chat_id):
        raise HTTPException(status_code=429, detail="Rate limit exceeded")

    sanitized_text, flags = sanitize_prompt_input(text) if text else (None, [])
    actor = {"user_id": chat_id, "username": username, "display_name": username, "chat_id": chat_id}
    bind_audit_context(**actor, source="api_test")
    record_user_audit(actor, "api_intake_test", meta={"security_flags": flags})

    audio_bytes = await audio.read() if audio else None
    image_bytes = await image.read() if image else None

    result = await process_intake_turn(
        chat_id=chat_id,
        text_message=sanitized_text,
        audio_bytes=audio_bytes,
        audio_filename=audio.filename if audio else "voice.ogg",
        image_bytes=image_bytes,
        image_filename=image.filename if image else "screenshot.jpg",
    )
    return {
        "case": result["case"],
        "verdict": result["verdict"],
        "reply_text": result["reply_text"],
        "summary_text": result.get("summary_text"),
        "tts_audio_size_bytes": len(result["reply_audio_bytes"] or b""),
    }
