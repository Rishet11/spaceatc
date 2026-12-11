"""
backend/config.py — Application settings loaded from .env via pydantic-settings.

Usage:
    from backend.config import settings
    print(settings.celestrak_base_url)

LLM: all AI calls use Groq via the `groq` package.
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- CelesTrak ---
    celestrak_base_url: str = "https://celestrak.org/NORAD/elements/gp.php"

    # --- Space-Track.org (optional backup) ---
    space_track_username: str = ""
    space_track_password: str = ""

    # --- LLM (Gemini) ---
    # gemini-3.5-flash is the current served model (verified live). Note
    # 1.5-flash was retired and 2.0-flash was shut down on 2026-06-01, which is
    # what produced the 404s in the deploy logs. Override via the GEMINI_MODEL
    # env var if the deployment key serves a different model (no code change).
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash"

    # --- LLM (Groq) ---
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-120b"
    # Optional knobs for gpt-oss on Groq, off by default (no behaviour change).
    # GROQ_REASONING_EFFORT: low | medium | high. GROQ_MAX_TOKENS overrides the
    # per-call completion budget (256 by default in backend/llm.py).
    groq_reasoning_effort: str = ""
    groq_max_tokens: int = 0

    # --- Sentry agent tracing (backend/observability.py) ---
    # Tracing stays off until SENTRY_DSN is set. Never commit a real DSN.
    sentry_dsn: str = ""
    sentry_environment: str = "development"
    sentry_traces_sample_rate: float = 1.0
    # Record prompts, model output and tool arguments on spans. The prompts
    # here are orbital telemetry, not user data, so this defaults to on.
    sentry_record_ai_io: bool = True

    # --- Database ---
    sqlite_path: str = "./spaceatc.db"

    # --- WebSocket / TLE refresh ---
    websocket_ping_interval: int = 5       # seconds
    tle_refresh_interval: int = 3600       # seconds

    # --- Conjunction screening thresholds ---
    screening_distance_km: float = 5.0
    pc_alert_threshold: float = 1e-4
    pc_safe_threshold: float = 1e-6


# Singleton — import this everywhere instead of constructing Settings() per call.
settings = Settings()
