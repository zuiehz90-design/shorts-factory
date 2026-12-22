from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from shorts_factory.api.app import create_app
from shorts_factory.config import Settings
from shorts_factory.database import Database

CLIP_TEXT = (
    "Wildfires destroyed sixty percent of the forest canopy. "
    "Volunteers rebuilt the trails and raised millions of dollars for the repairs."
)


def _seed_clip(
    database: Database,
    tmp_path: Path,
    *,
    suffix: str = "api",
    video_id: str | None = None,
) -> dict[str, int]:
    with database.connection() as conn:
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
                    'Harbor Radio', 'rss', 'https://example.com/feed.xml', 'en', ?,
                    'verified', 'https://example.com/license', 1
                )
                """,
                (license_id,),
            ).lastrowid
        )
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
                VALUES (?, 0, 0, 28000, ?)
                """,
                (transcript_id, CLIP_TEXT),
            ).lastrowid
        )
        for index, word in enumerate(words):
            word_start = index * step_ms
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
                VALUES (?, ?, 0, 28000, 28000, ?, ?, ?, 'qc_passed', ?)
                """,
                (
                    podcast_id,
                    transcript_id,
                    CLIP_TEXT,
                    "Wildfires destroyed sixty percent of the forest canopy.",
                    "Wildfires destroyed sixty percent of the forest canopy.",
                    f"digest-{suffix}",
                ),
            ).lastrowid
        )
        conn.execute(
            """
            INSERT INTO clip_scores (
                clip_id, total_score, hook_score, emotion_score, clarity_score,
                novelty_score, retention_score, rationale, model, prompt_version
            )
            VALUES (?, 78.5, 82, 75, 80, 77, 76, 'test', 'test', 'v1')
            """,
            (clip_id,),
        )
        video_path = tmp_path / f"clip-{suffix}.mp4"
        video_path.write_bytes(b"\x01" * 1024)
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
                        ?, ?, 'youtube', 'published', 'Published clip',
                        'real fixture', '[]', '[]', '22', 'private', ?, ?,
                        '2026-12-01T00:00:00.000Z'
                    )
                    """,
                    (
                        clip_id,
                        render_id,
                        video_id,
                        f"https://www.youtube.com/shorts/{video_id}",
                    ),
                ).lastrowid
            )
            result["publication_id"] = publication_id
    return result


def _oauth_settings(settings: Settings, tmp_path: Path) -> Settings:
    secrets_path = tmp_path / "client_secret.json"
    token_path = tmp_path / "token.json"
    secrets_path.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "test-client.apps.googleusercontent.com",
                    "client_secret": "test-client-secret",
                    "auth_uri": "https://accounts.google.com/o/oauth2/v2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "redirect_uris": [
                        "http://127.0.0.1:8000/api/youtube/oauth/callback"
                    ],
                }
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


def test_api_youtube_status_and_oauth_start_surface_exact_blockers(
    settings: Settings, tmp_path: Path
) -> None:
    with TestClient(create_app(settings)) as client:
        status_response = client.get("/api/youtube/status")
        assert status_response.status_code == 200
        status_payload = status_response.json()
        preflight = status_payload["preflight"]
        assert preflight["ready"] is False
        assert preflight["client_secrets_present"] is False
        assert preflight["token_present"] is False
        assert any(
            "client secrets file is missing" in blocker for blocker in preflight["blockers"]
        )
        assert any("token is missing" in blocker for blocker in preflight["blockers"])
        assert status_payload["token"]["token_present"] is False

        start_response = client.post("/api/youtube/oauth/start")
        assert start_response.status_code == 409
        detail = start_response.json()["detail"]
        assert detail["error"] == "youtube_oauth_blocked"
        assert any("client secrets file is missing" in b for b in detail["blockers"])
        assert detail["preflight"]["ready"] is False

        callback_response = client.get("/api/youtube/oauth/callback")
        assert callback_response.status_code == 400
        callback_detail = callback_response.json()["detail"]
        assert callback_detail["error"] == "youtube_oauth_missing_parameters"
        assert callback_detail["blockers"]

        denied = client.get(
            "/api/youtube/oauth/callback",
            params={"error": "access_denied", "state": "x", "code": "y"},
        )
        assert denied.status_code == 400
        assert denied.json()["detail"]["error"] == "youtube_oauth_denied"

    oauth_settings = _oauth_settings(settings, tmp_path)
    with TestClient(create_app(oauth_settings)) as client:
        response = client.post("/api/youtube/oauth/start")
        assert response.status_code == 200
        payload = response.json()
        assert payload["state"]
        assert payload["redirect_uri"] == oauth_settings.youtube_oauth_redirect_uri
        assert payload["code_challenge_method"] == "S256"
        parsed = urlparse(payload["authorization_url"])
        query = parse_qs(parsed.query)
        assert query["state"] == [payload["state"]]
        assert query["access_type"] == ["offline"]
        assert query["prompt"] == ["consent"]
        assert query["code_challenge_method"] == ["S256"]
        status_after = client.get("/api/youtube/status").json()
        assert status_after["preflight"]["client_secrets_present"] is True
        assert status_after["preflight"]["token_present"] is False
        assert status_after["preflight"]["ready"] is False
        assert any("token is missing" in b for b in status_after["preflight"]["blockers"])

        bad_callback = client.get(
            "/api/youtube/oauth/callback",
            params={"code": "fake-code", "state": "unknown-state"},
        )
        assert bad_callback.status_code == 400
        assert bad_callback.json()["detail"]["error"] == "invalid_state"


