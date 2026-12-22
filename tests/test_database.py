from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from shorts_factory.database import Database


def _insert(conn: sqlite3.Connection, table: str, values: dict[str, Any]) -> int:
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    cursor = conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(values.values())
    )
    assert cursor.lastrowid is not None
    return int(cursor.lastrowid)


def _seed_rights_chain(conn: sqlite3.Connection) -> dict[str, int]:
    license_id = _insert(
        conn,
        "licenses",
        {
            "name": "Creative Commons Attribution 4.0",
            "spdx_id": "CC-BY-4.0",
            "license_type": "creative_commons",
            "url": "https://creativecommons.org/licenses/by/4.0/",
            "commercial_use_allowed": 1,
            "derivatives_allowed": 1,
            "attribution_required": 1,
            "share_alike_required": 0,
        },
    )
    source_id = _insert(
        conn,
        "sources",
        {
            "name": "Example Podcast Channel",
            "platform": "youtube",
            "url": "https://www.youtube.com/@example-podcast",
            "external_id": "UCexample",
            "license_id": license_id,
            "rights_status": "verified",
            "rights_evidence_url": "https://www.youtube.com/@example-podcast/about",
        },
    )
    podcast_id = _insert(
        conn,
        "podcasts",
        {
            "source_id": source_id,
            "external_id": "video-123",
            "title": "Episode 1: Building things",
            "webpage_url": "https://www.youtube.com/watch?v=video-123",
            "duration_ms": 3_600_000,
            "status": "approved",
            "content_sha256": "a" * 64,
        },
    )
    transcript_id = _insert(
        conn,
        "transcripts",
        {
            "podcast_id": podcast_id,
            "status": "completed",
            "model": "small.en",
            "language": "en",
            "language_probability": 0.99,
            "duration_ms": 3_600_000,
            "segment_count": 1,
            "word_count": 1,
        },
    )
    segment_id = _insert(
        conn,
        "transcript_segments",
        {
            "transcript_id": transcript_id,
            "segment_index": 0,
            "start_ms": 0,
            "end_ms": 30_000,
            "text": "The best time to start was yesterday.",
            "avg_logprob": -0.2,
            "no_speech_prob": 0.01,
        },
    )
    _insert(
        conn,
        "transcript_words",
        {
            "segment_id": segment_id,
            "word_index": 0,
            "start_ms": 0,
            "end_ms": 450,
            "word": "The",
            "probability": 0.99,
        },
    )
    clip_id = _insert(
        conn,
        "clips",
        {
            "podcast_id": podcast_id,
            "transcript_id": transcript_id,
            "start_ms": 0,
            "end_ms": 30_000,
            "duration_ms": 30_000,
            "text": "The best time to start was yesterday.",
            "hook": "The best time to start",
            "title": "Start now",
            "status": "selected",
            "dedupe_hash": "b" * 64,
        },
    )
    _insert(
        conn,
        "clip_scores",
        {
            "clip_id": clip_id,
            "total_score": 82.5,
            "hook_score": 85,
            "emotion_score": 80,
            "clarity_score": 90,
            "novelty_score": 75,
            "retention_score": 82.5,
            "rationale": "Strong opening and a clear payoff.",
            "model": "qwen2.5:7b-instruct",
            "prompt_version": "clip-score-v1",
            "is_current": 1,
        },
    )
    render_id = _insert(
        conn,
        "renders",
        {
            "clip_id": clip_id,
            "version": 1,
            "status": "completed",
            "output_path": "data/renders/clip-1-v1.mp4",
            "width": 1080,
            "height": 1920,
            "fps": 30,
            "duration_ms": 30_000,
            "video_codec": "h264",
            "audio_codec": "aac",
            "file_size_bytes": 2_500_000,
            "subtitle_style": "hormozi",
            "edit_plan_json": '{"zoom": true}',
            "qc_status": "passed",
            "qc_report_json": '{"checks": []}',
        },
    )
    publication_id = _insert(
        conn,
        "publications",
        {
            "clip_id": clip_id,
            "render_id": render_id,
            "title": "The best time to start was yesterday",
            "description": "A licensed podcast clip.",
            "tags_json": '["podcast", "motivation"]',
            "hashtags_json": '["#shorts", "#podcast"]',
            "category_id": "24",
            "status": "published",
            "privacy_status": "public",
            "youtube_video_id": "yt-abc123",
            "youtube_url": "https://www.youtube.com/shorts/yt-abc123",
            "seo_model": "qwen2.5:7b-instruct",
            "seo_prompt_version": "seo-v1",
        },
    )
    return {
        "license_id": license_id,
        "source_id": source_id,
        "podcast_id": podcast_id,
        "transcript_id": transcript_id,
        "segment_id": segment_id,
        "clip_id": clip_id,
        "render_id": render_id,
        "publication_id": publication_id,
    }


