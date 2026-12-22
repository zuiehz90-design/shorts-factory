from __future__ import annotations

import pytest
from pydantic import ValidationError

from shorts_factory.config import PROJECT_ROOT, Settings


def test_settings_resolve_paths_under_project_root(tmp_path) -> None:
    settings = Settings(_env_file=None)
    assert settings.database_path == PROJECT_ROOT / "data" / "shorts_factory.db"
    assert settings.resolved_youtube_client_secrets_file == (
        PROJECT_ROOT / "secrets" / "youtube_client_secret.json"
    )
    assert settings.display_path(settings.database_path) == "data/shorts_factory.db"

    custom = Settings(_env_file=None, data_dir=tmp_path / "custom")
    assert custom.database_path == tmp_path / "custom" / "shorts_factory.db"
    assert custom.display_path(custom.database_path) == str(
        tmp_path / "custom" / "shorts_factory.db"
    )


def test_clip_duration_bounds_must_stay_in_shorts_window() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, min_clip_seconds=10)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, max_clip_seconds=90)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, min_clip_seconds=45, max_clip_seconds=30)

    settings = Settings(_env_file=None, min_clip_seconds=25, max_clip_seconds=55)
    assert settings.min_clip_seconds == 25
    assert settings.max_clip_seconds == 55


def test_sf_environment_variables_override_defaults(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("SF_DATA_DIR", str(tmp_path / "envdata"))
    monkeypatch.setenv("SF_OLLAMA_MODEL", "example-model:latest")
    monkeypatch.setenv("SF_TASK_MAX_ATTEMPTS", "5")

    settings = Settings(_env_file=None)
    assert settings.data_dir == tmp_path / "envdata"
    assert settings.ollama_model == "example-model:latest"
    assert settings.task_max_attempts == 5


def test_cpu_whisper_and_ingestion_defaults_match_the_measured_target() -> None:
    settings = Settings(_env_file=None)
    assert settings.whisper_model == "base.en"
    assert settings.whisper_device == "cpu"
    assert settings.whisper_compute_type == "int8"
    assert settings.whisper_cpu_threads == 8
    assert settings.whisper_beam_size == 5
    assert settings.whisper_vad_filter is False
    assert settings.download_timeout_seconds == 60.0
    assert settings.download_chunk_bytes == 1_048_576