def test_api_seo_publish_blocker_and_scheduler_start_stop_tick(
    settings: Settings, tmp_path: Path
) -> None:
    with TestClient(create_app(settings)) as client:
        database: Database = client.app.state.database
        fixture = _seed_clip(database, tmp_path)
        clip_id = fixture["clip_id"]
        assert client.get(f"/api/clips/{clip_id}/seo").status_code == 404
        missing_pub = client.get(f"/api/clips/{clip_id}/publication")
        assert missing_pub.status_code == 404
        assert missing_pub.json()["detail"]["error"] == "publication_missing"
        assert any(
            "client secrets file is missing" in b
            for b in missing_pub.json()["detail"]["blockers"]
        )

        create_seo = client.post(f"/api/clips/{clip_id}/seo")
        assert create_seo.status_code == 200
        seo_task_payload = create_seo.json()
        assert seo_task_payload["task"]["agent_name"] == "seo"
        assert seo_task_payload["task"]["status"] == "queued"
        assert seo_task_payload["metadata"] is None

        status_response = client.get("/api/scheduler/status")
        assert status_response.status_code == 200
        status_payload = status_response.json()
        assert status_payload["running"] is False
        assert len(status_payload["jobs"]) == 3
        assert all(job["next_run_at"] is None for job in status_payload["jobs"])

        tick = client.post(
            "/api/scheduler/tick",
            params={"include_research": "false", "drain": "true"},
        )
        assert tick.status_code == 200
        tick_payload = tick.json()
        assert tick_payload["ok"] is False
        assert tick_payload["analytics"]["status"] == "no_published_videos"
        assert [item["agent_name"] for item in tick_payload["executed_tasks"]] == [
            "seo",
            "publisher",
        ]
        assert tick_payload["executed_tasks"][0]["status"] == "succeeded"
        publisher_run = tick_payload["executed_tasks"][1]
        assert publisher_run["status"] == "failed"
        assert "client secrets file is missing" in publisher_run["error_message"]
        assert len(tick_payload["failed_tasks"]) == 1

        seo = client.get(f"/api/clips/{clip_id}/seo")
        assert seo.status_code == 200
        seo_payload = seo.json()
        assert seo_payload["title"].startswith("Wildfires destroyed")
        assert '"Harbor Stories" by Harbor Radio' in seo_payload["description"]
        assert "Creative Commons Attribution 4.0" in seo_payload["description"]
        assert seo_payload["hashtags"]

        publication_response = client.get(f"/api/clips/{clip_id}/publication")
        assert publication_response.status_code == 200
        publication = publication_response.json()
        assert publication["status"] == "failed"
        assert publication["youtube_video_id"] is None
        assert publication["upload_bytes_sent"] == 0
        assert "client secrets file is missing" in publication["error"]

        publications = client.get("/api/publications")
        assert publications.status_code == 200
        publications_payload = publications.json()
        assert publications_payload["count"] == 1
        assert publications_payload["oauth_ready"] is False
        assert any(
            "client secrets file is missing" in b
            for b in publications_payload["blockers"]
        )

        publish_response = client.post(f"/api/clips/{clip_id}/publish")
        assert publish_response.status_code == 409
        publish_detail = publish_response.json()["detail"]
        assert publish_detail["error"] == "youtube_publish_blocked"
        assert any(
            "client secrets file is missing" in b for b in publish_detail["blockers"]
        )
        assert publish_detail["publication"]["status"] == "failed"

        started = client.post("/api/scheduler/start")
        assert started.status_code == 200
        assert started.json()["running"] is True
        assert started.json()["scheduler_enabled"] is True
        assert all(job["next_run_at"] is not None for job in started.json()["jobs"])
        assert client.post("/api/scheduler/start").status_code == 200
        stopped = client.post("/api/scheduler/stop")
        assert stopped.status_code == 200
        assert stopped.json()["running"] is False
        assert stopped.json()["scheduler_enabled"] is False


def test_api_analytics_reports_no_data_honestly_and_surfaces_blockers(
    settings: Settings, tmp_path: Path
) -> None:
    with TestClient(create_app(settings)) as client:
        summary = client.get("/api/analytics/summary")
        assert summary.status_code == 200
        summary_payload = summary.json()
        assert summary_payload["published_video_count"] == 0
        assert summary_payload["snapshot_count"] == 0
        assert summary_payload["insight_count"] == 0
        assert summary_payload["active_weight_adjustment"] is None
        assert summary_payload["real_data_available"] is False
        assert "Nothing was invented" in summary_payload["message"]

        sync = client.post("/api/analytics/sync")
        assert sync.status_code == 200
        sync_payload = sync.json()
        assert sync_payload["status"] == "no_published_videos"
        assert sync_payload["published_video_count"] == 0
        assert sync_payload["snapshots_created"] == 0
        assert sync_payload["task"] is None
        assert sync_payload["blockers"] == []
        assert sync_payload["scoring_adjustment"]["created"] is False
        assert sync_payload["scoring_adjustment"]["reason"] == "no_published_videos"
        assert "No metrics were invented" in sync_payload["message"]

        assert client.get("/api/analytics/snapshots").json()["count"] == 0
        assert client.get("/api/analytics/insights").json()["count"] == 0

        database: Database = client.app.state.database
        _seed_clip(database, tmp_path, suffix="pub", video_id="VID_API")
        summary_after = client.get("/api/analytics/summary").json()
        assert summary_after["published_video_count"] == 1
        assert summary_after["snapshot_count"] == 0
        assert summary_after["real_data_available"] is False
        assert "no real YouTube Analytics snapshots" in summary_after["message"]

        blocked = client.post("/api/analytics/sync")
        assert blocked.status_code == 409
        detail = blocked.json()["detail"]
        assert detail["error"] == "youtube_analytics_blocked"
        assert detail["published_video_count"] == 1
        assert any("client secrets file is missing" in b for b in detail["blockers"])