def test_migrate_is_idempotent_and_creates_expected_tables(database: Database) -> None:
    expected = {
        "licenses",
        "sources",
        "podcasts",
        "transcripts",
        "transcript_segments",
        "transcript_words",
        "clips",
        "clip_scores",
        "renders",
        "publications",
        "analytics_snapshots",
        "analytics_insights",
        "pipeline_runs",
        "tasks",
        "rights_checks",
        "seo_metadata",
        "oauth_states",
        "scheduler_jobs",
        "scheduler_state",
        "scoring_weight_adjustments",
    }
    with database.connection() as conn:
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    assert expected <= tables

    status = database.health()
    assert status.ok
    assert status.connected is True
    assert status.schema_version == 4
    assert status.expected_schema_version == 4
    assert database.migrate() == 4


def test_full_domain_round_trip(database: Database) -> None:
    with database.connection() as conn:
        ids = _seed_rights_chain(conn)
        _insert(
            conn,
            "analytics_snapshots",
            {
                "publication_id": ids["publication_id"],
                "captured_at": "2026-12-20T12:00:00.000Z",
                "source": "youtube_data_api",
                "views": 1000,
                "likes": 80,
                "comments": 12,
                "shares": 4,
                "subscribers_gained": 9,
                "watch_time_minutes": 420.5,
                "average_view_duration_seconds": 27.5,
                "average_view_percentage": 91.7,
                "impressions": 10_000,
                "click_through_rate": 0.1,
            },
        )
        _insert(
            conn,
            "analytics_insights",
            {
                "period_start": "2026-12-01",
                "period_end": "2026-12-20",
                "insight_type": "hook_style",
                "summary": "Question hooks retained slightly better.",
                "recommendations_json": '["prefer question hooks"]',
                "metrics_json": '{"sample_size": 1}',
                "model": "qwen2.5:7b-instruct",
                "prompt_version": "analytics-v1",
            },
        )
        pipeline_run_id = _insert(
            conn,
            "pipeline_runs",
            {
                "pipeline_key": "daily_discovery",
                "status": "running",
                "target_type": "source",
                "target_id": ids["source_id"],
                "current_stage": "research",
                "context_json": '{"test": true}',
            },
        )
        task_id = _insert(
            conn,
            "tasks",
            {
                "pipeline_run_id": pipeline_run_id,
                "stage": "research",
                "agent_name": "researcher",
                "idempotency_key": "research:test:1",
                "payload_json": '{"query": "podcast"}',
            },
        )

        row = conn.execute(
            """
            SELECT s.name AS source, p.title, c.duration_ms, cs.total_score,
                   r.output_path, pub.youtube_video_id, COUNT(a.id) AS snapshots
            FROM sources s
            JOIN podcasts p ON p.source_id = s.id
            JOIN clips c ON c.podcast_id = p.id
            JOIN clip_scores cs ON cs.clip_id = c.id AND cs.is_current = 1
            JOIN renders r ON r.clip_id = c.id
            JOIN publications pub ON pub.render_id = r.id
            JOIN analytics_snapshots a ON a.publication_id = pub.id
            WHERE s.license_id = ?
            GROUP BY s.id, p.id, c.id, cs.id, r.id, pub.id
            """,
            (ids["license_id"],),
        ).fetchone()

    assert row is not None
    assert row["source"] == "Example Podcast Channel"
    assert row["duration_ms"] == 30_000
    assert row["total_score"] == 82.5
    assert row["youtube_video_id"] == "yt-abc123"
    assert row["snapshots"] == 1
    assert task_id > 0


