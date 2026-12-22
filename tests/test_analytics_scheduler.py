from __future__ import annotations

import json
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from shorts_factory.agents.analytics import AnalyticsAgent
from shorts_factory.agents.base import AgentError, AgentResult, AgentTask, BaseAgent, TaskSpec
from shorts_factory.agents.publisher import PublisherAgent
from shorts_factory.agents.seo import SeoAgent
from shorts_factory.analytics import (
    CALIBRATION_MAX_RELATIVE_SHIFT,
    CALIBRATION_METHOD,
    AnalyticsBlockedError,
    AnalyticsService,
    compute_calibrated_weights,
)
from shorts_factory.clipping import RUBRIC_WEIGHTS, load_active_rubric_weights
from shorts_factory.clock import parse_iso, to_iso, utc_now
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.orchestrator import Orchestrator
from shorts_factory.scheduler import AutomationScheduler
from shorts_factory.youtube_auth import build_preflight

CLIP_TEXT = (
    "Wildfires destroyed sixty percent of the forest canopy. "
    "Volunteers rebuilt the trails and raised millions of dollars for the repairs."
)


def _write_desktop_secrets(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "test-client.apps.googleusercontent.com",
                    "client_secret": "test-client-secret",
                    "auth_uri": "https://accounts.google.com/o/oauth2/v2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "redirect_uris": ["http://127.0.0.1:8000/api/youtube/oauth/callback"],
                }
            }
        ),
        encoding="utf-8",
    )


