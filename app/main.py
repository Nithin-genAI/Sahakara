"""FastAPI app: Telegram webhook (+ callback queries & /new_case) + local /test endpoint."""

# app/main.py
import logging
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile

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

# Step 6: Lightweight per-user rate limiter (max 8 messages / 60s)
_RATE_WINDOW: dict[str, list[float]] = defaultdict(list)


def is_rate_limited(user_key: str, max_hits: int = 8, window_sec: int = 60) -> bool:
    now = time.time()
    _RATE_WINDOW[user_key] = [t for t in _RATE_WINDOW[user_key] if now - t < window_sec]
    if len(_RATE_WINDOW[user_key]) >= max_hits:
        return True
    _RATE_WINDOW[user_key].append(now)
    return False


async def _handle_callback_query(cb: dict) -> None:
    cb_id = cb.get("id", "")
    data = cb.get("data", "")
    msg = cb.get("message") or {}
    chat_id = str(msg.get("chat", {}).get("id", ""))
    message_id = msg.get("message_id")
    if not cb_id or not chat_id:
        return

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


async def _handle_telegram_update(update: dict) -> None:
    if cb := update.get("callback_query"):
        await _handle_callback_query(cb)
        return

    msg = update.get("message") or {}
    chat_id = str(msg.get("chat", {}).get("id", ""))
    if not chat_id or is_rate_limited(chat_id):
        return

    try:
        text_msg = msg.get("text") or msg.get("caption")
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
    background_tasks.add_task(_handle_telegram_update, update)
    return {"ok": True}


@app.post("/api/intake/test")
async def test_intake_endpoint(
    chat_id: str = Form("demo-user-1"),
    text: Optional[str] = Form(None),
    audio: Optional[UploadFile] = File(None),
    image: Optional[UploadFile] = File(None),
):
    """Test the full Gnani + AMD Token Lab + Masking pipeline directly in Swagger UI."""
    if is_rate_limited(chat_id):
        raise HTTPException(status_code=429, detail="Rate limit exceeded")

    audio_bytes = await audio.read() if audio else None
    image_bytes = await image.read() if image else None

    result = await process_intake_turn(
        chat_id=chat_id,
        text_message=text,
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
