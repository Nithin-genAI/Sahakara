"""Telegram Bot download, menus, callback helpers & paired voice + text reply helpers."""

# app/services/telegram_client.py
from typing import Optional

import httpx
from app.config import get_settings


def _bot_api(method: str) -> str:
    return f"https://api.telegram.org/bot{get_settings().telegram_bot_token}/{method}"


async def register_bot_commands() -> None:
    """Register lower-left persistent Menu command (/new_case) in Telegram chat UI."""
    commands = [
        {"command": "new_case", "description": "Start a new cybercrime case"},
    ]
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(_bot_api("setMyCommands"), json={"commands": commands})
        resp.raise_for_status()
        await client.post(_bot_api("setChatMenuButton"), json={"menu_button": {"type": "commands"}})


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


async def send_text_reply(
    chat_id: str,
    text: str,
    reply_markup: Optional[dict] = None,
) -> None:
    payload: dict = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(_bot_api("sendMessage"), json=payload)
        resp.raise_for_status()


async def send_voice_reply(chat_id: str, audio_bytes: bytes, caption: str) -> None:
    """Send paired Timbre v3.0 OGG voice note + native-language text caption."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        files = {"voice": ("reply.ogg", audio_bytes, "audio/ogg")}
        data = {"chat_id": chat_id, "caption": caption[:1024]}
        resp = await client.post(_bot_api("sendVoice"), data=data, files=files)
        resp.raise_for_status()


async def send_document_reply(
    chat_id: str,
    file_bytes: bytes,
    filename: str,
    caption: str = "",
) -> None:
    """Send generated PDF acknowledgement receipt directly to the Telegram chat."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        files = {"document": (filename, file_bytes, "application/pdf")}
        data: dict = {"chat_id": chat_id}
        if caption:
            data["caption"] = caption[:1024]
        resp = await client.post(_bot_api("sendDocument"), data=data, files=files)
        resp.raise_for_status()


async def answer_callback_query(callback_query_id: str, text: str = "") -> None:
    payload: dict = {"callback_query_id": callback_query_id}
    if text:
        payload["text"] = text[:200]
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(_bot_api("answerCallbackQuery"), json=payload)
        resp.raise_for_status()


async def edit_message_text(
    chat_id: str,
    message_id: int,
    text: str,
    reply_markup: Optional[dict] = None,
) -> None:
    payload: dict = {"chat_id": chat_id, "message_id": message_id, "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(_bot_api("editMessageText"), json=payload)
        resp.raise_for_status()