def _oauth_settings(settings: Settings, tmp_path: Path) -> Settings:
    secrets_path = tmp_path / "client_secret.json"
    token_path = tmp_path / "token.json"
    _write_desktop_secrets(secrets_path)
    token_path.write_text(
        json.dumps(
            {
                "access_token": "analytics-access",
                "refresh_token": "analytics-refresh",
                "token_type": "Bearer",
                "scopes": list(settings.youtube_oauth_scopes),
                "scope": " ".join(settings.youtube_oauth_scopes),
                "expires_at": to_iso(utc_now() + timedelta(hours=1)),
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        ),
        encoding="utf-8",
    )
    return settings.model_copy(
        update={
            "youtube_client_secrets_file": secrets_path,
            "youtube_token_file": token_path,
        }
    )


def _insert_clip(
    database: Database,
    tmp_path: Path,
    *,
    suffix: str,
    start_ms: int,
    hook_score: float,
    clarity_score: float,
    emotion_score: float,
    novelty_score: float,
    retention_score: float,
    video_id: str | None = None,
    published_at: str | None = None,
) -> dict[str, int]:
    with database.connection() as conn:
        existing_source = conn.execute(
            "SELECT id FROM sources WHERE url = 'https://example.com/feed.xml'"
        ).fetchone()
        if existing_source is None:
            license_id = conn.execute(
                """
                INSERT INTO licenses (
                    name, spdx_id, license_type, url, commercial_use_allowed,
                    derivatives_allowed, attribution_required, share_alike_required
                )
                VALUES (
                    'Creative Commons Attribution 4.0', 'CC-BY-4.0', 'creative_commons',
                    'https://creativecommons.org/licenses/by/4.0/', 1, 1, 1, 0
                )
                """
            ).lastrowid
            source_id = int(
                conn.execute(
                    """
                    INSERT INTO sources (
                        name, platform, url, language, license_id, rights_status,
                        rights_evidence_url, active
                    )
                    VALUES (
                        'Harbor Radio', 'rss', 'https://example.com/feed.xml', 'en',
                        ?, 'verified', 'https://example.com/license', 1
                    )
                    """,
                    (license_id,),
                ).lastrowid
            )
        else:
            source_id = int(existing_source["id"])
        podcast_id = int(
            conn.execute(
                """
                INSERT INTO podcasts (
                    source_id, external_id, title, webpage_url, media_url, language, status
                )
                VALUES (
                    ?, ?, 'Harbor Stories', ?, 'https://example.com/audio.mp3',
                    'en', 'transcribed'
                )
                """,
                (source_id, f"ep-{suffix}", f"https://example.com/episode-{suffix}"),
            ).lastrowid
        )
        words = CLIP_TEXT.split()
        step_ms = 28_000 // len(words)
        transcript_id = int(
            conn.execute(
                """
                INSERT INTO transcripts (
                    podcast_id, status, model, language, duration_ms, segment_count, word_count
                )
                VALUES (?, 'completed', 'test-model', 'en', 30000, 1, ?)
                """,
                (podcast_id, len(words)),
            ).lastrowid
        )
        segment_id = int(
            conn.execute(
                """
                INSERT INTO transcript_segments (
                    transcript_id, segment_index, start_ms, end_ms, text
                )
                VALUES (?, 0, ?, ?, ?)
                """,
                (transcript_id, start_ms, start_ms + 28_000, CLIP_TEXT),
            ).lastrowid
        )
        for index, word in enumerate(words):
            word_start = start_ms + index * step_ms
            conn.execute(
                """
                INSERT INTO transcript_words (
                    segment_id, word_index, start_ms, end_ms, word, probability
                )
                VALUES (?, ?, ?, ?, ?, 0.95)
                """,
                (
                    segment_id,
                    index,
                    word_start,
                    word_start + max(100, step_ms - 40),
                    word,
                ),
            )
        clip_id = int(
            conn.execute(
                """
                INSERT INTO clips (
                    podcast_id, transcript_id, start_ms, end_ms, duration_ms, text,
                    hook, title, status, dedupe_hash
                )
                VALUES (?, ?, ?, ?, 28000, ?, ?, ?, 'qc_passed', ?)
                """,
                (
                    podcast_id,
                    transcript_id,
                    start_ms,
                    start_ms + 28_000,
                    CLIP_TEXT,
                    "Wildfires destroyed sixty percent of the forest canopy.",
                    f"Clip {suffix}",
                    f"digest-{suffix}",
                ),
            ).lastrowid
        )
        total = round(
            (
                hook_score * 0.25
                + clarity_score * 0.20
                + emotion_score * 0.20
                + novelty_score * 0.20
                + retention_score * 0.15
            ),
            2,
        )
        conn.execute(
            """
            INSERT INTO clip_scores (
                clip_id, total_score, hook_score, emotion_score, clarity_score,
                novelty_score, retention_score, rationale, model, prompt_version
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 'measured fixture', 'test', 'v1')
            """,
            (
                clip_id,
                total,
                hook_score,
                emotion_score,
                clarity_score,
                novelty_score,
                retention_score,
            ),
        )
        video_path = tmp_path / f"clip-{suffix}.mp4"
        video_path.write_bytes(b"\x01" * 512)
        render_id = int(
            conn.execute(
                """
                INSERT INTO renders (
                    clip_id, version, status, output_path, width, height, fps,
                    duration_ms, subtitle_style, edit_plan_json, qc_status
                )
                VALUES (
                    ?, 1, 'completed', ?, 1080, 1920, 30, 28000,
                    'hormozi-word-sync-v1', '{}', 'passed'
                )
                """,
                (clip_id, str(video_path)),
            ).lastrowid
        )
        result = {
            "source_id": source_id,
            "podcast_id": podcast_id,
            "transcript_id": transcript_id,
            "clip_id": clip_id,
            "render_id": render_id,
        }
        if video_id is not None:
            publication_id = int(
                conn.execute(
                    """
                    INSERT INTO publications (
                        clip_id, render_id, platform, status, title, description,
                        tags_json, hashtags_json, category_id, privacy_status,
                        youtube_video_id, youtube_url, published_at
                    )
                    VALUES (
                        ?, ?, 'youtube', 'published', ?, 'real published fixture',
                        '[]', '[]', '22', 'private', ?, ?, ?
                    )
                    """,
                    (
                        clip_id,
                        render_id,
                        f"Clip {suffix}",
                        video_id,
                        f"https://www.youtube.com/shorts/{video_id}",
                        published_at or "2026-12-01T00:00:00.000Z",
                    ),
                ).lastrowid
            )
            result["publication_id"] = publication_id
    return result


def _seed_published_pair(
    database: Database, tmp_path: Path
) -> tuple[dict[str, int], dict[str, int]]:
    high = _insert_clip(
        database,
        tmp_path,
        suffix="high",
        start_ms=0,
        hook_score=95,
        clarity_score=50,
        emotion_score=50,
        novelty_score=50,
        retention_score=50,
        video_id="VID_HIGH",
        published_at="2026-12-01T00:00:00.000Z",
    )
    low = _insert_clip(
        database,
        tmp_path,
        suffix="low",
        start_ms=40_000,
        hook_score=30,
        clarity_score=50,
        emotion_score=50,
        novelty_score=50,
        retention_score=50,
        video_id="VID_LOW",
        published_at="2026-12-02T00:00:00.000Z",
    )
    return high, low


def _analytics_handler(
    *, retention_by_video: dict[str, float] | None = None
) -> tuple[Any, list[dict[str, Any]]]:
    retention = retention_by_video or {"VID_HIGH": 72.5, "VID_LOW": 28.0}
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "youtubeanalytics.googleapis.com"
        assert request.url.path == "/v2/reports"
        assert request.headers["Authorization"] == "Bearer analytics-access"
        params = dict(request.url.params)
        calls.append(params)
        assert params["ids"] == "channel==MINE"
        assert "averageViewPercentage" in params["metrics"]
        assert "views" in params["metrics"]
        assert params["startDate"] <= params["endDate"]
        video_id = params["filters"].removeprefix("video==")
        view_pct = retention[video_id]
        views = 5000 if video_id == "VID_HIGH" else 300
        likes = 400 if video_id == "VID_HIGH" else 12
        headers = [
            {"name": "views", "columnType": "INTEGER"},
            {"name": "estimatedMinutesWatched", "columnType": "FLOAT"},
            {"name": "averageViewDuration", "columnType": "FLOAT"},
            {"name": "averageViewPercentage", "columnType": "FLOAT"},
            {"name": "likes", "columnType": "INTEGER"},
            {"name": "comments", "columnType": "INTEGER"},
            {"name": "shares", "columnType": "INTEGER"},
            {"name": "subscribersGained", "columnType": "INTEGER"},
        ]
        rows = [
            [
                views,
                1280.5 if video_id == "VID_HIGH" else 41.0,
                20.3 if video_id == "VID_HIGH" else 7.9,
                view_pct,
                likes,
                22 if video_id == "VID_HIGH" else 1,
                9 if video_id == "VID_HIGH" else 0,
                18 if video_id == "VID_HIGH" else 1,
            ]
        ]
        return httpx.Response(
            200,
            json={
                "kind": "youtubeAnalytics#resultTable",
                "columnHeaders": headers,
                "rows": rows,
            },
        )

    return handler, calls


# ---------------------------------------------------------------------------
# Analytics: honest no-data, calibration math, real API ingestion
# ---------------------------------------------------------------------------


def test_analytics_reports_honestly_with_no_published_videos(
    database: Database, settings: Settings
) -> None:
    service = AnalyticsService(database, settings)
    result = service.sync()
    assert result["status"] == "no_published_videos"
    assert result["published_video_count"] == 0
    assert result["snapshots_created"] == 0
    assert result["scoring_adjustment"]["created"] is False
    assert result["scoring_adjustment"]["reason"] == "no_published_videos"
    assert "No metrics were invented" in result["message"]
    with database.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM analytics_snapshots").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM analytics_insights").fetchone()[0] == 0
        assert (
            conn.execute("SELECT COUNT(*) FROM scoring_weight_adjustments").fetchone()[0] == 0
        )
    weights, adjustment_id, source = load_active_rubric_weights(database)
    assert weights == RUBRIC_WEIGHTS
    assert adjustment_id is None
    assert source == "base_rubric"
    summary = service.summary()
    assert summary["real_data_available"] is False
    assert summary["published_video_count"] == 0
    assert summary["active_weight_adjustment"] is None

    task = AgentTask(
        id=1,
        stage="analytics",
        agent_name="analytics",
        idempotency_key="analytics:test:no-published",
        attempt=1,
        max_attempts=3,
        payload={},
    )
    import asyncio

    agent_result = asyncio.run(AnalyticsAgent(database, settings).execute(task))
    assert agent_result.output["status"] == "no_published_videos"
    assert agent_result.output["real_data_available"] is False
    assert agent_result.output["snapshots_created"] == 0
    assert agent_result.output["scoring_adjustment"]["created"] is False
    assert agent_result.next_tasks == []


