from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from shorts_factory.agents import TaskSpec
from shorts_factory.api.app import create_app
from shorts_factory.clock import utc_now
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.orchestrator import Orchestrator
from shorts_factory.pipeline.stages import PIPELINE_STAGES


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def test_health_reports_database_and_live_capabilities(client: TestClient) -> None:
    response = client.get("/api/health")
    assert response.status_code == 200
    payload = response.json()

    assert payload["status"] == "ok"
    assert payload["service"] == "shorts-factory-api"
    assert payload["version"] == "0.1.0"
    assert payload["environment"] == "test"
    assert payload["database"] == {
        "connected": True,
        "schema_version": 4,
        "expected_schema_version": 4,
        "error": None,
    }
    assert payload["agents"] == {
        "registered_count": 10,
        "planned_count": 10,
        "registered": [
            "researcher",
            "rights_gate",
            "ingestor",
            "transcriber",
            "clip_detector",
            "editor",
            "quality_gate",
            "seo",
            "publisher",
            "analytics",
        ],
    }

    system = payload["system"]
    assert system["python_version"].startswith("3.12")
    assert system["cpu_logical"] >= 1
    assert system["memory_total_mb"] > 0
    assert system["memory_available_mb"] > 0

    capabilities = payload["capabilities"]
    # These packages are installed with the project and must import successfully.
    assert capabilities["faster_whisper"]["available"] is True
    assert capabilities["faster_whisper"]["version"] == "1.2.1"
    assert capabilities["opencv"]["available"] is True
    assert capabilities["opencv"]["version"] == "5.1.0.95"
    assert capabilities["yt_dlp"]["available"] is True
    assert capabilities["google_api_client"]["available"] is True

    # Readiness must be consistent with the blockers list reported live.
    assert capabilities["ready"] is (len(capabilities["blockers"]) == 0)
    assert isinstance(capabilities["ollama"]["base_url"], str)
    assert capabilities["ollama"]["configured_model"] == "qwen2.5:7b-instruct"
    assert capabilities["youtube"]["client_secrets_present"] in (True, False)


def test_agents_endpoint_lists_all_ten_pipeline_agents_registered(
    client: TestClient,
) -> None:
    response = client.get("/api/agents")
    assert response.status_code == 200
    payload = response.json()

    assert payload["registered_count"] == 10
    assert payload["planned_count"] == 10
    assert [agent["name"] for agent in payload["registered"]] == [
        "researcher",
        "rights_gate",
        "ingestor",
        "transcriber",
        "clip_detector",
        "editor",
        "quality_gate",
        "seo",
        "publisher",
        "analytics",
    ]
    assert [agent["stage"] for agent in payload["registered"]] == [
        "research",
        "rights_check",
        "ingestion",
        "transcription",
        "clip_detection",
        "editing",
        "quality_control",
        "seo",
        "publishing",
        "analytics",
    ]
    assert [stage["key"] for stage in payload["stages"]] == [
        "research",
        "rights_check",
        "ingestion",
        "transcription",
        "clip_detection",
        "editing",
        "quality_control",
        "seo",
        "publishing",
        "analytics",
    ]
    assert [stage["agent_name"] for stage in payload["stages"]] == [
        stage.agent_name for stage in PIPELINE_STAGES
    ]
    assert [stage["registered"] for stage in payload["stages"]] == [
        True,
        True,
        True,
        True,
        True,
        True,
        True,
        True,
        True,
        True,
    ]
    assert payload["stages"][1]["depends_on"] == ["research"]
    assert payload["stages"][3]["depends_on"] == ["ingestion"]


def test_openapi_and_root_are_served(client: TestClient) -> None:
    openapi = client.get("/openapi.json")
    assert openapi.status_code == 200
    paths = openapi.json()["paths"]
    assert "/api/health" in paths
    assert "/api/agents" in paths
    assert "/api/sources" in paths
    assert "/api/rights/checks" in paths
    assert "/api/podcasts" in paths
    assert "/api/podcasts/{podcast_id}/transcript" in paths
    assert "/api/clips" in paths
    assert "/api/clips/{clip_id}" in paths
    assert "/api/renders" in paths
    assert "/api/renders/{render_id}/file" in paths
    assert "/api/tasks" in paths
    assert "/api/youtube/status" in paths
    assert "/api/youtube/oauth/start" in paths
    assert "/api/youtube/oauth/callback" in paths
    assert "/api/clips/{clip_id}/seo" in paths
    assert "/api/clips/{clip_id}/publication" in paths
    assert "/api/clips/{clip_id}/publish" in paths
    assert "/api/publications" in paths
    assert "/api/analytics/summary" in paths
    assert "/api/analytics/snapshots" in paths
    assert "/api/analytics/insights" in paths
    assert "/api/analytics/sync" in paths
    assert "/api/scheduler/status" in paths
    assert "/api/scheduler/start" in paths
    assert "/api/scheduler/stop" in paths
    assert "/api/scheduler/tick" in paths

    root = client.get("/", follow_redirects=False)
    # Once the dashboard is built, "/" redirects to the mounted app; otherwise
    # it returns service metadata. Either is valid for the scaffold.
    if root.status_code == 200:
        assert root.json()["health"] == "/api/health"
    else:
        assert root.status_code in (307, 308)
        assert root.headers["location"] == "/app/"


def test_startup_recovers_tasks_interrupted_by_a_previous_process(
    settings: Settings,
) -> None:
    settings.ensure_directories()
    database = Database(settings.database_path)
    database.migrate()
    orchestrator = Orchestrator(database, settings)
    task, _ = orchestrator.submit_task(
        TaskSpec(agent_name="researcher", idempotency_key="interrupted-at-startup")
    )
    claimed = orchestrator.store.claim_task(task.id, now=utc_now())
    assert claimed is not None and claimed.status == "running"

    with TestClient(create_app(settings)) as test_client:
        assert test_client.get("/api/health").status_code == 200
        recovered = test_client.app.state.orchestrator.get_task(task.id)

    assert recovered is not None
    assert recovered.status == "retrying"
    assert recovered.error_type == "TaskInterrupted"
    assert recovered.attempt == 1