def test_constraints_reject_invalid_rights_and_duplicates(database: Database) -> None:
    with database.connection() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                "licenses",
                {
                    "name": "Bad license",
                    "license_type": "other",
                    "commercial_use_allowed": 2,
                    "derivatives_allowed": 1,
                    "attribution_required": 0,
                },
            )

        ids = _seed_rights_chain(conn)

        # A source's rights state must be a known value.
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                "sources",
                {
                    "name": "Bad rights",
                    "platform": "rss",
                    "url": "https://example.com/feed",
                    "rights_status": "probably_fine",
                },
            )

        # Duplicate episode external id for the same source is rejected.
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                "podcasts",
                {
                    "source_id": ids["source_id"],
                    "external_id": "video-123",
                    "title": "Duplicate",
                    "webpage_url": "https://example.com/duplicate",
                },
            )

        # Duplicate audio content is rejected via content_sha256.
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                "podcasts",
                {
                    "source_id": ids["source_id"],
                    "external_id": "video-456",
                    "title": "Same bytes, different id",
                    "webpage_url": "https://example.com/same",
                    "content_sha256": "a" * 64,
                },
            )

        # A referenced license cannot be deleted (ON DELETE RESTRICT).
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM licenses WHERE id = ?", (ids["license_id"],))


def test_constraints_reject_invalid_clips_scores_renders_and_tasks(database: Database) -> None:
    with database.connection() as conn:
        ids = _seed_rights_chain(conn)

        # Outside the 20-60 second Shorts window.
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                "clips",
                {
                    "podcast_id": ids["podcast_id"],
                    "transcript_id": ids["transcript_id"],
                    "start_ms": 1_000,
                    "end_ms": 11_000,
                    "duration_ms": 10_000,
                    "text": "Too short",
                    "dedupe_hash": "short",
                },
            )

        # duration_ms must match end_ms - start_ms.
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                "clips",
                {
                    "podcast_id": ids["podcast_id"],
                    "transcript_id": ids["transcript_id"],
                    "start_ms": 0,
                    "end_ms": 40_000,
                    "duration_ms": 30_000,
                    "text": "Mismatched duration",
                    "dedupe_hash": "mismatch",
                },
            )

        # Duplicate dedupe hash (same content already clipped).
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                "clips",
                {
                    "podcast_id": ids["podcast_id"],
                    "transcript_id": ids["transcript_id"],
                    "start_ms": 60_000,
                    "end_ms": 90_000,
                    "duration_ms": 30_000,
                    "text": "Duplicate window",
                    "dedupe_hash": "b" * 64,
                },
            )

        # Score range is enforced.
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                "clip_scores",
                {
                    "clip_id": ids["clip_id"],
                    "total_score": 101,
                    "hook_score": 50,
                    "emotion_score": 50,
                    "clarity_score": 50,
                    "novelty_score": 50,
                    "retention_score": 50,
                    "rationale": "out of range",
                    "model": "model",
                    "prompt_version": "v1",
                },
            )

        # Exactly one current score per clip; historical scores remain allowed.
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                "clip_scores",
                {
                    "clip_id": ids["clip_id"],
                    "total_score": 70,
                    "hook_score": 50,
                    "emotion_score": 50,
                    "clarity_score": 50,
                    "novelty_score": 50,
                    "retention_score": 50,
                    "rationale": "second current",
                    "model": "model",
                    "prompt_version": "v1",
                    "is_current": 1,
                },
            )
        _insert(
            conn,
            "clip_scores",
            {
                "clip_id": ids["clip_id"],
                "total_score": 70,
                "hook_score": 50,
                "emotion_score": 50,
                "clarity_score": 50,
                "novelty_score": 50,
                "retention_score": 50,
                "rationale": "historical",
                "model": "model",
                "prompt_version": "v1",
                "is_current": 0,
            },
        )

        # Only one publication per render and platform.
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                "publications",
                {
                    "clip_id": ids["clip_id"],
                    "render_id": ids["render_id"],
                    "title": "Duplicate publication",
                },
            )

        # Task idempotency keys and JSON payloads are validated by SQLite.
        _insert(
            conn,
            "tasks",
            {
                "stage": "research",
                "agent_name": "researcher",
                "idempotency_key": "dup-key",
                "payload_json": "{}",
            },
        )
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                "tasks",
                {
                    "stage": "research",
                    "agent_name": "researcher",
                    "idempotency_key": "dup-key",
                    "payload_json": "{}",
                },
            )
        with pytest.raises(sqlite3.IntegrityError):
            _insert(
                conn,
                "tasks",
                {
                    "stage": "research",
                    "agent_name": "researcher",
                    "idempotency_key": "bad-json",
                    "payload_json": "{not json",
                },
            )


def test_deleting_podcast_cascades_to_transcripts_clips_renders(database: Database) -> None:
    with database.connection() as conn:
        ids = _seed_rights_chain(conn)
        conn.execute("DELETE FROM podcasts WHERE id = ?", (ids["podcast_id"],))
        for table in ("transcripts", "transcript_segments", "transcript_words", "clips", "renders"):
            count = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
            assert count == 0, f"{table} should cascade"