def test_calibrated_weights_require_real_samples_and_are_bounded_and_deterministic() -> None:
    insufficient = compute_calibrated_weights([])
    assert insufficient["created"] is False
    assert insufficient["reason"] == "insufficient_real_samples"
    assert insufficient["sample_size"] == 0

    single = [
        {
            "clip_id": 1,
            "average_view_percentage": 50.0,
            "subscores": {"hook": 80, "self_contained": 80, "emotional_payoff": 80,
                          "quotable_density": 80, "length_fit": 80},
        },
        {
            "clip_id": 2,
            "average_view_percentage": None,
            "subscores": {"hook": 20, "self_contained": 20, "emotional_payoff": 20,
                          "quotable_density": 20, "length_fit": 20},
        },
    ]
    not_enough = compute_calibrated_weights(single)
    assert not_enough["created"] is False
    assert not_enough["reason"] == "insufficient_real_samples"
    assert not_enough["sample_size"] == 1

    samples = [
        {
            "clip_id": 1,
            "average_view_percentage": 72.5,
            "subscores": {
                "hook": 95,
                "self_contained": 50,
                "emotional_payoff": 50,
                "quotable_density": 50,
                "length_fit": 50,
            },
        },
        {
            "clip_id": 2,
            "average_view_percentage": 28.0,
            "subscores": {
                "hook": 30,
                "self_contained": 50,
                "emotional_payoff": 50,
                "quotable_density": 50,
                "length_fit": 50,
            },
        },
    ]
    first = compute_calibrated_weights(samples)
    second = compute_calibrated_weights(list(reversed(samples)))
    assert first["created"] is True
    assert first["reason"] == "calibrated"
    assert first["sample_size"] == 2
    assert first == second
    assert abs(sum(first["adjusted_weights"].values()) - 1.0) < 1e-6
    assert all(weight > 0 for weight in first["adjusted_weights"].values())
    assert first["adjusted_weights"]["hook"] > first["base_weights"]["hook"]
    assert first["adjusted_weights"]["self_contained"] < first["base_weights"]["self_contained"]
    low_bound = 1.0 - CALIBRATION_MAX_RELATIVE_SHIFT
    high_bound = 1.0 + CALIBRATION_MAX_RELATIVE_SHIFT
    for factor in first["factors"].values():
        assert low_bound <= factor <= high_bound
    assert first["deltas"]["hook"] > 0
    assert first["performance_metric"] == "average_view_percentage"


