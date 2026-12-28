"""Env loader & shared settings."""

# app/config.py
from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    gnani_api_key: str = ""
    stt_long_audio_mode: str = "chunk"  # "chunk" | "batch"
    stt_language_candidates: str = "hi-IN,en-IN,kn-IN,ta-IN"

    amd_tokenlab_api_key: str = ""
    amd_tokenlab_base_url: str = "https://api.tokenlab.amd.com/v1"
    amd_vlm_model: str = "Qwen4-35B-A3B"

    telegram_bot_token: str = ""

    supabase_url: str = ""
    supabase_service_role_key: str = ""
    supabase_bucket: str = "cybercrime-evidence"

    max_followup_loops: int = 1
    vlm_max_concurrent: int = 4


@lru_cache
def get_settings() -> Settings:
    return Settings()
