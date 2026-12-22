from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.orchestrator import Orchestrator


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        environment="test",
        data_dir=tmp_path / "data",
        ollama_timeout_seconds=0.2,
        tool_probe_timeout_seconds=2.0,
        task_retry_base_seconds=0.0,
        task_retry_max_seconds=0.0,
    )


@pytest.fixture
def database(settings: Settings) -> Database:
    settings.ensure_directories()
    db = Database(settings.database_path)
    db.migrate()
    return db


@pytest.fixture
def orchestrator(database: Database, settings: Settings) -> Iterator[Orchestrator]:
    yield Orchestrator(database, settings)