def test_analytics_sync_fetches_real_reports_stores_snapshots_and_logs_calibration(
    database: Database, settings: Settings, tmp_path: Path
) -> None:
    high, low = _seed_published_pair(database, tmp_path)
    oauth_settings = _oauth_settings(settings, tmp_path)
    assert build_preflight(oauth_settings).ready is True
    handler, calls = _analytics_handler()
    client = httpx.Client(transport=httpx.MockTransport(handler))
    service = AnalyticsService(database, oauth_settings, http_client=client)
    fixed_now = parse_iso("2026-12-21T12:00:00.000Z")
    try:
        result = service.sync(now=fixed_now)
    finally:
        client.close()
    assert result["status"] == "synced"
    assert result["published_video_count"] == 2
    assert result["snapshots_created"] == 2
    assert result["videos_without_data"] == 0
    assert len(calls) == 2
    filters = {call["filters"] for call in calls}
    assert filters == {"video==VID_HIGH", "video==VID_LOW"}
    for call in calls:
        assert call["startDate"] <= call["endDate"]
        assert call["startDate"] == "2026-12-01" or call["startDate"] == "2026-12-02"

    calibration = result["scoring_adjustment"]
    assert calibration["created"] is True
    assert calibration["sample_size"] == 2
    assert calibration["adjusted_weights"]["hook"] > calibration["base_weights"]["hook"]
    assert calibration["adjustment_id"] is not None
    assert calibration["insight_id"] is not None
    assert calibration["rationale"].startswith(CALIBRATION_METHOD)
    assert "high-performer mean 72.50%" in calibration["rationale"]
    assert "low-performer mean 28.00%" in calibration["rationale"]

    with database.connection() as conn:
        snapshots = conn.execute(
            "SELECT * FROM analytics_snapshots ORDER BY publication_id"
        ).fetchall()
        assert len(snapshots) == 2
        assert {row["source"] for row in snapshots} == {"youtube_analytics_api"}
        by_pub = {int(row["publication_id"]): row for row in snapshots}
        assert by_pub[high["publication_id"]]["views"] == 5000
        assert by_pub[high["publication_id"]]["average_view_percentage"] == pytest.approx(72.5)
        assert by_pub[high["publication_id"]]["likes"] == 400
        assert by_pub[low["publication_id"]]["views"] == 300
        assert by_pub[low["publication_id"]]["average_view_percentage"] == pytest.approx(28.0)
        assert {row["captured_at"] for row in snapshots} == {to_iso(fixed_now)}

        publications = conn.execute(
            "SELECT analytics_synced_at FROM publications ORDER BY id"
        ).fetchall()
        assert {row["analytics_synced_at"] for row in publications} == {to_iso(fixed_now)}

        insight = conn.execute("SELECT * FROM analytics_insights").fetchone()
        assert insight is not None
        assert insight["insight_type"] == "scoring_calibration"
        assert insight["model"] == "analytics-calibration-v1"
        assert insight["prompt_version"] == CALIBRATION_METHOD
        metrics = json.loads(insight["metrics_json"])
        assert metrics["sample_size"] == 2
        assert metrics["high_performance_mean"] == pytest.approx(72.5)
        assert metrics["low_performance_mean"] == pytest.approx(28.0)
        recommendations = json.loads(insight["recommendations_json"])
        assert {item["dimension"] for item in recommendations} == set(RUBRIC_WEIGHTS)

        adjustment = conn.execute(
            "SELECT * FROM scoring_weight_adjustments WHERE is_active = 1"
        ).fetchone()
        assert adjustment is not None
        assert int(adjustment["sample_size"]) == 2
        assert adjustment["method"] == CALIBRATION_METHOD
        assert adjustment["rationale"] == calibration["rationale"]

    weights, adjustment_id, weight_source = load_active_rubric_weights(database)
    assert weight_source == "analytics_calibration"
    assert adjustment_id == calibration["adjustment_id"]
    assert weights["hook"] > RUBRIC_WEIGHTS["hook"]
    assert weights == calibration["adjusted_weights"]
    summary = service.summary()
    assert summary["published_video_count"] == 2
    assert summary["snapshot_count"] == 2
    assert summary["insight_count"] == 1
    assert summary["real_data_available"] is True
    assert summary["active_weight_adjustment"]["id"] == calibration["adjustment_id"]

    # Re-syncing at the same captured_at upserts the same two snapshots and does
    # not log a duplicate active weight adjustment.
    handler2, calls2 = _analytics_handler()
    client2 = httpx.Client(transport=httpx.MockTransport(handler2))
    try:
        second = AnalyticsService(
            database, oauth_settings, http_client=client2
        ).sync(now=fixed_now)
    finally:
        client2.close()
    assert len(calls2) == 2
    assert second["snapshots_created"] == 2
    assert second["scoring_adjustment"]["created"] is False
    assert second["scoring_adjustment"]["reason"] == "already_applied"
    with database.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM analytics_snapshots").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM analytics_insights").fetchone()[0] == 1
        assert (
            conn.execute("SELECT COUNT(*) FROM scoring_weight_adjustments").fetchone()[0] == 1
        )


