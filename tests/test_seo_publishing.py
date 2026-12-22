from __future__ import annotations

import base64
import hashlib
import json
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from shorts_factory.agents.base import PermanentAgentError, TaskSpec
from shorts_factory.agents.seo import SeoAgent
from shorts_factory.clock import to_iso, utc_now
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.orchestrator import Orchestrator
from shorts_factory.publishing import (
    PublishBlockedError,
    PublishError,
    PublishingService,
    VideoMetadata,
    build_video_resource,
    youtube_tags_total_chars,
)
from shorts_factory.seo import SEO_MODEL, SeoService
from shorts_factory.youtube_auth import (
    OAuthStateStore,
    OAuthTokenError,
    YouTubePreflight,
    build_preflight,
    exchange_code,
    get_valid_token,
    token_summary,
)

CLIP_TEXT = (
    "Wildfires destroyed sixty percent of the forest canopy. "
    "Volunteers rebuilt the trails and raised millions of dollars for the repairs."
)
CLIP_WORDS = CLIP_TEXT.split()


def _insert_clip_fixture(
    database: Database,
    tmp_path: Path,
    *,
    with_license: bool = True,
    with_render: bool = True,
) -> dict[str, int]:
    """Insert a licensed podcast, transcript words, clip, score and QC-passed render."""
    with database.connection() as conn:
        license_id: int | None = None
        if with_license:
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
        source_id = conn.execute(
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
        podcast_id = conn.execute(
            """
            INSERT INTO podcasts (
                source_id, external_id, title, webpage_url, media_url, language, status
            )
            VALUES (
                ?, 'ep-1', 'Harbor Stories', 'https://example.com/episode',
                'https://example.com/audio.mp3', 'en', 'transcribed'
            )
            """,
            (source_id,),
        ).lastrowid
        transcript_id = conn.execute(
            """
            INSERT INTO transcripts (
                podcast_id, status, model, language, duration_ms, segment_count, word_count
            )
            VALUES (?, 'completed', 'test-model', 'en', 30000, 1, ?)
            """,
            (podcast_id, len(CLIP_WORDS)),
        ).lastrowid
        assert source_id and podcast_id and transcript_id
        step_ms = 28_000 // len(CLIP_WORDS)
        times: list[tuple[int, int]] = []
        for index in range(len(CLIP_WORDS)):
            start_ms = index * step_ms
            end_ms = start_ms + max(100, step_ms - 40)
            times.append((start_ms, end_ms))
        clip_end_ms = times[-1][1]
        segment_id = conn.execute(
            """
            INSERT INTO transcript_segments (
                transcript_id, segment_index, start_ms, end_ms, text
            )
            VALUES (?, 0, 0, ?, ?)
            """,
            (transcript_id, clip_end_ms, CLIP_TEXT),
        ).lastrowid
        assert segment_id is not None
        for index, word in enumerate(CLIP_WORDS):
            conn.execute(
                """
                INSERT INTO transcript_words (
                    segment_id, word_index, start_ms, end_ms, word, probability
                )
                VALUES (?, ?, ?, ?, ?, 0.95)
                """,
                (segment_id, index, times[index][0], times[index][1], word),
            )
        clip_id = conn.execute(
            """
            INSERT INTO clips (
                podcast_id, transcript_id, start_ms, end_ms, duration_ms, text,
                hook, title, status, dedupe_hash
            )
            VALUES (?, ?, 0, ?, ?, ?, ?, ?, 'qc_passed', ?)
            """,
            (
                podcast_id,
                transcript_id,
                clip_end_ms,
                clip_end_ms,
                CLIP_TEXT,
                "Wildfires destroyed sixty percent of the forest canopy.",
                "Wildfires destroyed sixty percent of the forest canopy.",
                "digest-" + str(podcast_id),
            ),
        ).lastrowid
        assert clip_id is not None
        conn.execute(
            """
            INSERT INTO clip_scores (
                clip_id, total_score, hook_score, emotion_score, clarity_score,
                novelty_score, retention_score, rationale, model, prompt_version
            )
            VALUES (?, 78.5, 82, 75, 80, 77, 76, 'test rationale', 'test', 'v1')
            """,
            (clip_id,),
        )
        render_id: int | None = None
        if with_render:
            video_path = tmp_path / f"clip-{clip_id}.mp4"
            video_path.write_bytes(b"\x00" * 1024)
            render_id = conn.execute(
                """
                INSERT INTO renders (
                    clip_id, version, status, output_path, width, height, fps,
                    duration_ms, subtitle_style, edit_plan_json, qc_status,
                    file_size_bytes
                )
                VALUES (
                    ?, 1, 'completed', ?, 1080, 1920, 30, ?, 'hormozi-word-sync-v1',
                    '{}', 'passed', 1024
                )
                """,
                (clip_id, str(video_path), clip_end_ms),
            ).lastrowid
            assert render_id is not None
    result = {
        "source_id": int(source_id),
        "podcast_id": int(podcast_id),
        "transcript_id": int(transcript_id),
        "clip_id": int(clip_id),
    }
    if render_id is not None:
        result["render_id"] = int(render_id)
    return result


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
    return settings.model_copy(
        update={
            "youtube_client_secrets_file": secrets_path,
            "youtube_token_file": token_path,
        }
    )


def _write_token(settings: Settings, *, access_token: str = "access-1") -> Path:
    token_path = settings.resolved_youtube_token_file
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(
        json.dumps(
            {
                "access_token": access_token,
                "refresh_token": "refresh-1",
                "token_type": "Bearer",
                "scopes": list(settings.youtube_oauth_scopes),
                "scope": " ".join(settings.youtube_oauth_scopes),
                "expires_in": 3600,
                "expires_at": to_iso(utc_now() + timedelta(hours=1)),
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        ),
        encoding="utf-8",
    )
    return token_path


# ---------------------------------------------------------------------------
# SEO
# ---------------------------------------------------------------------------


def test_seo_metadata_is_real_transcript_derived_bounded_and_idempotent(
    database: Database, settings: Settings, tmp_path: Path
) -> None:
    fixture = _insert_clip_fixture(database, tmp_path)
    service = SeoService(database, settings)

    metadata, outcome = service.generate(fixture["clip_id"])
    assert outcome.created is True and outcome.updated is False
    assert metadata["seo_model"] == SEO_MODEL
    assert metadata["render_id"] == fixture["render_id"]
    assert metadata["title"].startswith("Wildfires destroyed sixty percent of the forest canopy")
    assert 1 <= len(metadata["title"]) <= 100
    assert "Wildfires destroyed sixty percent of the forest canopy." in metadata["description"]
    assert '"Harbor Stories" by Harbor Radio' in metadata["description"]
    assert "https://example.com/episode" in metadata["description"]
    assert "Creative Commons Attribution 4.0" in metadata["description"]
    assert "https://creativecommons.org/licenses/by/4.0/" in metadata["description"]
    assert "https://example.com/license" in metadata["description"]
    assert "#Shorts" in metadata["hashtags"]
    assert "#Wildfires" in metadata["hashtags"]
    assert "wildfires" in metadata["tags"]
    assert len(metadata["tags"]) <= settings.seo_max_tags
    assert len(metadata["hashtags"]) <= settings.seo_max_hashtags
    assert youtube_tags_total_chars(metadata["tags"]) <= settings.seo_tags_max_chars
    assert "<" not in metadata["title"] and ">" not in metadata["title"]
    assert "<" not in metadata["description"] and ">" not in metadata["description"]
    assert 1 <= len(metadata["description"]) <= settings.seo_description_max_length
    assert "No LLM qualitative pass used" in metadata["rationale"]

    before = metadata["updated_at"]
    metadata_again, outcome_again = service.generate(fixture["clip_id"])
    assert outcome_again.created is False
    assert outcome_again.updated is False
    assert metadata_again["title"] == metadata["title"]
    assert metadata_again["description"] == metadata["description"]
    assert metadata_again["tags"] == metadata["tags"]
    assert metadata_again["updated_at"] == before
    with database.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM seo_metadata").fetchone()[0] == 1


def test_seo_refuses_clip_without_recorded_license(
    database: Database, settings: Settings, tmp_path: Path
) -> None:
    fixture = _insert_clip_fixture(database, tmp_path, with_license=False)
    with pytest.raises(PermanentAgentError, match="no recorded licence"):
        SeoService(database, settings).generate(fixture["clip_id"])


async def test_seo_agent_runs_as_idempotent_durable_task_and_enqueues_publisher(
    database: Database, settings: Settings, tmp_path: Path
) -> None:
    fixture = _insert_clip_fixture(database, tmp_path)
    orchestrator: Orchestrator = Orchestrator(database, settings)
    orchestrator.register(SeoAgent(database, settings))
    key = f"seo:clip:{fixture['clip_id']}"
    submitted, created = orchestrator.submit_task(
        TaskSpec(agent_name="seo", idempotency_key=key, payload={"clip_id": fixture["clip_id"]})
    )
    assert created is True
    executed = await orchestrator.run_task(submitted.id)
    assert executed.status == "succeeded"
    assert executed.result is not None
    assert executed.result["status"] == "metadata_ready"
    assert executed.result["metadata"]["title"].startswith("Wildfires")
    assert executed.result["next_task_keys"] == [f"publish:clip:{fixture['clip_id']}"]

    duplicate, created_again = orchestrator.submit_task(
        TaskSpec(agent_name="seo", idempotency_key=key, payload={"clip_id": fixture["clip_id"]})
    )
    assert created_again is False
    assert duplicate.id == submitted.id
    assert duplicate.result == executed.result

    tasks = orchestrator.store.list_tasks(limit=20)
    publisher_tasks = [task for task in tasks if task.agent_name == "publisher"]
    assert len(publisher_tasks) == 1
    assert publisher_tasks[0].idempotency_key == f"publish:clip:{fixture['clip_id']}"
    assert publisher_tasks[0].payload == {"clip_id": fixture["clip_id"]}
    assert publisher_tasks[0].status == "queued"


# ---------------------------------------------------------------------------
# OAuth preflight, PKCE state, token exchange and refresh
# ---------------------------------------------------------------------------


def test_oauth_preflight_reports_exact_missing_files(settings: Settings) -> None:
    preflight = build_preflight(settings)
    assert isinstance(preflight, YouTubePreflight)
    assert preflight.ready is False
    assert preflight.client_secrets_present is False
    assert preflight.token_present is False
    assert any("client secrets file is missing" in blocker for blocker in preflight.blockers)
    assert any("token is missing" in blocker for blocker in preflight.blockers)
    assert preflight.next_step == preflight.blockers[0]


def test_oauth_authorization_url_state_store_and_token_refresh_round_trip(
    database: Database, settings: Settings, tmp_path: Path
) -> None:
    oauth_settings = _oauth_settings(settings, tmp_path)
    store = OAuthStateStore(database)
    redirect_uri = "http://127.0.0.1:8000/api/youtube/oauth/callback"
    start, state_data = store.create(oauth_settings, redirect_uri=redirect_uri)

    parsed = urlparse(start.authorization_url)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == (
        "https://accounts.google.com/o/oauth2/v2/auth"
    )
    query = parse_qs(parsed.query)
    assert query["client_id"] == ["test-client.apps.googleusercontent.com"]
    assert query["redirect_uri"] == [redirect_uri]
    assert query["response_type"] == ["code"]
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    assert query["include_granted_scopes"] == ["true"]
    assert query["state"] == [start.state]
    assert query["code_challenge_method"] == ["S256"]
    assert " ".join(oauth_settings.youtube_oauth_scopes) == query["scope"][0]
    expected_challenge = (
        base64.urlsafe_b64encode(
            hashlib.sha256(state_data.code_verifier.encode("ascii")).digest()
        )
        .rstrip(b"=")
        .decode("ascii")
    )
    assert query["code_challenge"] == [expected_challenge]
    assert start.state != state_data.code_verifier
    assert len(state_data.code_verifier) >= 43

    # A second consume of the same state is refused (single-use).
    consumed = store.consume(start.state)
    assert consumed.code_verifier == state_data.code_verifier
    with pytest.raises(OAuthTokenError) as used_exc:
        store.consume(start.state)
    assert used_exc.value.code == "state_already_used"

    # Start a fresh state and complete the real token exchange against a mock
    # HTTP transport; every required OAuth field is asserted.
    start2, state2 = store.create(oauth_settings, redirect_uri=redirect_uri)
    captured: dict[str, str] = {}

    def exchange_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == "https://oauth2.googleapis.com/token"
        form = parse_qs(request.content.decode("utf-8"))
        captured.update({key: values[0] for key, values in form.items()})
        return httpx.Response(
            200,
            json={
                "access_token": "access-1",
                "refresh_token": "refresh-1",
                "expires_in": 3600,
                "token_type": "Bearer",
                "scope": " ".join(oauth_settings.youtube_oauth_scopes),
            },
        )

    with httpx.Client(transport=httpx.MockTransport(exchange_handler)) as client:
        token = exchange_code(
            oauth_settings,
            database,
            code="auth-code-123",
            state=start2.state,
            http_client=client,
        )
    assert captured["grant_type"] == "authorization_code"
    assert captured["code"] == "auth-code-123"
    assert captured["client_id"] == "test-client.apps.googleusercontent.com"
    assert captured["client_secret"] == "test-client-secret"
    assert captured["redirect_uri"] == redirect_uri
    assert captured["code_verifier"] == state2.code_verifier
    assert token["refresh_token"] == "refresh-1"
    assert token["scopes"] == oauth_settings.youtube_oauth_scopes

    token_path = oauth_settings.resolved_youtube_token_file
    assert token_path.is_file()
    stored = json.loads(token_path.read_text(encoding="utf-8"))
    assert stored["access_token"] == "access-1"
    assert stored["refresh_token"] == "refresh-1"
    assert stored["scopes"] == oauth_settings.youtube_oauth_scopes

    preflight = build_preflight(oauth_settings)
    assert preflight.ready is True
    assert preflight.blockers == []
    summary = token_summary(oauth_settings)
    assert summary.token_present is True
    assert summary.has_refresh_token is True
    assert summary.token_scopes == oauth_settings.youtube_oauth_scopes

    # Force an expired token, verify refresh posts the real refresh-token
    # request, rotates the token file and returns the new access token.
    stored["expires_at"] = to_iso(utc_now() - timedelta(minutes=5))
    token_path.write_text(json.dumps(stored), encoding="utf-8")
    assert build_preflight(oauth_settings).token_expired is True
    refresh_form: dict[str, str] = {}

    def refresh_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://oauth2.googleapis.com/token"
        form = parse_qs(request.content.decode("utf-8"))
        refresh_form.update({key: values[0] for key, values in form.items()})
        return httpx.Response(
            200,
            json={
                "access_token": "access-2",
                "expires_in": 3600,
                "token_type": "Bearer",
                "scope": " ".join(oauth_settings.youtube_oauth_scopes),
            },
        )

    with httpx.Client(transport=httpx.MockTransport(refresh_handler)) as client:
        lease = get_valid_token(oauth_settings, http_client=client)
    assert refresh_form["grant_type"] == "refresh_token"
    assert refresh_form["refresh_token"] == "refresh-1"
    assert refresh_form["client_id"] == "test-client.apps.googleusercontent.com"
    assert refresh_form["client_secret"] == "test-client-secret"
    assert lease.refreshed is True
    assert lease.access_token == "access-2"
    refreshed = json.loads(token_path.read_text(encoding="utf-8"))
    assert refreshed["access_token"] == "access-2"
    assert refreshed["refresh_token"] == "refresh-1"
    assert refreshed["scopes"] == oauth_settings.youtube_oauth_scopes
    assert token_summary(oauth_settings, refreshed=True).refreshed is True


# ---------------------------------------------------------------------------
# Publisher: API schema, preflight blocker, resumable upload, quota handling
# ---------------------------------------------------------------------------


def test_video_resource_matches_youtube_data_api_schema_and_limits() -> None:
    metadata = VideoMetadata(
        title="Wildfires destroyed sixty percent of the forest canopy",
        description="Credit: Harbor Stories by Harbor Radio.",
        tags=("wildfires", "harbor stories", "shorts"),
        category_id="22",
        privacy_status="private",
        made_for_kids=False,
    )
    resource = build_video_resource(metadata)
    assert resource == {
        "snippet": {
            "title": metadata.title,
            "description": metadata.description,
            "tags": ["wildfires", "harbor stories", "shorts"],
            "categoryId": "22",
        },
        "status": {
            "privacyStatus": "private",
            "selfDeclaredMadeForKids": False,
        },
    }
    assert youtube_tags_total_chars(["harbor stories", "wildfires"]) == (
        len("harbor stories") + 2 + 1 + len("wildfires")
    )
    with pytest.raises(PublishError, match="title"):
        build_video_resource(
            VideoMetadata(
                title="x" * 101,
                description="ok",
                tags=(),
                category_id="22",
                privacy_status="private",
                made_for_kids=False,
            )
        )
    with pytest.raises(PublishError, match="500"):
        build_video_resource(
            VideoMetadata(
                title="ok",
                description="ok",
                tags=tuple(f"tag-{index}-" + "x" * 45 for index in range(10)),
                category_id="22",
                privacy_status="private",
                made_for_kids=False,
            )
        )


def test_publisher_preflight_refusal_persists_blocked_publication_without_network(
    database: Database, settings: Settings, tmp_path: Path
) -> None:
    fixture = _insert_clip_fixture(database, tmp_path)
    SeoService(database, settings).generate(fixture["clip_id"])
    network_calls: list[str] = []

    def forbidden_handler(request: httpx.Request) -> httpx.Response:
        network_calls.append(f"{request.method} {request.url}")
        raise AssertionError("network must not be called when OAuth preflight is blocked")

    client = httpx.Client(transport=httpx.MockTransport(forbidden_handler))
    service = PublishingService(database, settings, http_client=client)
    try:
        with pytest.raises(PublishBlockedError) as exc_info:
            service.publish_clip(fixture["clip_id"])
    finally:
        client.close()
    assert network_calls == []
    assert any("client secrets file is missing" in blocker for blocker in exc_info.value.blockers)
    assert exc_info.value.publication_id is not None

    publication = service.get_publication(fixture["clip_id"])
    assert publication is not None
    assert publication["status"] == "failed"
    assert publication["youtube_video_id"] is None
    assert publication["upload_bytes_sent"] == 0
    assert "client secrets file is missing" in publication["error"]
    assert publication["title"].startswith("Wildfires")
    assert publication["category_id"] == "22"
    assert publication["privacy_status"] == "private"
    assert publication["tags"]
    assert publication["hashtags"]


def test_publisher_resumable_upload_uses_real_schema_and_persists_progress(
    database: Database, settings: Settings, tmp_path: Path
) -> None:
    fixture = _insert_clip_fixture(database, tmp_path)
    oauth_settings = _oauth_settings(settings, tmp_path).model_copy(
        update={"youtube_upload_chunk_bytes": 262_144}
    )
    SeoService(database, oauth_settings).generate(fixture["clip_id"])
    _write_token(oauth_settings, access_token="access-1")
    assert build_preflight(oauth_settings).ready is True

    video_bytes = bytes((index * 31) % 256 for index in range(600_000))
    video_path = tmp_path / f"clip-{fixture['clip_id']}.mp4"
    video_path.write_bytes(video_bytes)
    with database.connection() as conn:
        conn.execute(
            "UPDATE renders SET output_path = ?, file_size_bytes = ? WHERE id = ?",
            (str(video_path), len(video_bytes), fixture["render_id"]),
        )

    session_uri = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&upload_id=session-1"
    received: list[tuple[int, int, bytes]] = []
    initiate_requests: list[dict[str, Any]] = []

    def upload_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer access-1"
        if request.method == "POST":
            assert request.url.host == "www.googleapis.com"
            assert request.url.path == "/upload/youtube/v3/videos"
            assert request.url.params["uploadType"] == "resumable"
            assert request.url.params["part"] == "snippet,status"
            assert request.headers["X-Upload-Content-Length"] == str(len(video_bytes))
            assert request.headers["X-Upload-Content-Type"] == "video/mp4"
            body = json.loads(request.content.decode("utf-8"))
            initiate_requests.append(body)
            assert set(body) == {"snippet", "status"}
            assert set(body["snippet"]) == {"title", "description", "tags", "categoryId"}
            assert set(body["status"]) == {"privacyStatus", "selfDeclaredMadeForKids"}
            assert body["snippet"]["title"].startswith("Wildfires")
            assert "Harbor Stories" in body["snippet"]["description"]
            assert body["snippet"]["categoryId"] == "22"
            assert body["status"]["privacyStatus"] == "private"
            assert body["status"]["selfDeclaredMadeForKids"] is False
            assert youtube_tags_total_chars(body["snippet"]["tags"]) <= 500
            return httpx.Response(200, headers={"Location": session_uri})
        if request.method == "PUT":
            assert str(request.url) == session_uri
            content_range = request.headers["Content-Range"]
            assert content_range.startswith("bytes ")
            span, total_text = content_range.removeprefix("bytes ").split("/")
            start_text, end_text = span.split("-")
            start, end, total = int(start_text), int(end_text), int(total_text)
            assert total == len(video_bytes)
            chunk = request.content
            assert len(chunk) == end - start + 1
            received.append((start, end, chunk))
            if end < total - 1:
                return httpx.Response(308, headers={"Range": f"bytes=0-{end}"})
            return httpx.Response(
                200,
                json={
                    "kind": "youtube#video",
                    "id": "VIDEO123",
                    "snippet": initiate_requests[-1],
                    "status": {"privacyStatus": "private"},
                },
            )
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    client = httpx.Client(transport=httpx.MockTransport(upload_handler))
    service = PublishingService(database, oauth_settings, http_client=client)
    try:
        outcome = service.publish_clip(fixture["clip_id"])
        assert outcome.status == "published"
        assert outcome.already_published is False
        assert outcome.youtube_video_id == "VIDEO123"
        assert outcome.youtube_url == "https://www.youtube.com/shorts/VIDEO123"
        assert outcome.upload_bytes_sent == len(video_bytes)
        assert outcome.privacy_status == "private"
        assert len(initiate_requests) == 1
        assert [start for start, _, _ in received] == [0, 262_144, 524_288]
        assert received[0][1] == 262_143
        assert received[-1][1] == len(video_bytes) - 1
        assert b"".join(chunk for _, _, chunk in received) == video_bytes

        publication = service.get_publication(fixture["clip_id"])
        assert publication is not None
        assert publication["status"] == "published"
        assert publication["youtube_video_id"] == "VIDEO123"
        assert publication["youtube_url"] == "https://www.youtube.com/shorts/VIDEO123"
        assert publication["upload_bytes_sent"] == len(video_bytes)
        assert publication["upload_session_uri"] is None
        assert publication["upload_response"]["id"] == "VIDEO123"
        assert publication["published_at"] is not None
        assert publication["error"] is None

        request_count = len(received)
        again = service.publish_clip(fixture["clip_id"])
        assert again.already_published is True
        assert again.youtube_video_id == "VIDEO123"
        assert len(received) == request_count
    finally:
        client.close()


def test_publisher_quota_error_is_persisted_and_not_retried(
    database: Database, settings: Settings, tmp_path: Path
) -> None:
    fixture = _insert_clip_fixture(database, tmp_path)
    oauth_settings = _oauth_settings(settings, tmp_path)
    SeoService(database, oauth_settings).generate(fixture["clip_id"])
    _write_token(oauth_settings)
    calls: list[str] = []

    def quota_handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url}")
        return httpx.Response(
            403,
            json={
                "error": {
                    "code": 403,
                    "message": (
                        "The request cannot be completed because you have exceeded your quota."
                    ),
                    "errors": [{"reason": "quotaExceeded", "message": "exceeded"}],
                }
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(quota_handler))
    service = PublishingService(database, oauth_settings, http_client=client)
    try:
        with pytest.raises(PublishError) as exc_info:
            service.publish_clip(fixture["clip_id"])
    finally:
        client.close()
    assert len(calls) == 1
    assert calls[0].startswith("POST ")
    assert exc_info.value.quota_exceeded is True
    assert exc_info.value.retryable is False
    assert "quota" in str(exc_info.value).lower()
    assert "not retried" in str(exc_info.value).lower()
    publication = service.get_publication(fixture["clip_id"])
    assert publication is not None
    assert publication["status"] == "failed"
    assert publication["upload_bytes_sent"] == 0
    assert "quota" in (publication["error"] or "").lower()


def test_publisher_resumes_persisted_upload_session_offset(
    database: Database, settings: Settings, tmp_path: Path
) -> None:
    fixture = _insert_clip_fixture(database, tmp_path)
    oauth_settings = _oauth_settings(settings, tmp_path).model_copy(
        update={"youtube_upload_chunk_bytes": 262_144}
    )
    metadata, _ = SeoService(database, oauth_settings).generate(fixture["clip_id"])
    _write_token(oauth_settings)
    video_bytes = bytes((index * 17) % 256 for index in range(600_000))
    video_path = tmp_path / f"clip-{fixture['clip_id']}.mp4"
    video_path.write_bytes(video_bytes)
    session_uri = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&upload_id=resume-1"
    now_iso = to_iso(utc_now())
    with database.connection() as conn:
        conn.execute(
            "UPDATE renders SET output_path = ?, file_size_bytes = ? WHERE id = ?",
            (str(video_path), len(video_bytes), fixture["render_id"]),
        )
        conn.execute(
            """
            INSERT INTO publications (
                clip_id, render_id, platform, status, title, description,
                tags_json, hashtags_json, category_id, privacy_status,
                made_for_kids, upload_session_uri, upload_bytes_sent,
                upload_response_json, created_at, updated_at
            )
            VALUES (
                ?, ?, 'youtube', 'uploading', ?, ?, ?, ?, '22', 'private',
                0, ?, 262144, '{}', ?, ?
            )
            """,
            (
                fixture["clip_id"],
                fixture["render_id"],
                metadata["title"],
                metadata["description"],
                json.dumps(metadata["tags"]),
                json.dumps(metadata["hashtags"]),
                session_uri,
                now_iso,
                now_iso,
            ),
        )

    requests_seen: list[tuple[str, str, int, int]] = []

    def resume_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/upload/youtube/v3/videos"
        assert request.headers["Authorization"] == "Bearer access-1"
        content_range = request.headers["Content-Range"]
        if content_range == f"bytes */{len(video_bytes)}":
            assert request.method == "PUT"
            assert request.headers["Content-Length"] == "0"
            assert request.content == b""
            requests_seen.append(("status", content_range, 0, 0))
            return httpx.Response(308, headers={"Range": "bytes=0-262143"})
        assert request.method == "PUT"
        assert str(request.url) == session_uri
        span, total_text = content_range.removeprefix("bytes ").split("/")
        start_text, end_text = span.split("-")
        start, end, total = int(start_text), int(end_text), int(total_text)
        assert total == len(video_bytes)
        assert len(request.content) == end - start + 1
        requests_seen.append(("chunk", content_range, start, end))
        if end < total - 1:
            return httpx.Response(308, headers={"Range": f"bytes=0-{end}"})
        return httpx.Response(
            200,
            json={"id": "VIDEO_RESUMED", "snippet": {"title": metadata["title"]}},
        )

    client = httpx.Client(transport=httpx.MockTransport(resume_handler))
    service = PublishingService(database, oauth_settings, http_client=client)
    try:
        outcome = service.publish_clip(fixture["clip_id"])
    finally:
        client.close()
    assert [item[0] for item in requests_seen] == ["status", "chunk", "chunk"]
    assert requests_seen[1][2:] == (262_144, 524_287)
    assert requests_seen[2][2:] == (524_288, len(video_bytes) - 1)
    assert outcome.youtube_video_id == "VIDEO_RESUMED"
    assert outcome.already_published is False
    assert outcome.upload_bytes_sent == len(video_bytes)
    publication = service.get_publication(fixture["clip_id"])
    assert publication is not None
    assert publication["status"] == "published"
    assert publication["upload_session_uri"] is None
    assert publication["upload_bytes_sent"] == len(video_bytes)
