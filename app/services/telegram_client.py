"""Telegram Bot download & paired voice + text reply helpers."""

# app/services/telegram_client.py
import httpx
from app.config import get_settings


def _bot_api(method: str) -> str:
    return f"https://api.telegram.org/bot{get_settings().telegram_bot_token}/{method}"


async def download_telegram_file(file_id: str) -> tuple[bytes, str]:
    token = get_settings().telegram_bot_token
    async with httpx.AsyncClient(timeout=30.0) as client:
        meta = await client.get(_bot_api("getFile"), params={"file_id": file_id})
        meta.raise_for_status()
        file_path = meta.json()["result"]["file_path"]

        dl = await client.get(f"https://api.telegram.org/file/bot{token}/{file_path}")
        dl.raise_for_status()
        filename = file_path.split("/")[-1]
        return dl.content, filename


async def send_text_reply(chat_id: str, text: str) -> None:
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(_bot_api("sendMessage"), json={"chat_id": chat_id, "text": text})
        resp.raise_for_status()


async def send_voice_reply(chat_id: str, audio_bytes: bytes, caption: str) -> None:
    """Send paired Timbre v3.0 OGG voice note + native-language text caption."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        files = {"voice": ("reply.ogg", audio_bytes, "audio/ogg")}
        data = {"chat_id": chat_id, "caption": caption[:1024]}
        resp = await client.post(_bot_api("sendVoice"), data=data, files=files)
        resp.raise_for_status()