def test_analytics_sync_is_blocked_without_oauth_and_creates_nothing(
    database: Database, settings: Settings, tmp_path: Path
) -> None:
    _seed_published_pair(database, tmp_path)
    service = AnalyticsService(database, settings)
    with pytest.raises(AnalyticsBlockedError) as exc_info:
        service.sync()
    assert any("client secrets file is missing" in blocker for blocker in exc_info.value.blockers)
    with database.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM analytics_snapshots").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM analytics_insights").fetchone()[0] == 0
        assert (
            conn.execute("SELECT COUNT(*) FROM scoring_weight_adjustments").fetchone()[0] == 0
        )
    summary = service.summary()
    assert summary["published_video_count"] == 2
    assert summary["snapshot_count"] == 0
    assert summary["real_data_available"] is False
    assert summary["active_weight_adjustment"] is None


# ---------------------------------------------------------------------------
# Scheduler persistence, recovery, duplicate suppression, retry/backoff
# ---------------------------------------------------------------------------


def _insert_clip_fixture_for_scheduler(
    database: Database, settings: Settings, tmp_path: Path
) -> dict[str, int]:
    fixture = _insert_clip(
        database,
        tmp_path,
        suffix="sched",
        start_ms=0,
        hook_score=90,
        clarity_score=85,
        emotion_score=80,
        novelty_score=80,
        retention_score=78,
    )
    return fixture


