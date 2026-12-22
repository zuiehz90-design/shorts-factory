"""YouTube Data API v3 resumable publishing service.

The service never fabricates an upload. Before touching the network it checks
for installed-app OAuth files and scopes; missing credentials are persisted as
a failed per-clip publication record with explicit blocker instructions.

Uploads follow Google's real resumable protocol:

1. ``POST /upload/youtube/v3/videos?uploadType=resumable&part=snippet,status``
   with the Video resource JSON and ``X-Upload-Content-*`` headers.
2. ``PUT`` chunks to the returned session URI with ``Content-Range`` headers;
   ``308 Resume Incomplete`` continues, ``200/201`` completes with the video id.
3. Upload session URI and bytes sent are persisted in ``publications`` so a
   retry can resume instead of silently starting over.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from shorts_factory.agents.base import AgentError, PermanentAgentError
from shorts_factory.clock import to_iso, utc_now
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.ingestion import resolve_stored_path
from shorts_factory.youtube_api import (
    YouTubeApiError,
    parse_upload_complete_payload,
    parse_youtube_error,
)
from shorts_factory.youtube_auth import (
    OAuthBlockedError,
    OAuthTokenError,
    build_preflight,
    get_valid_token,
)

_RANGE_RE = re.compile(r"bytes=0-(\d+)")


class PublishError(RuntimeError):
    retryable = False
    quota_exceeded = False

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        quota_exceeded: bool = False,
        code: str = "publish_error",
    ) -> None:
        self.retryable = retryable
        self.quota_exceeded = quota_exceeded
        self.code = code
        super().__init__(message)


class PublishBlockedError(PublishError):
    """Preflight refused publishing because credentials/scopes are missing."""

    def __init__(
        self,
        blockers: list[str],
        *,
        publication_id: int | None = None,
        message: str | None = None,
    ) -> None:
        self.blockers = list(blockers)
        self.publication_id = publication_id
        super().__init__(
            message
            or "YouTube publishing blocked: " + " ".join(self.blockers),
            retryable=False,
            code="publish_blocked",
        )


@dataclass(frozen=True, slots=True)
class VideoMetadata:
    title: str
    description: str
    tags: tuple[str, ...]
    category_id: str
    privacy_status: str
    made_for_kids: bool

    def to_resource(self) -> dict[str, Any]:
        return build_video_resource(self)


@dataclass(frozen=True, slots=True)
class PublishOutcome:
    publication_id: int
    clip_id: int
    render_id: int
    status: str
    already_published: bool
    youtube_video_id: str | None
    youtube_url: str | None
    upload_bytes_sent: int
    file_size_bytes: int
    title: str
    privacy_status: str
    created: bool
    blocker: str | None = None
    quota_exceeded: bool = False


def _json_dumps(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _load_json_array(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed if isinstance(item, str)]


def _load_json_object(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def youtube_tags_total_chars(tags: list[str] | tuple[str, ...]) -> int:
    """YouTube checks the 500-char tag budget before filtering."""
    total = 0
    for index, tag in enumerate(tags):
        cleaned = str(tag)
        if index:
            total += 1
        if " " in cleaned:
            total += 2
        total += len(cleaned)
    return total


def validate_video_metadata(metadata: VideoMetadata) -> None:
    if not (1 <= len(metadata.title) <= 100):
        raise PublishError(
            f"YouTube title must be 1-100 characters; got {len(metadata.title)}.",
            code="invalid_title",
        )
    if "<" in metadata.title or ">" in metadata.title:
        raise PublishError("YouTube title cannot contain '<' or '>'.", code="invalid_title")
    if len(metadata.description) > 5000:
        raise PublishError(
            f"YouTube description exceeds 5000 characters ({len(metadata.description)}).",
            code="invalid_description",
        )
    if "<" in metadata.description or ">" in metadata.description:
        raise PublishError(
            "YouTube description cannot contain '<' or '>'.", code="invalid_description"
        )
    if metadata.privacy_status not in ("private", "unlisted", "public"):
        raise PublishError(
            f"Unsupported privacy_status {metadata.privacy_status!r}.", code="invalid_privacy"
        )
    if not metadata.category_id.isdigit():
        raise PublishError(
            f"YouTube categoryId must be a numeric string, got {metadata.category_id!r}.",
            code="invalid_category",
        )
    total = youtube_tags_total_chars(metadata.tags)
    if total > 500:
        raise PublishError(
            f"YouTube tags exceed 500 characters before filtering ({total}).",
            code="invalid_tags",
        )
    if any(len(tag) > 100 for tag in metadata.tags):
        raise PublishError("Each YouTube tag must be at most 100 characters.", code="invalid_tags")
    if any("<" in tag or ">" in tag for tag in metadata.tags):
        raise PublishError("YouTube tags cannot contain '<' or '>'.", code="invalid_tags")


def build_video_resource(metadata: VideoMetadata) -> dict[str, Any]:
    validate_video_metadata(metadata)
    return {
        "snippet": {
            "title": metadata.title,
            "description": metadata.description,
            "tags": list(metadata.tags),
            "categoryId": metadata.category_id,
        },
        "status": {
            "privacyStatus": metadata.privacy_status,
            "selfDeclaredMadeForKids": bool(metadata.made_for_kids),
        },
    }


def _chunk_size(chunk_bytes: int) -> int:
    if chunk_bytes <= 0 or chunk_bytes % (256 * 1024) != 0:
        raise PublishError(
            "YouTube resumable chunk size must be a positive multiple of 256 KiB.",
            code="invalid_chunk_size",
        )
    return chunk_bytes


class PublishingService:
    def __init__(
        self,
        database: Database,
        settings: Settings,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.database = database
        self.settings = settings
        self._http_client = http_client

    # Data loading ---------------------------------------------------------

    def _load_context(self, clip_id: int) -> dict[str, Any]:
        with self.database.connection() as conn:
            clip_row = conn.execute(
                """
                SELECT c.*, p.title AS podcast_title, p.webpage_url, p.source_id,
                       p.thumbnail_url, s.name AS source_name
                FROM clips c
                JOIN podcasts p ON p.id = c.podcast_id
                JOIN sources s ON s.id = p.source_id
                WHERE c.id = ?
                """,
                (clip_id,),
            ).fetchone()
            if clip_row is None:
                raise PermanentAgentError(f"Clip {clip_id} was not found.")
            render_row = conn.execute(
                """
                SELECT * FROM renders
                WHERE clip_id = ? AND qc_status = 'passed'
                ORDER BY version DESC LIMIT 1
                """,
                (clip_id,),
            ).fetchone()
            seo_row = conn.execute(
                "SELECT * FROM seo_metadata WHERE clip_id = ?", (clip_id,)
            ).fetchone()
            publication_row = conn.execute(
                "SELECT * FROM publications WHERE clip_id = ? AND platform = 'youtube'",
                (clip_id,),
            ).fetchone()
        if render_row is None:
            raise PermanentAgentError(
                f"Clip {clip_id} has no QC-passed render; publishing refused."
            )
        if seo_row is None:
            raise PermanentAgentError(
                f"Clip {clip_id} has no SEO metadata; run the SEO Agent before publishing."
            )
        context = dict(clip_row)
        context["render_id"] = int(render_row["id"])
        context["render_output_path"] = render_row["output_path"]
        context["render_qc_status"] = render_row["qc_status"]
        context["seo"] = dict(seo_row)
        context["publication"] = dict(publication_row) if publication_row is not None else None
        return context

    @staticmethod
    def _metadata_from_context(context: dict[str, Any]) -> VideoMetadata:
        seo = context["seo"]
        return VideoMetadata(
            title=str(seo["title"]),
            description=str(seo["description"]),
            tags=tuple(_load_json_array(seo["tags_json"])),
            category_id=str(seo["category_id"]),
            privacy_status=str(seo["privacy_status"]),
            made_for_kids=False,
        )

    # Publication persistence ---------------------------------------------

    def _upsert_publication(
        self,
        clip_id: int,
        render_id: int,
        metadata: VideoMetadata,
        seo: dict[str, Any],
        *,
        status: str,
        error: str | None,
        reset_upload: bool = False,
    ) -> tuple[int, bool]:
        now_iso = to_iso(utc_now())
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT * FROM publications WHERE clip_id = ? AND platform = 'youtube'",
                    (clip_id,),
                ).fetchone()
                hashtags_json = seo.get("hashtags_json") or "[]"
                if existing is None:
                    cursor = conn.execute(
                        """
                        INSERT INTO publications (
                            clip_id, render_id, platform, status, title, description,
                            tags_json, hashtags_json, category_id, privacy_status,
                            made_for_kids, error, seo_model, seo_prompt_version,
                            upload_bytes_sent, upload_response_json,
                            created_at, updated_at
                        )
                        VALUES (?, ?, 'youtube', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '{}', ?, ?)
                        """,
                        (
                            clip_id,
                            render_id,
                            status,
                            metadata.title,
                            metadata.description,
                            _json_dumps(list(metadata.tags)),
                            hashtags_json,
                            metadata.category_id,
                            metadata.privacy_status,
                            int(metadata.made_for_kids),
                            error[:1000] if error else None,
                            seo.get("seo_model"),
                            seo.get("prompt_version"),
                            now_iso,
                            now_iso,
                        ),
                    )
                    assert cursor.lastrowid is not None
                    conn.execute("COMMIT")
                    return int(cursor.lastrowid), True
                publication_id = int(existing["id"])
                conn.execute(
                    """
                    UPDATE publications
                    SET render_id = ?, title = ?, description = ?, tags_json = ?,
                        hashtags_json = ?, category_id = ?, privacy_status = ?,
                        made_for_kids = ?, status = ?, error = ?, seo_model = ?,
                        seo_prompt_version = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        render_id,
                        metadata.title,
                        metadata.description,
                        _json_dumps(list(metadata.tags)),
                        hashtags_json,
                        metadata.category_id,
                        metadata.privacy_status,
                        int(metadata.made_for_kids),
                        status,
                        error[:1000] if error else None,
                        seo.get("seo_model"),
                        seo.get("prompt_version"),
                        now_iso,
                        publication_id,
                    ),
                )
                if reset_upload:
                    conn.execute(
                        """
                        UPDATE publications
                        SET upload_session_uri = NULL, upload_bytes_sent = 0,
                            upload_response_json = '{}', youtube_video_id = NULL,
                            youtube_url = NULL, published_at = NULL
                        WHERE id = ?
                        """,
                        (publication_id,),
                    )
                conn.execute("COMMIT")
                return publication_id, False
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def _update_publication_fields(self, publication_id: int, **fields: Any) -> None:
        if not fields:
            return
        allowed = {
            "status",
            "error",
            "upload_session_uri",
            "upload_bytes_sent",
            "upload_response_json",
            "youtube_video_id",
            "youtube_url",
            "published_at",
            "analytics_synced_at",
        }
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"Unsupported publication field {key!r}")
            assignments.append(f"{key} = ?")
            values.append(value)
        assignments.append("updated_at = ?")
        values.append(to_iso(utc_now()))
        values.append(publication_id)
        with self.database.connection() as conn:
            conn.execute(
                f"UPDATE publications SET {', '.join(assignments)} WHERE id = ?",
                values,
            )

    # HTTP helpers ---------------------------------------------------------

    def _make_client(self) -> tuple[httpx.Client, bool]:
        if self._http_client is not None:
            return self._http_client, False
        timeout = httpx.Timeout(self.settings.youtube_upload_timeout_seconds, connect=30.0)
        return httpx.Client(timeout=timeout, trust_env=False), True

    def _initiate_session(
        self,
        client: httpx.Client,
        access_token: str,
        metadata: VideoMetadata,
        file_size: int,
        resource: dict[str, Any],
    ) -> str:
        url = f"{self.settings.youtube_upload_api_base.rstrip('/')}/videos"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Length": str(file_size),
            "X-Upload-Content-Type": "video/mp4",
        }
        try:
            response = client.post(
                url,
                params={"uploadType": "resumable", "part": "snippet,status"},
                content=json.dumps(resource, ensure_ascii=False).encode("utf-8"),
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise PublishError(
                f"Initiating YouTube upload failed with network error: {exc}",
                retryable=True,
                code="upload_network_error",
            ) from exc
        if response.status_code >= 400:
            raise parse_youtube_error(response, action="Initiating YouTube resumable upload")
        location = response.headers.get("location") or response.headers.get("Location")
        if not location:
            raise PublishError(
                "YouTube resumable upload initiation returned no Location session URI.",
                retryable=False,
                code="missing_upload_location",
            )
        return location

    def _begin_session(
        self,
        publication_id: int,
        client: httpx.Client,
        access_token: str,
        metadata: VideoMetadata,
        file_size: int,
        resource: dict[str, Any],
    ) -> str:
        try:
            return self._initiate_session(
                client, access_token, metadata, file_size, resource
            )
        except YouTubeApiError as exc:
            self._update_publication_fields(
                publication_id, status="failed", error=str(exc)[:1000]
            )
            raise PublishError(
                str(exc),
                retryable=exc.retryable,
                quota_exceeded=exc.quota_exceeded,
                code="quota_exceeded" if exc.quota_exceeded else "upload_init_failed",
            ) from exc
        except PublishError as exc:
            self._update_publication_fields(
                publication_id, status="failed", error=str(exc)[:1000]
            )
            raise

    @staticmethod
    def _resume_offset(
        client: httpx.Client, session_uri: str, access_token: str, total: int
    ) -> int:
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Length": "0",
            "Content-Range": f"bytes */{total}",
        }
        try:
            response = client.put(session_uri, content=b"", headers=headers)
        except httpx.HTTPError as exc:
            raise PublishError(
                f"Checking resumable upload status failed: {exc}",
                retryable=True,
                code="upload_status_network_error",
            ) from exc
        if response.status_code in (200, 201):
            return total
        if response.status_code == 308:
            match = _RANGE_RE.search(response.headers.get("range", ""))
            return int(match.group(1)) + 1 if match else 0
        if response.status_code == 404:
            raise PublishError(
                "YouTube resumable upload session expired.", retryable=False, code="session_expired"
            )
        raise parse_youtube_error(response, action="Checking YouTube resumable upload status")

    # Publish --------------------------------------------------------------

    def publish_clip(self, clip_id: int) -> PublishOutcome:
        context = self._load_context(clip_id)
        seo = context["seo"]
        render_id = int(context["render_id"])
        metadata = self._metadata_from_context(context)
        existing = context["publication"]
        if existing is not None and existing.get("youtube_video_id") and existing.get(
            "status"
        ) in ("published", "processing"):
            return PublishOutcome(
                publication_id=int(existing["id"]),
                clip_id=clip_id,
                render_id=int(existing["render_id"]),
                status=str(existing["status"]),
                already_published=True,
                youtube_video_id=str(existing["youtube_video_id"]),
                youtube_url=existing.get("youtube_url"),
                upload_bytes_sent=int(existing.get("upload_bytes_sent") or 0),
                file_size_bytes=int(existing.get("upload_bytes_sent") or 0),
                title=str(existing["title"]),
                privacy_status=str(existing["privacy_status"]),
                created=False,
            )

        preflight = build_preflight(self.settings)
        if not preflight.ready:
            publication_id, _ = self._upsert_publication(
                clip_id,
                render_id,
                metadata,
                seo,
                status="failed",
                error="; ".join(preflight.blockers),
            )
            raise PublishBlockedError(
                preflight.blockers,
                publication_id=publication_id,
                message=(
                    f"YouTube publish preflight blocked for clip {clip_id} "
                    f"(publication {publication_id}): " + " ".join(preflight.blockers)
                ),
            )

        try:
            validate_video_metadata(metadata)
        except PublishError as exc:
            self._upsert_publication(
                clip_id, render_id, metadata, seo, status="failed", error=str(exc)
            )
            raise
        resource = build_video_resource(metadata)
        stored_output = context.get("render_output_path")
        if not isinstance(stored_output, str) or not stored_output.strip():
            message = f"Clip {clip_id} QC-passed render has no output file path."
            self._upsert_publication(
                clip_id, render_id, metadata, seo, status="failed", error=message
            )
            raise PermanentAgentError(message)
        video_path: Path = resolve_stored_path(self.settings, stored_output)
        if not video_path.is_file() or video_path.stat().st_size <= 0:
            message = f"Clip {clip_id} render file is missing or empty: {stored_output}"
            self._upsert_publication(
                clip_id, render_id, metadata, seo, status="failed", error=message
            )
            raise PermanentAgentError(message)
        file_size = video_path.stat().st_size
        chunk_size = _chunk_size(self.settings.youtube_upload_chunk_bytes)

        client, owns_client = self._make_client()
        try:
            try:
                lease = get_valid_token(self.settings, http_client=client)
            except (OAuthBlockedError, OAuthTokenError) as exc:
                error_text = str(exc)
                publication_id, _ = self._upsert_publication(
                    clip_id, render_id, metadata, seo, status="failed", error=error_text
                )
                if isinstance(exc, OAuthBlockedError):
                    raise PublishBlockedError(
                        exc.blockers,
                        publication_id=publication_id,
                        message=(
                            f"YouTube OAuth is not usable for clip {clip_id} "
                            f"(publication {publication_id}): {error_text}"
                        ),
                    ) from exc
                raise PublishError(
                    f"YouTube OAuth token refresh failed for clip {clip_id}: {error_text}",
                    retryable=exc.retryable,
                    code="oauth_refresh_failed",
                ) from exc

            # Create or update the per-clip publication row in uploading state,
            # reusing a persisted resumable session if one is in progress.
            if existing is None or not existing.get("upload_session_uri"):
                publication_id, created = self._upsert_publication(
                    clip_id,
                    render_id,
                    metadata,
                    seo,
                    status="uploading",
                    error=None,
                    reset_upload=True,
                )
                session_uri = self._begin_session(
                    publication_id,
                    client,
                    lease.access_token,
                    metadata,
                    file_size,
                    resource,
                )
                self._update_publication_fields(
                    publication_id,
                    status="uploading",
                    upload_session_uri=session_uri,
                    upload_bytes_sent=0,
                    error=None,
                )
            else:
                publication_id = int(existing["id"])
                created = False
                session_uri = str(existing["upload_session_uri"])
                offset = int(existing.get("upload_bytes_sent") or 0)
                if offset <= 0:
                    self._upsert_publication(
                        clip_id, render_id, metadata, seo, status="uploading", error=None
                    )
                else:
                    try:
                        offset = self._resume_offset(
                            client, session_uri, lease.access_token, file_size
                        )
                    except PublishError as exc:
                        if exc.code != "session_expired":
                            raise
                        publication_id, created = self._upsert_publication(
                            clip_id,
                            render_id,
                            metadata,
                            seo,
                            status="uploading",
                            error=None,
                            reset_upload=True,
                        )
                        session_uri = self._begin_session(
                            publication_id,
                            client,
                            lease.access_token,
                            metadata,
                            file_size,
                            resource,
                        )
                        offset = 0
                    self._update_publication_fields(
                        publication_id, upload_bytes_sent=offset
                    )

            start = int(
                self._publication_value(publication_id, "upload_bytes_sent") or 0
            )
            if start >= file_size:
                # Query the session once to complete an already-fully-sent file.
                try:
                    self._resume_offset(client, session_uri, lease.access_token, file_size)
                except PublishError as exc:
                    raise PublishError(
                        f"Resumable upload status check failed: {exc}", retryable=exc.retryable
                    ) from exc
                start = 0
                publication_id, created = self._upsert_publication(
                    clip_id,
                    render_id,
                    metadata,
                    seo,
                    status="uploading",
                    error=None,
                    reset_upload=True,
                )
                session_uri = self._begin_session(
                    publication_id,
                    client,
                    lease.access_token,
                    metadata,
                    file_size,
                    resource,
                )

            with video_path.open("rb") as handle:
                handle.seek(start)
                while start < file_size:
                    chunk = handle.read(min(chunk_size, file_size - start))
                    if not chunk:
                        break
                    end = start + len(chunk) - 1
                    headers = {
                        "Authorization": f"Bearer {lease.access_token}",
                        "Content-Type": "video/mp4",
                        "Content-Length": str(len(chunk)),
                        "Content-Range": f"bytes {start}-{end}/{file_size}",
                    }
                    try:
                        response = client.put(session_uri, content=chunk, headers=headers)
                    except httpx.HTTPError as exc:
                        self._update_publication_fields(
                            publication_id,
                            error=f"YouTube upload network error: {exc}"[:1000],
                        )
                        raise PublishError(
                            f"YouTube upload network error at byte {start}: {exc}",
                            retryable=True,
                            code="upload_network_error",
                        ) from exc
                    if response.status_code in (200, 201):
                        try:
                            payload = response.json()
                            resource_payload = parse_upload_complete_payload(payload)
                        except ValueError as exc:
                            raise PublishError(
                                "YouTube upload completion returned invalid JSON.",
                                code="invalid_upload_response",
                            ) from exc
                        except YouTubeApiError as exc:
                            raise PublishError(str(exc), code="invalid_upload_response") from exc
                        video_id = str(resource_payload["id"])
                        published_at = to_iso(utc_now())
                        self._update_publication_fields(
                            publication_id,
                            status="published",
                            youtube_video_id=video_id,
                            youtube_url=f"https://www.youtube.com/shorts/{video_id}",
                            published_at=published_at,
                            upload_session_uri=None,
                            upload_bytes_sent=file_size,
                            upload_response_json=_json_dumps(resource_payload),
                            error=None,
                            analytics_synced_at=None,
                        )
                        publication_row = self._publication_row(publication_id)
                        return PublishOutcome(
                            publication_id=publication_id,
                            clip_id=clip_id,
                            render_id=render_id,
                            status="published",
                            already_published=False,
                            youtube_video_id=video_id,
                            youtube_url=str(publication_row["youtube_url"]),
                            upload_bytes_sent=file_size,
                            file_size_bytes=file_size,
                            title=metadata.title,
                            privacy_status=metadata.privacy_status,
                            created=created,
                        )
                    if response.status_code == 308:
                        match = _RANGE_RE.search(response.headers.get("range", ""))
                        next_offset = int(match.group(1)) + 1 if match else start
                        if next_offset <= start:
                            raise PublishError(
                                "YouTube returned 308 without advancing the upload offset.",
                                retryable=True,
                                code="upload_stalled",
                            )
                        start = min(next_offset, file_size)
                        self._update_publication_fields(
                            publication_id,
                            status="uploading",
                            upload_bytes_sent=start,
                            error=None,
                        )
                        handle.seek(start)
                        continue
                    api_error = parse_youtube_error(response, action="Uploading video bytes")
                    if api_error.status_code == 404:
                        self._update_publication_fields(
                            publication_id,
                            status="failed",
                            upload_session_uri=None,
                            error=str(api_error)[:1000],
                        )
                        raise PublishError(
                            f"{api_error}. Upload session expired; start a new upload.",
                            retryable=True,
                            code="session_expired",
                        ) from api_error
                    self._update_publication_fields(
                        publication_id,
                        status="failed" if not api_error.retryable else "uploading",
                        error=str(api_error)[:1000],
                    )
                    raise PublishError(
                        str(api_error),
                        retryable=api_error.retryable,
                        quota_exceeded=api_error.quota_exceeded,
                        code="quota_exceeded" if api_error.quota_exceeded else "upload_failed",
                    ) from api_error
            error_text = "YouTube upload ended without a completion response."
            self._update_publication_fields(
                publication_id, status="failed", error=error_text
            )
            raise PublishError(error_text, retryable=True, code="upload_incomplete")
        except (PublishError, PermanentAgentError):
            raise
        except YouTubeApiError as exc:
            raise PublishError(
                str(exc), retryable=exc.retryable, quota_exceeded=exc.quota_exceeded
            ) from exc
        finally:
            if owns_client:
                client.close()

    def _publication_row(self, publication_id: int) -> sqlite3.Row:
        with self.database.connection() as conn:
            row = conn.execute(
                "SELECT * FROM publications WHERE id = ?", (publication_id,)
            ).fetchone()
        if row is None:
            raise PermanentAgentError(f"Publication {publication_id} was not found.")
        return row

    def _publication_value(self, publication_id: int, column: str) -> Any:
        return self._publication_row(publication_id)[column]

    def get_publication(self, clip_id: int) -> dict[str, Any] | None:
        with self.database.connection() as conn:
            row = conn.execute(
                "SELECT * FROM publications WHERE clip_id = ? AND platform = 'youtube'",
                (clip_id,),
            ).fetchone()
        return self.publication_payload(row) if row is not None else None

    @staticmethod
    def publication_payload(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "clip_id": int(row["clip_id"]),
            "render_id": int(row["render_id"]),
            "platform": row["platform"],
            "status": row["status"],
            "title": row["title"],
            "description": row["description"],
            "tags": _load_json_array(row["tags_json"]),
            "hashtags": _load_json_array(row["hashtags_json"]),
            "category_id": row["category_id"],
            "privacy_status": row["privacy_status"],
            "made_for_kids": bool(row["made_for_kids"]),
            "youtube_video_id": row["youtube_video_id"],
            "youtube_url": row["youtube_url"],
            "scheduled_at": row["scheduled_at"],
            "published_at": row["published_at"],
            "error": row["error"],
            "seo_model": row["seo_model"],
            "seo_prompt_version": row["seo_prompt_version"],
            "upload_session_uri": row["upload_session_uri"],
            "upload_bytes_sent": int(row["upload_bytes_sent"] or 0),
            "upload_response": _load_json_object(row["upload_response_json"]),
            "analytics_synced_at": row["analytics_synced_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_publications(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self.database.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM publications ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self.publication_payload(row) for row in rows]


def publication_metadata_from_seo(seo: dict[str, Any]) -> VideoMetadata:
    return VideoMetadata(
        title=str(seo["title"]),
        description=str(seo["description"]),
        tags=tuple(_load_json_array(seo["tags_json"])),
        category_id=str(seo["category_id"]),
        privacy_status=str(seo["privacy_status"]),
        made_for_kids=False,
    )


__all__ = [
    "AgentError",
    "PublishBlockedError",
    "PublishError",
    "PublishOutcome",
    "PublishingService",
    "VideoMetadata",
    "build_video_resource",
    "publication_metadata_from_seo",
    "validate_video_metadata",
    "youtube_tags_total_chars",
]
