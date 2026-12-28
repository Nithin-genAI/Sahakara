"""Gnani Prisma v3.0 (REST/chunk-loop/Batch) + Timbre v3.0 TTS."""

# app/services/stt_tts.py
import asyncio
import json
import os
import tempfile
from pathlib import Path

import httpx
from gnani.stt import GnaniSTTClient
from pydub import AudioSegment

from app.config import get_settings

GNANI_BASE_URL = "https://api.vachana.ai"
CYBERCRIME_KEYTERMS = ["UTR", "UPI", "PhonePe", "Google Pay", "Paytm", "OTP", "cybercrime", "bank"]
REST_SUPPORTED_EXTENSIONS = {".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac"}
SUPPORTED_TTS_LANGS = {
    "hi-IN", "en-IN", "bn-IN", "gu-IN", "kn-IN",
    "ml-IN", "mr-IN", "pa-IN", "ta-IN", "te-IN",
}


def get_audio_duration_sec(audio_path: str) -> float:
    audio = AudioSegment.from_file(audio_path)
    return len(audio) / 1000.0


def split_audio_into_chunks(audio_path: str, chunk_ms: int = 25_000) -> list[str]:
    """Slice long voice notes into <=25s WAV chunks for fast Prisma v3.0 REST looping."""
    audio = AudioSegment.from_file(audio_path).set_channels(1)
    chunk_paths: list[str] = []
    for idx, start in enumerate(range(0, len(audio), chunk_ms)):
        chunk = audio[start : start + chunk_ms]
        tmp = tempfile.NamedTemporaryFile(suffix=f"_chunk_{idx}.wav", delete=False)
        chunk.export(tmp.name, format="wav")
        chunk_paths.append(tmp.name)
    return chunk_paths


def _transcribe_single_clip_sync(
    audio_path: str,
    previous_text: str = "",
    language_code: str = "indic-auto",
    language_candidates: list[str] | None = None,
) -> dict:
    """Call Gnani Python SDK (Prisma v3.0) for a <=30s clip."""
    settings = get_settings()
    os.environ["GNANI_API_KEY"] = settings.gnani_api_key
    client = GnaniSTTClient()

    kwargs = {
        "model": "prisma-v3.0",
        "language_code": language_code,
        "keywords": CYBERCRIME_KEYTERMS,
    }
    if language_code == "indic-auto" and language_candidates:
        kwargs["language_candidates"] = language_candidates[:4]
    if previous_text:
        kwargs["previous_text"] = previous_text[-500:]

    return client.transcribe(audio_path, **kwargs)


async def transcribe_via_chunk_loop(audio_path: str) -> tuple[str, str]:
    """
    Fast golden-hour loop for >30s voice notes:
    chunks into 25s segments, auto-detects language on chunk 0, and chains previous_text.
    """
    settings = get_settings()
    candidates = [c.strip() for c in settings.stt_language_candidates.split(",") if c.strip()]
    chunk_paths = await asyncio.to_thread(split_audio_into_chunks, audio_path)

    transcripts: list[str] = []
    detected_lang = "en-IN"
    prev_text = ""

    try:
        for i, chunk_path in enumerate(chunk_paths):
            # Auto-detect on first chunk; reuse detected language on subsequent chunks for stability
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

    return " ".join(transcripts).strip(), detected_lang