def test_scheduler_persists_jobs_restarts_and_records_worker_runs(
    database: Database, settings: Settings
) -> None:
    scheduler_settings = settings.model_copy(
        update={
            "worker_poll_seconds": 0.2,
            "pipeline_interval_seconds": 3600.0,
            "analytics_interval_seconds": 3600.0,
        }
    )
    orchestrator = Orchestrator(database, scheduler_settings)
    scheduler = AutomationScheduler(orchestrator, scheduler_settings)
    jobs = scheduler.ensure_default_jobs()
    assert [job["id"] for job in jobs] == [
        "durable_task_worker",
        "pipeline_tick",
        "analytics_sync",
    ]
    status = scheduler.status()
    assert status["running"] is False
    assert status["scheduler_enabled"] is False
    assert len(status["jobs"]) == 3
    assert status["jobs"][0]["next_run_at"] is None

    try:
        started = scheduler.start()
        assert started["running"] is True
        assert started["scheduler_enabled"] is True
        assert started["started_at"] is not None
        assert all(job["next_run_at"] is not None for job in started["jobs"])
        assert {job["handler"] for job in started["jobs"]} == {
            "task_worker",
            "pipeline_tick",
            "analytics_sync",
        }
        deadline = time.monotonic() + 5.0
        worker_row = None
        while time.monotonic() < deadline:
            worker_row = next(
                job for job in scheduler.list_jobs() if job["id"] == "durable_task_worker"
            )
            if worker_row["last_run_at"] is not None:
                break
            time.sleep(0.05)
        assert worker_row is not None
        assert worker_row["last_run_at"] is not None
        assert worker_row["last_status"] == "succeeded"
        assert worker_row["last_error"] is None
        assert scheduler.status()["last_tick_at"] is not None
    finally:
        stopped = scheduler.stop()
    assert stopped["running"] is False
    assert stopped["scheduler_enabled"] is False
    assert stopped["stopped_at"] is not None

    # Restart recovery: a brand-new scheduler instance and orchestrator read
    # the same persisted jobs without duplicating them.
    restarted = AutomationScheduler(
        Orchestrator(database, scheduler_settings), scheduler_settings
    )
    recovered_jobs = restarted.ensure_default_jobs()
    assert len(recovered_jobs) == 3
    assert [job["id"] for job in recovered_jobs] == [
        "durable_task_worker",
        "pipeline_tick",
        "analytics_sync",
    ]
    recovered_worker = next(job for job in recovered_jobs if job["id"] == "durable_task_worker")
    assert recovered_worker["last_run_at"] == worker_row["last_run_at"]
    try:
        restarted_status = restarted.start()
        assert restarted_status["running"] is True
        assert len(restarted_status["jobs"]) == 3
    finally:
        restarted.stop()


