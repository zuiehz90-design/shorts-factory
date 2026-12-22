"""Application configuration.

Every setting can be overridden with an ``SF_``-prefixed environment variable
or a local ``.env`` file (see ``.env.example``).
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SF_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Service
    app_name: str = "Shorts Factory"
    service_name: str = "shorts-factory-api"
    environment: Literal["development", "production", "test"] = "development"
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    # Storage
    data_dir: Path = Path("data")

    # External executables
    ffmpeg_path: str = "ffmpeg"
    ffprobe_path: str = "ffprobe"
    tool_probe_timeout_seconds: float = Field(default=5.0, gt=0, le=30)

    # Ollama (local LLM runtime for the agents)
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen2.5:7b-instruct"
    ollama_timeout_seconds: float = Field(default=1.5, gt=0, le=30)

    # Discovery (Researcher): bounded fetches of real feeds and show pages
    discovery_timeout_seconds: float = Field(default=20.0, gt=0, le=120)
    discovery_max_feed_bytes: int = Field(default=20_000_000, ge=1024, le=200_000_000)
    discovery_max_page_bytes: int = Field(default=3_000_000, ge=1024, le=20_000_000)
    discovery_max_feeds_per_run: int = Field(default=12, ge=1, le=100)
    discovery_user_agent: str = (
        "ShortsFactory/0.1 (local research agent; licensed podcast discovery)"
    )

    # Episode ingestion: resumable downloads and content-identity dedupe
    download_timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    download_max_bytes: int = Field(default=500_000_000, ge=1024, le=2_000_000_000)
    download_chunk_bytes: int = Field(default=1_048_576, ge=4096, le=16_777_216)

    # Faster-Whisper (measured on the 16 GB / Intel Iris Xe CPU target)
    whisper_model: str = "base.en"
    whisper_model_dir: Path | None = None
    whisper_device: Literal["cpu", "cuda"] = "cpu"
    whisper_compute_type: str = "int8"
    whisper_cpu_threads: int = Field(default=8, ge=1, le=64)
    whisper_beam_size: int = Field(default=5, ge=1, le=10)
    whisper_language: str = "en"
    whisper_vad_filter: bool = False

    # Background automation (APScheduler triggers persisted in SQLite)
    worker_enabled: bool = True
    worker_poll_seconds: float = Field(default=1.0, ge=0.05, le=60.0)
    worker_task_batch_limit: int = Field(default=1, ge=1, le=20)
    pipeline_interval_seconds: float = Field(default=21_600.0, ge=0.2, le=604_800.0)
    analytics_interval_seconds: float = Field(default=43_200.0, ge=0.2, le=604_800.0)
    automation_max_episodes: int = Field(default=1, ge=1, le=10)
    automation_research_enabled: bool = True
    scheduler_jobs_enabled: bool = True

    # Clip detection (deterministic viral rubric) and rendering
    clip_max_candidates: int = Field(default=3, ge=1, le=10)
    clip_render_top_n: int = Field(default=1, ge=1, le=10)

    # Video output
    render_width: int = Field(default=1080, gt=0)
    render_height: int = Field(default=1920, gt=0)
    render_fps: int = Field(default=30, ge=1, le=60)
    video_encoder: Literal["libx264", "h264_qsv"] = "libx264"
    render_preset: Literal[
        "ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow"
    ] = "veryfast"
    render_crf: int = Field(default=20, ge=0, le=51)
    render_threads: int = Field(default=6, ge=1, le=64)
    render_timeout_seconds: float = Field(default=300.0, gt=0, le=1800)
    render_max_peak_ram_mb: int = Field(default=1200, ge=100, le=16_000)
    loudnorm_integrated_lufs: float = Field(default=-14.0, ge=-30.0, le=-8.0)
    loudnorm_true_peak_db: float = Field(default=-1.5, ge=-9.0, le=0.0)
    loudnorm_lra: float = Field(default=11.0, ge=1.0, le=20.0)
    min_clip_seconds: int = 20
    max_clip_seconds: int = 60

    # Quality gate: measured checks on rendered MP4 files
    qc_loudness_min_lufs: float = Field(default=-17.0, ge=-30.0, le=-8.0)
    qc_loudness_max_lufs: float = Field(default=-12.0, ge=-30.0, le=-8.0)
    qc_max_true_peak_db: float = Field(default=-0.5, ge=-9.0, le=0.0)
    qc_duration_tolerance_ms: int = Field(default=400, ge=50, le=2000)
    qc_subtitle_alignment_tolerance_ms: int = Field(default=70, ge=10, le=500)
    qc_min_file_size_bytes: int = Field(default=100_000, ge=1, le=100_000_000)

    # Episode artwork download for vertical framing (cached under data/thumbnails)
    artwork_download_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    artwork_max_bytes: int = Field(default=15_000_000, ge=1024, le=50_000_000)

    # Task orchestration
    task_max_attempts: int = Field(default=3, ge=1, le=20)
    task_retry_base_seconds: float = Field(default=5.0, ge=0, le=3600)
    task_retry_max_seconds: float = Field(default=300.0, ge=0, le=86400)

    # YouTube (official Data API v3 + Analytics API; credentials stay outside Git)
    youtube_client_secrets_file: Path = Path("secrets/youtube_client_secret.json")
    youtube_token_file: Path = Path("secrets/youtube_token.json")
    youtube_oauth_redirect_uri: str = "http://127.0.0.1:8000/api/youtube/oauth/callback"
    youtube_oauth_scopes: list[str] = Field(
        default_factory=lambda: [
            "https://www.googleapis.com/auth/youtube.upload",
            "https://www.googleapis.com/auth/youtube.readonly",
            "https://www.googleapis.com/auth/yt-analytics.readonly",
        ]
    )
    youtube_category_id: str = Field(default="22", pattern=r"^\d{1,8}$")
    youtube_privacy_status: Literal["private", "unlisted", "public"] = "private"
    youtube_made_for_kids: bool = False
    youtube_upload_chunk_bytes: int = Field(default=8_388_608, ge=262_144, le=67_108_864)
    youtube_upload_timeout_seconds: float = Field(default=120.0, gt=0, le=600)
    youtube_analytics_lookback_days: int = Field(default=365, ge=1, le=3650)
    youtube_data_api_base: str = "https://www.googleapis.com/youtube/v3"
    youtube_upload_api_base: str = "https://www.googleapis.com/upload/youtube/v3"
    youtube_analytics_api_base: str = "https://youtubeanalytics.googleapis.com/v2"

    # Deterministic SEO generation (derived from transcript + license record)
    seo_title_max_length: int = Field(default=100, ge=20, le=100)
    seo_description_max_length: int = Field(default=5000, ge=200, le=5000)
    seo_max_tags: int = Field(default=15, ge=1, le=30)
    seo_tags_max_chars: int = Field(default=450, ge=50, le=500)
    seo_max_hashtags: int = Field(default=5, ge=1, le=10)

    # Browser dashboard during development
    cors_origins: list[str] = Field(
        default_factory=lambda: [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        ]
    )

    @model_validator(mode="after")
    def validate_clip_bounds(self) -> Settings:
        if self.min_clip_seconds < 20 or self.max_clip_seconds > 60:
            raise ValueError("Clip duration bounds must stay within 20-60 seconds.")
        if self.min_clip_seconds >= self.max_clip_seconds:
            raise ValueError("min_clip_seconds must be smaller than max_clip_seconds.")
        return self

    # Resolved paths -------------------------------------------------------

    @property
    def resolved_data_dir(self) -> Path:
        return self.resolve_path(self.data_dir)

    @property
    def database_path(self) -> Path:
        return self.resolved_data_dir / "shorts_factory.db"

    @property
    def models_dir(self) -> Path:
        return self.resolved_data_dir / "models"

    @property
    def downloads_dir(self) -> Path:
        return self.resolved_data_dir / "downloads"

    @property
    def transcripts_dir(self) -> Path:
        return self.resolved_data_dir / "transcripts"

    @property
    def reports_dir(self) -> Path:
        return self.resolved_data_dir / "reports"

    @property
    def renders_dir(self) -> Path:
        return self.resolved_data_dir / "renders"

    @property
    def thumbnails_dir(self) -> Path:
        return self.resolved_data_dir / "thumbnails"

    @property
    def whisper_models_dir(self) -> Path:
        return self.resolved_data_dir / "models" / "whisper"

    @property
    def resolved_whisper_model_dir(self) -> Path | None:
        if self.whisper_model_dir is None:
            return None
        return self.resolve_path(self.whisper_model_dir)

    @property
    def resolved_youtube_client_secrets_file(self) -> Path:
        return self.resolve_path(self.youtube_client_secrets_file)

    @property
    def resolved_youtube_token_file(self) -> Path:
        return self.resolve_path(self.youtube_token_file)

    @staticmethod
    def resolve_path(path: Path) -> Path:
        return path if path.is_absolute() else (PROJECT_ROOT / path)

    def ensure_directories(self) -> None:
        for directory in (
            self.resolved_data_dir,
            self.downloads_dir,
            self.models_dir,
            self.transcripts_dir,
            self.reports_dir,
            self.renders_dir,
            self.thumbnails_dir,
            self.whisper_models_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def display_path(self, path: Path) -> str:
        """Return a stable, readable path without leaking unrelated directories."""
        try:
            return path.resolve().relative_to(PROJECT_ROOT).as_posix()
        except ValueError:
            return str(path)


@lru_cache
def get_settings() -> Settings:
    return Settings()