async def transcribe_via_gnani_batch(audio_path: str, poll_interval_sec: int = 10) -> tuple[str, str]:
    """
    Gnani Batch Jobs API (create -> start -> poll -> fetch transcript_url).
    Handles long audio up to 4 hours / 10 MB with Prisma v3.0 indic-auto.
    """
    settings = get_settings()
    headers = {"X-API-Key-ID": settings.gnani_api_key}
    config_payload = {
        "model": "prisma-v3.0",
        "mode": "transcribe",
        "language_code": "indic-auto",
        "keywords": CYBERCRIME_KEYTERMS,
    }

    async with httpx.AsyncClient(timeout=60.0) as client:
        # 1. Create batch job
        with open(audio_path, "rb") as f:
            files = {"files": (Path(audio_path).name, f, "application/octet-stream")}
            data = {"config": json.dumps(config_payload)}
            create_resp = await client.post(
                f"{GNANI_BASE_URL}/stt/v3/batch/jobs", headers=headers, data=data, files=files
            )
            create_resp.raise_for_status()
            job_id = create_resp.json()["job_id"]

        # 2. Start batch job
        start_resp = await client.post(
            f"{GNANI_BASE_URL}/stt/v3/batch/jobs/{job_id}/start", headers=headers
        )
        start_resp.raise_for_status()

        # 3. Poll until terminal state (Gnani minimum poll interval: 10s)
        while True:
            await asyncio.sleep(poll_interval_sec)
            status_resp = await client.get(
                f"{GNANI_BASE_URL}/stt/v3/batch/jobs/{job_id}", headers=headers
            )
            status_resp.raise_for_status()
            status = status_resp.json().get("status")
            if status in {"COMPLETED", "PARTIAL_FAILURE"}:
                break
            if status in {"FAILED", "CANCELLED"}:
                raise RuntimeError(f"Gnani batch job {job_id} ended with status: {status}")

        # 4. Fetch completed file transcript URL and download JSON
        files_resp = await client.get(
            f"{GNANI_BASE_URL}/stt/v3/batch/jobs/{job_id}/files",
            headers=headers,
            params={"status": "COMPLETED"},
        )
        files_resp.raise_for_status()
        items = files_resp.json().get("data", [])
        if not items or not items[0].get("transcript_url"):
            return "", "en-IN"

        doc_resp = await client.get(items[0]["transcript_url"])
        doc_resp.raise_for_status()
        doc = doc_resp.json()
        full_text = doc.get("full_transcript") or " ".join(
            seg.get("text", "") for seg in doc.get("segments", [])
        )
        detected_lang = doc.get("language_code") or "en-IN"
        return full_text.strip(), detected_lang


async def transcribe_audio(audio_path: str) -> tuple[str, str]:
    """
    Unified STT entrypoint:
    - <=29s: direct Prisma v3.0 REST via gnani-vachana SDK
    - >29s: routes to chunk-loop (fast) or Gnani Batch API per STT_LONG_AUDIO_MODE
    """
    settings = get_settings()
    duration = await asyncio.to_thread(get_audio_duration_sec, audio_path)

    if duration <= 29.0:
        candidates = [c.strip() for c in settings.stt_language_candidates.split(",") if c.strip()]
        target_path = audio_path
        tmp_wav_path: str | None = None
        if Path(audio_path).suffix.lower() not in REST_SUPPORTED_EXTENSIONS:
            def _convert_to_wav(src: str) -> str:
                audio = AudioSegment.from_file(src).set_channels(1)
                tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
                tmp.close()
                audio.export(tmp.name, format="wav")
                return tmp.name

            tmp_wav_path = await asyncio.to_thread(_convert_to_wav, audio_path)
            target_path = tmp_wav_path
        try:
            res = await asyncio.to_thread(
                _transcribe_single_clip_sync, target_path, "", "indic-auto", candidates
            )
        finally:
            if tmp_wav_path:
                Path(tmp_wav_path).unlink(missing_ok=True)
        return (res.get("transcript") or "").strip(), res.get("detected_language_code") or "en-IN"

    if settings.stt_long_audio_mode == "batch":
        return await transcribe_via_gnani_batch(audio_path)
    return await transcribe_via_chunk_loop(audio_path)


async def synthesize_speech(
    text: str,
    language_code: str = "en-IN",
    voice: str = "Shivani",
    container: str = "ogg",
) -> bytes:
    """
    Synthesize native-language audio via Gnani Timbre v3.0 REST.
    Every Timbre v3.0 voice (e.g., Shivani) speaks all 10 supported Indian languages.
    Returns OGG Opus bytes ready for Telegram sendVoice.
    """
    settings = get_settings()
    lang = language_code if language_code in SUPPORTED_TTS_LANGS else "en-IN"
    payload = {
        "text": text[:2048],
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
        return resp.content