def test_scheduler_pipeline_tick_suppresses_duplicate_research_jobs(
    database: Database, settings: Settings
) -> None:
    with database.connection() as conn:
        conn.execute(
            """
            INSERT INTO sources (name, platform, url, language, rights_status, active)
            VALUES ('Harbor Radio', 'rss', 'https://example.com/feed.xml', 'en', 'verified', 1)
            """
        )
    scheduler = AutomationScheduler(Orchestrator(database, settings), settings)
    fixed_now = parse_iso("2026-12-21T12:00:00.000Z")
    first = scheduler.pipeline_tick(research_enabled=True, now=fixed_now)
    assert first["status"] == "enqueued"
    assert len(first["enqueued"]) == 1
    first_research = first["enqueued"][0]
    assert first_research["agent_name"] == "researcher"
    assert first_research["created"] is True
    assert first_research["idempotency_key"].startswith("scheduler:research:")

    second = scheduler.pipeline_tick(research_enabled=True, now=fixed_now)
    assert len(second["enqueued"]) == 1
    again = second["enqueued"][0]
    assert again["idempotency_key"] == first_research["idempotency_key"]
    assert again["task_id"] == first_research["task_id"]
    assert again["created"] is False
    with database.connection() as conn:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE agent_name = 'researcher'"
        ).fetchall()
    assert len(rows) == 1
    assert json.loads(rows[0]["payload_json"])["feed_urls"] == [
        "https://example.com/feed.xml"
    ]

    skipped = scheduler.pipeline_tick(research_enabled=False, now=fixed_now)
    assert skipped["skipped"]["research"] == "disabled_for_this_tick"


