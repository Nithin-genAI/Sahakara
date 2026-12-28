"""FastAPI app: Telegram webhook + local /test endpoint."""

# app/main.py
import logging
import time
from collections import defaultdict
from typing import Optional

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile

from app.services.pipeline import process_intake_turn
from app.services.telegram_client import (
    download_telegram_file,
    send_text_reply,
    send_voice_reply,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="Golden-Hour Cybercrime Intake API", version="0.1.0")

# Step 6: Lightweight per-user rate limiter (max 8 messages / 60s)
_RATE_WINDOW: dict[str, list[float]] = defaultdict(list)


def is_rate_limited(user_key: str, max_hits: int = 8, window_sec: int = 60) -> bool:
    now = time.time()
    _RATE_WINDOW[user_key] = [t for t in _RATE_WINDOW[user_key] if now - t < window_sec]
    if len(_RATE_WINDOW[user_key]) >= max_hits:
        return True
    _RATE_WINDOW[user_key].append(now)
    return False


async def _handle_telegram_update(update: dict) -> None:
    msg = update.get("message") or {}
    chat_id = str(msg.get("chat", {}).get("id", ""))
    if not chat_id or is_rate_limited(chat_id):
        return

    try:
        text_msg = msg.get("text") or msg.get("caption")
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

        if result.get("reply_audio_bytes"):
            await send_voice_reply(chat_id, result["reply_audio_bytes"], result["reply_text"])
        else:
            await send_text_reply(chat_id, result["reply_text"])
    except Exception:
        logger.exception("[Telegram] Failed processing update for chat_id=%s", chat_id)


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
        "tts_audio_size_bytes": len(result["reply_audio_bytes"] or b""),
    }
