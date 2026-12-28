"""Gnani Prisma v3.0 (REST <=25s chunk-loop) + Timbre v3.0 TTS."""

# app/services/stt_tts.py
import asyncio
import logging
import os
import re
import tempfile
from pathlib import Path

import httpx
from gnani.stt import GnaniSTTClient
from pydub import AudioSegment

from app.config import get_settings

logger = logging.getLogger(__name__)

GNANI_BASE_URL = "https://api.vachana.ai"
CYBERCRIME_KEYTERMS = ["UTR", "UPI", "PhonePe", "Google Pay", "Paytm", "OTP", "cybercrime", "bank"]
SUPPORTED_TTS_LANGS = {
    "hi-IN", "en-IN", "bn-IN", "gu-IN", "kn-IN",
    "ml-IN", "mr-IN", "pa-IN", "ta-IN", "te-IN",
}
_ALLOWED_TIMBRE_TAGS = {"<pauses>", "<exhales>", "<slow>"}


def add_vachana_prosody(text: str, mode: str = "followup") -> str:
    """
    Add sparse, documented Timbre v3.0 audio tags (<pauses>, <exhales>, <slow>)
    only where natural — never shown in Telegram chat text.
    """
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if not clean:
        return ""
    # Split into natural sentences (supports Devanagari danda too)
    parts = [p.strip() for p in re.split(r"(?<=[.!?।])\s+", clean) if p.strip()]
    if not parts:
        return clean

    if mode in {"followup", "handoff"} and len(parts) >= 2:
        parts[0] = f"<exhales> {parts[0]}"
        parts[-1] = f"<pauses> {parts[-1]}"
    elif mode == "confirm" and len(parts) >= 1:
        parts[0] = f"<pauses> <slow> {parts[0]}"
    elif len(parts) >= 2:
        parts[1] = f"<pauses> {parts[1]}"
    return " ".join(parts)


def split_audio_into_chunks(audio_path: str, chunk_ms: int = 25_000) -> list[str]:
    """Normalize any audio format (e.g. Telegram .oga) into <=25s mono WAV chunk(s)."""
    audio = AudioSegment.from_file(audio_path).set_channels(1)
    chunk_paths: list[str] = []
    for idx, start in enumerate(range(0, max(len(audio), 1), chunk_ms)):
        chunk = audio[start : start + chunk_ms]
        tmp = tempfile.NamedTemporaryFile(suffix=f"_chunk_{idx}.wav", delete=False)
        tmp.close()  # Release handle before ffmpeg writes on Windows
        chunk.export(tmp.name, format="wav")
        chunk_paths.append(tmp.name)
    return chunk_paths


def _transcribe_single_clip_sync(
    audio_path: str,
    previous_text: str = "",
    language_code: str = "indic-auto",
    language_candidates: list[str] | None = None,
) -> dict:
    """Call Gnani Python SDK (Prisma v3.0) for a <=30s WAV clip."""
    settings = get_settings()
    os.environ["GNANI_API_KEY"] = settings.gnani_api_key
    client = GnaniSTTClient()

    kwargs: dict = {
        "model": "prisma-v3.0",
        "language_code": language_code,
        "format": "transcribe",  # ITN: normalizes numbers, amounts, dates, UTR digits
        "keywords": CYBERCRIME_KEYTERMS,
    }
    if language_code == "indic-auto" and language_candidates:
        kwargs["language_candidates"] = language_candidates[:4]
    if previous_text:
        kwargs["previous_text"] = previous_text[-500:]

    return client.transcribe(audio_path, **kwargs)


async def transcribe_audio(audio_path: str) -> tuple[str, str]:
    """
    Unified Prisma v3.0 REST STT entrypoint:
    splits any audio (short or long, any format) into <=25s mono WAV chunks,
    auto-detects language on chunk 0, locks it for remaining chunks, and chains previous_text.
    """
    settings = get_settings()
    candidates = [c.strip() for c in settings.stt_language_candidates.split(",") if c.strip()]
    chunk_paths = await asyncio.to_thread(split_audio_into_chunks, audio_path)

    transcripts: list[str] = []
    detected_lang = "en-IN"
    prev_text = ""

    try:
        for i, chunk_path in enumerate(chunk_paths):
            lang_param = "indic-auto" if i == 0 else detected_lang
            res = await asyncio.to_thread(
                _transcribe_single_clip_sync,
                chunk_path,
                prev_text,
                lang_param,
                candidates if i == 0 else None,
            )
            text = (res.get("transcript") or "").strip()
            if i == 0 and res.get("detected_language_code"):
                detected_lang = res["detected_language_code"]
            if text:
                transcripts.append(text)
                prev_text = " ".join(transcripts)
    finally:
        for path in chunk_paths:
            Path(path).unlink(missing_ok=True)

    full_transcript = " ".join(transcripts).strip()
    logger.info(
        "[STT] chunks=%d detected_lang=%s chars=%d",
        len(chunk_paths),
        detected_lang,
        len(full_transcript),
    )
    return full_transcript, detected_lang


async def synthesize_speech(
    text: str,
    language_code: str = "en-IN",
    voice: str = "Shivani",
    container: str = "ogg",
) -> bytes:
    """
    Synthesize native-language audio via Gnani Timbre v3.0 REST.
    Returns OGG Opus bytes ready for Telegram sendVoice.
    """
    settings = get_settings()
    lang = language_code if language_code in SUPPORTED_TTS_LANGS else "en-IN"
    # Preserve only documented Timbre v3.0 prosody tags; strip stray markdown/tags
    cleaned = (text or "").replace("_", " ").replace("*", "").replace("`", "")
    cleaned = re.sub(
        r"<[^>]+>",
        lambda m: m.group(0) if m.group(0) in _ALLOWED_TIMBRE_TAGS else "",
        cleaned,
    )
    clean_text = " ".join(cleaned.split())
    payload = {
        "text": clean_text[:2048],
        "voice": voice,
        "model": "timbre-v3.0",
        "language": lang,
        "audio_config": {
            "sample_rate": 24000,
            "container": container,
        },
    }
    headers = {"X-API-Key-ID": settings.gnani_api_key, "Content-Type": "application/json"}

    async with httpx.AsyncClient(timeout=45.0) as client:
        resp = await client.post(
            f"{GNANI_BASE_URL}/api/v1/tts/inference", headers=headers, json=payload
        )
        resp.raise_for_status()
        audio_bytes = resp.content
    if not audio_bytes:
        raise RuntimeError("Gnani TTS returned empty audio payload.")
    logger.info("[TTS] lang=%s chars=%d bytes=%d", lang, len(payload["text"]), len(audio_bytes))
    return audio_bytes