def test_scheduler_tick_runs_seo_then_records_exact_publisher_blocker_and_is_idempotent(
    database: Database, settings: Settings, tmp_path: Path
) -> None:
    fixture = _insert_clip_fixture_for_scheduler(database, settings, tmp_path)
    orchestrator = Orchestrator(database, settings)
    orchestrator.register(SeoAgent(database, settings))
    orchestrator.register(PublisherAgent(database, settings))
    scheduler = AutomationScheduler(orchestrator, settings)
    fixed_now = parse_iso("2026-12-21T12:00:00.000Z")
    first = scheduler.pipeline_tick(research_enabled=False, now=fixed_now)
    assert first["enqueued"][0]["agent_name"] == "seo"
    assert first["enqueued"][0]["created"] is True
    assert first["skipped"]["research"] == "disabled_for_this_tick"

    ticked = scheduler.tick_now(research_enabled=False, drain=True)
    assert ticked["analytics"]["status"] == "no_published_videos"
    assert ticked["pipeline"]["enqueued"][0]["agent_name"] == "seo"
    assert ticked["pipeline"]["enqueued"][0]["created"] is False
    names = [task["agent_name"] for task in ticked["executed_tasks"]]
    assert names == ["seo", "publisher"]
    assert ticked["executed_tasks"][0]["status"] == "succeeded"
    publisher_run = ticked["executed_tasks"][1]
    assert publisher_run["status"] == "failed"
    assert publisher_run["error_type"] == "PermanentAgentError"
    assert "client secrets file is missing" in publisher_run["error_message"]
    assert ticked["ok"] is False
    assert len(ticked["failed_tasks"]) == 1

    with database.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM seo_metadata").fetchone()[0] == 1
        publication = conn.execute("SELECT * FROM publications").fetchone()
        assert publication is not None
        assert publication["status"] == "failed"
        assert publication["youtube_video_id"] is None
        assert "client secrets file is missing" in publication["error"]
        task_rows = conn.execute("SELECT idempotency_key FROM tasks").fetchall()
    keys = [row["idempotency_key"] for row in task_rows]
    assert f"seo:clip:{fixture['clip_id']}" in keys
    assert f"publish:clip:{fixture['clip_id']}" in keys

    second = scheduler.tick_now(research_enabled=False, drain=True)
    assert second["ok"] is True
    assert second["executed_tasks"] == []
    assert second["pipeline"]["status"] == "idle"
    assert second["pipeline"]["enqueued"] == []
    assert second["pipeline"]["skipped"]["publisher_retry"]["reason"] == (
        "youtube_oauth_not_ready"
    )
    with database.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM seo_metadata").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM publications").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 2


def test_scheduler_drains_retry_through_durable_store_and_records_attempts(
    database: Database, settings: Settings
) -> None:
    class FlakyAgent(BaseAgent):
        name = "researcher"
        title = "Flaky Researcher"
        description = "Test agent that fails once then succeeds."

        def __init__(self) -> None:
            self.calls = 0

        async def execute(self, task: AgentTask) -> AgentResult:
            self.calls += 1
            if self.calls == 1:
                raise AgentError("temporary upstream error", retryable=True)
            return AgentResult(output={"ok": True, "attempt": task.attempt})

    orchestrator = Orchestrator(database, settings)
    agent = FlakyAgent()
    orchestrator.register(agent)
    task, _ = orchestrator.submit_task(
        TaskSpec(agent_name="researcher", idempotency_key="test:flaky", payload={})
    )
    scheduler = AutomationScheduler(orchestrator, settings)
    ticked = scheduler.tick_now(research_enabled=False, drain=True, max_iterations=5)
    assert agent.calls == 2
    executed = [item for item in ticked["executed_tasks"] if item["id"] == task.id]
    assert [item["status"] for item in executed] == ["retrying", "succeeded"]
    assert executed[0]["attempt"] == 1
    assert executed[1]["attempt"] == 2
    stored = orchestrator.get_task(task.id)
    assert stored is not None
    assert stored.status == "succeeded"
    assert stored.attempt == 2
    assert stored.error_type is None


def test_scheduler_analytics_sync_reports_no_data_and_blocked_honestly(
    database: Database, settings: Settings, tmp_path: Path
) -> None:
    scheduler = AutomationScheduler(Orchestrator(database, settings), settings)
    fixed_now = parse_iso("2026-12-21T12:00:00.000Z")
    empty = scheduler.analytics_sync_tick(now=fixed_now)
    assert empty["status"] == "no_published_videos"
    assert "without inventing metrics" in empty["message"]
    assert empty["enqueued"] == []

    _seed_published_pair(database, tmp_path)
    blocked = scheduler.analytics_sync_tick(now=fixed_now)
    assert blocked["status"] == "blocked"
    assert blocked["published_video_count"] == 2
    assert blocked["enqueued"] == []
    assert any("client secrets file is missing" in b for b in blocked["blockers"])
