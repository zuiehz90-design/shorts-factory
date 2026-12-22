"""Resumable, content-deduplicated episode ingestion.

Download flow:

1. The same episode (same podcast row) is never downloaded twice: once its
   audio is stored with a SHA-256, later attempts return immediately when the
   local file is intact.
2. A duplicate episode row pointing at the same normalized enclosure URL is
   rejected as a duplicate before any network request.
3. Downloads stream to ``episode-<podcast_id>.part``. On a retry the ingest
   resumes with HTTP ``Range`` + ``If-Range`` when the previous response
   supplied a validator; otherwise it restarts cleanly.
4. The completed file is hashed with SHA-256. If another podcast row already
   owns that content hash, this row is marked as a duplicate and the audio is
   not stored twice. Otherwise the part file is atomically moved to
   ``<sha256>.<ext>`` and the podcast row records path, hash, duration and
   timestamps.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ConfigDict

from shorts_factory.agents.base import AgentError, PermanentAgentError
from shorts_factory.clock import to_iso, utc_now
from shorts_factory.config import Settings
from shorts_factory.database import Database

_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)
_TRACKING_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "ref_src"}
_AUDIO_EXTENSIONS = {
    ".mp3",
    ".m4a",
    ".aac",
    ".ogg",
    ".oga",
    ".opus",
    ".wav",
    ".flac",
    ".mp4",
    ".webm",
}
_CONTENT_TYPE_EXTENSIONS = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/flac": ".flac",
    "audio/webm": ".webm",
}


class IngestResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    podcast_id: int
    status: Literal["downloaded", "already_downloaded", "duplicate"]
    local_audio_path: str | None = None
    content_sha256: str | None = None
    bytes_total: int = 0
    resumed_from_bytes: int = 0
    duplicate_of_podcast_id: int | None = None
    duplicate_reason: str | None = None
    duration_ms: int | None = None
    download_attempts: int = 0


def _json_dumps(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _load_metadata(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def normalize_media_url(url: str) -> str:
    """Canonical form used for pre-download duplicate detection."""
    parts = urlsplit(url.strip())
    query = parse_qsl(parts.query, keep_blank_values=True)
    filtered = [
        (key, value)
        for key, value in query
        if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_PARAMS
    ]
    return urlunsplit(
        (
            parts.scheme.lower(),
            parts.netloc.lower(),
            parts.path,
            urlencode(sorted(filtered)),
            "",
        )
    )


def resolve_stored_path(settings: Settings, value: str | Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else settings.resolve_path(path)


def _choose_extension(content_type: str | None, final_url: str | None) -> str:
    if content_type:
        mime = content_type.split(";", 1)[0].strip().lower()
        if mime in _CONTENT_TYPE_EXTENSIONS:
            return _CONTENT_TYPE_EXTENSIONS[mime]
    if final_url:
        suffix = Path(urlsplit(final_url).path).suffix.lower()
        if suffix in _AUDIO_EXTENSIONS:
            return suffix
    return ".audio"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def _ffprobe_duration_ms(settings: Settings, path: Path) -> int | None:
    try:
        process = await asyncio.create_subprocess_exec(
            settings.ffprobe_path,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except (FileNotFoundError, OSError):
        return None
    try:
        stdout, _stderr = await asyncio.wait_for(process.communicate(), timeout=30.0)
    except TimeoutError:
        process.kill()
        await process.communicate()
        return None
    if process.returncode != 0:
        return None
    raw = stdout.decode("utf-8", errors="replace").strip().splitlines()
    if not raw:
        return None
    try:
        seconds = float(raw[0])
    except ValueError:
        return None
    if seconds <= 0:
        return None
    return int(round(seconds * 1000))


def _parse_content_total(content_range: str | None) -> int | None:
    if not content_range:
        return None
    match = _CONTENT_RANGE_RE.match(content_range.strip())
    if not match or match.group(3) == "*":
        return None
    try:
        return int(match.group(3))
    except ValueError:
        return None


class EpisodeIngestor:
    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings

    # Metadata helpers -----------------------------------------------------

    def _write_metadata(
        self,
        podcast_id: int,
        metadata: dict[str, Any],
        *,
        status: str | None = None,
        now_iso: str | None = None,
    ) -> None:
        timestamp = now_iso or to_iso(utc_now())
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if status is None:
                    conn.execute(
                        "UPDATE podcasts SET metadata_json = ?, updated_at = ? WHERE id = ?",
                        (_json_dumps(metadata), timestamp, podcast_id),
                    )
                else:
                    conn.execute(
                        "UPDATE podcasts SET metadata_json = ?, status = ?, updated_at = ? "
                        "WHERE id = ?",
                        (_json_dumps(metadata), status, timestamp, podcast_id),
                    )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def _mark_duplicate(
        self,
        podcast_id: int,
        *,
        duplicate_of: int,
        reason: str,
        sha256: str | None,
        metadata: dict[str, Any],
        bytes_total: int,
    ) -> IngestResult:
        now_iso = to_iso(utc_now())
        duplicate_meta = {
            "duplicate_of_podcast_id": duplicate_of,
            "reason": reason,
            "content_sha256_at_detection": sha256,
            "detected_at": now_iso,
        }
        metadata["duplicate"] = duplicate_meta
        download_meta = metadata.get("download")
        if isinstance(download_meta, dict):
            download_meta["status"] = "duplicate"
            download_meta["bytes_downloaded"] = bytes_total
            metadata["download"] = download_meta
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE podcasts
                    SET status = 'rejected',
                        local_audio_path = NULL,
                        content_sha256 = NULL,
                        metadata_json = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (_json_dumps(metadata), now_iso, podcast_id),
                )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return IngestResult(
            podcast_id=podcast_id,
            status="duplicate",
            duplicate_of_podcast_id=duplicate_of,
            duplicate_reason=reason,
            bytes_total=bytes_total,
        )

    # Main flow ------------------------------------------------------------

    async def ingest(self, podcast_id: int) -> IngestResult:
        now = utc_now()
        now_iso = to_iso(now)
        self.settings.downloads_dir.mkdir(parents=True, exist_ok=True)

        with self.database.connection() as conn:
            row = conn.execute(
                """
                SELECT p.*, s.rights_status AS source_rights_status
                FROM podcasts p
                JOIN sources s ON s.id = p.source_id
                WHERE p.id = ?
                """,
                (podcast_id,),
            ).fetchone()
        if row is None:
            raise PermanentAgentError(f"Podcast {podcast_id} was not found.")
        media_url = (row["media_url"] or "").strip()
        if not media_url:
            raise PermanentAgentError(f"Podcast {podcast_id} has no media_url.")

        metadata = _load_metadata(row["metadata_json"])
        download_meta = (
            metadata.get("download") if isinstance(metadata.get("download"), dict) else {}
        )
        attempts = int(download_meta.get("attempts", 0) or 0) + 1

        # 1. Same podcast row already ingested and the local file is intact.
        if row["local_audio_path"] and row["content_sha256"]:
            existing_path = resolve_stored_path(self.settings, row["local_audio_path"])
            if existing_path.is_file() and existing_path.stat().st_size > 0:
                return IngestResult(
                    podcast_id=podcast_id,
                    status="already_downloaded",
                    local_audio_path=row["local_audio_path"],
                    content_sha256=row["content_sha256"],
                    bytes_total=existing_path.stat().st_size,
                    resumed_from_bytes=existing_path.stat().st_size,
                    duration_ms=row["duration_ms"],
                    download_attempts=attempts - 1,
                )
            # DB points to a missing/empty file: clear stale state and download again.
            with self.database.connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        UPDATE podcasts
                        SET local_audio_path = NULL,
                            content_sha256 = NULL,
                            downloaded_at = NULL,
                            status = 'approved',
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now_iso, podcast_id),
                    )
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
            row = {**dict(row), "local_audio_path": None, "content_sha256": None}  # type: ignore[assignment]

        part_path = self.settings.downloads_dir / f"episode-{podcast_id}.part"

        # 2. Duplicate enclosure URL already ingested under another episode row.
        normalized_url = normalize_media_url(media_url)
        with self.database.connection() as conn:
            candidates = conn.execute(
                """
                SELECT id, media_url, local_audio_path, content_sha256
                FROM podcasts
                WHERE id <> ?
                  AND media_url IS NOT NULL
                  AND local_audio_path IS NOT NULL
                  AND content_sha256 IS NOT NULL
                """,
                (podcast_id,),
            ).fetchall()
        for other in candidates:
            if normalize_media_url(other["media_url"]) != normalized_url:
                continue
            other_path = resolve_stored_path(self.settings, other["local_audio_path"])
            if not other_path.is_file() or other_path.stat().st_size <= 0:
                continue
            if part_path.is_file():
                part_path.unlink(missing_ok=True)
            return self._mark_duplicate(
                podcast_id,
                duplicate_of=int(other["id"]),
                reason="normalized_media_url",
                sha256=other["content_sha256"],
                metadata=metadata,
                bytes_total=0,
            )

        # 3. Resumable download.
        if part_path.is_file():
            part_size = part_path.stat().st_size
            previous_url = download_meta.get("media_url")
            etag = download_meta.get("etag")
            last_modified = download_meta.get("last_modified")
            previous_total = download_meta.get("total_bytes")
            if previous_url != media_url:
                part_path.unlink(missing_ok=True)
                part_size = 0
                etag = None
                last_modified = None
                previous_total = None
            elif part_size > 0 and not (etag or last_modified):
                # No validator: a resumed byte range could stitch different content.
                part_path.unlink(missing_ok=True)
                part_size = 0
                previous_total = None
            elif (
                isinstance(previous_total, int)
                and previous_total > 0
                and part_size > previous_total
            ):
                part_path.unlink(missing_ok=True)
                part_size = 0
        else:
            part_size = 0
            etag = (
                download_meta.get("etag")
                if download_meta.get("media_url") == media_url
                else None
            )
            last_modified = (
                download_meta.get("last_modified")
                if download_meta.get("media_url") == media_url
                else None
            )
            previous_total = None

        headers = {
            "Accept": "audio/*,application/octet-stream;q=0.8,*/*;q=0.5",
            "Accept-Encoding": "identity",
        }
        if part_size > 0:
            headers["Range"] = f"bytes={part_size}-"
            validator = etag or last_modified
            if validator:
                headers["If-Range"] = str(validator)

        download_state: dict[str, Any] = {
            "media_url": media_url,
            "status": "in_progress",
            "attempts": attempts,
            "bytes_downloaded": part_size,
            "total_bytes": previous_total if isinstance(previous_total, int) else None,
            "etag": etag,
            "last_modified": last_modified,
            "resumed_from_bytes": part_size,
            "started_at": now_iso,
        }
        metadata["download"] = download_state
        self._write_metadata(podcast_id, metadata, now_iso=now_iso)

        timeout = httpx.Timeout(
            self.settings.download_timeout_seconds,
            connect=min(15.0, self.settings.download_timeout_seconds),
        )
        effective_resume_from = 0
        final_size = part_size
        total_bytes: int | None = (
            previous_total if isinstance(previous_total, int) else None
        )
        content_type: str | None = None
        final_url: str | None = None
        try:
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=True,
                trust_env=False,
                headers={"User-Agent": self.settings.discovery_user_agent},
            ) as client:
                async with client.stream("GET", media_url, headers=headers) as response:
                    status_code = response.status_code
                    if status_code == 416:
                        part_path.unlink(missing_ok=True)
                        raise AgentError(
                            "Server rejected the resume range; restarting from byte 0.",
                            retryable=True,
                        )
                    if status_code >= 400:
                        retryable = status_code in (408, 425, 429) or status_code >= 500
                        raise AgentError(
                            f"Download failed with HTTP {status_code} for {media_url}",
                            retryable=retryable,
                        )
                    content_range = response.headers.get("content-range")
                    content_length_header = response.headers.get("content-length")
                    if status_code == 206:
                        match = _CONTENT_RANGE_RE.match((content_range or "").strip())
                        range_start = int(match.group(1)) if match else None
                        if part_size > 0 and range_start == part_size:
                            mode = "ab"
                            offset = part_size
                            effective_resume_from = part_size
                            total_bytes = _parse_content_total(content_range)
                        elif part_size == 0 and (range_start in (0, None)):
                            mode = "wb"
                            offset = 0
                            total_bytes = _parse_content_total(content_range)
                        else:
                            part_path.unlink(missing_ok=True)
                            raise AgentError(
                                "Server returned an unexpected Content-Range; restarting download.",
                                retryable=True,
                            )
                    else:
                        # Fresh full response (server ignored Range or no range was sent).
                        mode = "wb"
                        offset = 0
                        effective_resume_from = 0
                        total_bytes = None
                    if total_bytes is None and content_length_header:
                        try:
                            content_length = int(content_length_header)
                        except ValueError:
                            content_length = 0
                        if content_length > 0:
                            total_bytes = offset + content_length
                    if total_bytes is not None and total_bytes > self.settings.download_max_bytes:
                        raise PermanentAgentError(
                            f"Episode audio is {total_bytes} bytes, above the configured "
                            f"limit of {self.settings.download_max_bytes} bytes."
                        )
                    content_type = response.headers.get("content-type")
                    final_url = str(response.url)
                    etag = response.headers.get("etag") or etag
                    last_modified = response.headers.get("last-modified") or last_modified
                    download_state.update(
                        {
                            "status": "in_progress",
                            "bytes_downloaded": offset,
                            "total_bytes": total_bytes,
                            "etag": etag,
                            "last_modified": last_modified,
                            "content_type": content_type,
                            "final_url": final_url,
                            "resumed_from_bytes": effective_resume_from,
                        }
                    )
                    metadata["download"] = download_state
                    self._write_metadata(podcast_id, metadata, now_iso=to_iso(utc_now()))

                    bytes_written = offset
                    with part_path.open(mode) as handle:
                        async for chunk in response.aiter_bytes(
                            chunk_size=self.settings.download_chunk_bytes
                        ):
                            if not chunk:
                                continue
                            handle.write(chunk)
                            bytes_written += len(chunk)
                            if bytes_written > self.settings.download_max_bytes:
                                raise PermanentAgentError(
                                    "Download exceeded the configured byte limit."
                                )
                        handle.flush()
                        os.fsync(handle.fileno())
                    final_size = part_path.stat().st_size
        except PermanentAgentError as exc:
            download_state.update(
                {
                    "status": "failed",
                    "bytes_downloaded": part_path.stat().st_size if part_path.is_file() else 0,
                    "error": str(exc)[:500],
                    "failed_at": to_iso(utc_now()),
                }
            )
            metadata["download"] = download_state
            self._write_metadata(podcast_id, metadata)
            raise
        except AgentError as exc:
            download_state.update(
                {
                    "status": "failed",
                    "bytes_downloaded": part_path.stat().st_size if part_path.is_file() else 0,
                    "error": str(exc)[:500],
                    "failed_at": to_iso(utc_now()),
                }
            )
            metadata["download"] = download_state
            self._write_metadata(podcast_id, metadata)
            raise
        except httpx.HTTPError as exc:
            message = f"Network error while downloading {media_url}: {exc}"
            download_state.update(
                {
                    "status": "failed",
                    "bytes_downloaded": part_path.stat().st_size if part_path.is_file() else 0,
                    "error": message[:500],
                    "failed_at": to_iso(utc_now()),
                }
            )
            metadata["download"] = download_state
            self._write_metadata(podcast_id, metadata)
            raise AgentError(message, retryable=True) from exc
        except OSError as exc:
            message = f"Filesystem error while downloading episode {podcast_id}: {exc}"
            download_state.update(
                {
                    "status": "failed",
                    "bytes_downloaded": part_path.stat().st_size if part_path.is_file() else 0,
                    "error": message[:500],
                    "failed_at": to_iso(utc_now()),
                }
            )
            metadata["download"] = download_state
            self._write_metadata(podcast_id, metadata)
            raise AgentError(message, retryable=True) from exc

        if total_bytes is not None and final_size != total_bytes:
            message = (
                f"Incomplete download after attempt {attempts}: got {final_size} of "
                f"{total_bytes} bytes; partial file kept for resume."
            )
            download_state.update(
                {
                    "status": "incomplete",
                    "bytes_downloaded": final_size,
                    "error": message,
                    "failed_at": to_iso(utc_now()),
                }
            )
            metadata["download"] = download_state
            self._write_metadata(podcast_id, metadata)
            raise AgentError(message, retryable=True)
        if final_size <= 0:
            message = "Download produced an empty file."
            part_path.unlink(missing_ok=True)
            download_state.update(
                {"status": "failed", "bytes_downloaded": 0, "error": message}
            )
            metadata["download"] = download_state
            self._write_metadata(podcast_id, metadata)
            raise AgentError(message, retryable=True)

        # 4. Content identity: SHA-256 dedupe.
        sha256 = await asyncio.to_thread(_sha256_file, part_path)
        with self.database.connection() as conn:
            owner = conn.execute(
                """
                SELECT id, local_audio_path, content_sha256
                FROM podcasts
                WHERE content_sha256 = ? AND id <> ?
                LIMIT 1
                """,
                (sha256, podcast_id),
            ).fetchone()
        if owner is not None:
            part_path.unlink(missing_ok=True)
            return self._mark_duplicate(
                podcast_id,
                duplicate_of=int(owner["id"]),
                reason="content_sha256",
                sha256=sha256,
                metadata=metadata,
                bytes_total=final_size,
            )

        probed_duration_ms = await _ffprobe_duration_ms(self.settings, part_path)
        extension = _choose_extension(content_type, final_url or media_url)
        final_path = self.settings.downloads_dir / f"{sha256}{extension}"
        os.replace(part_path, final_path)
        stored_path = self.settings.display_path(final_path)
        download_state.update(
            {
                "status": "completed",
                "bytes_downloaded": final_size,
                "total_bytes": final_size,
                "content_sha256": sha256,
                "local_audio_path": stored_path,
                "completed_at": to_iso(utc_now()),
                "resumed_from_bytes": effective_resume_from,
                "attempts": attempts,
            }
        )
        download_state.pop("error", None)
        metadata["download"] = download_state
        metadata_json = _json_dumps(metadata)

        duration_ms = probed_duration_ms or (
            int(row["duration_ms"]) if row["duration_ms"] else None
        )
        try:
            with self.database.connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        UPDATE podcasts
                        SET local_audio_path = ?,
                            content_sha256 = ?,
                            duration_ms = COALESCE(?, duration_ms),
                            downloaded_at = ?,
                            status = 'downloaded',
                            metadata_json = ?,
                            updated_at = ?
                        WHERE id = ? AND content_sha256 IS NULL
                        """,
                        (
                            stored_path,
                            sha256,
                            duration_ms,
                            to_iso(utc_now()),
                            metadata_json,
                            to_iso(utc_now()),
                            podcast_id,
                        ),
                    )
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
        except sqlite3.IntegrityError:
            # A concurrent worker ingested the same bytes first.
            with self.database.connection() as conn:
                owner = conn.execute(
                    "SELECT id FROM podcasts WHERE content_sha256 = ? AND id <> ? LIMIT 1",
                    (sha256, podcast_id),
                ).fetchone()
            if owner is None:
                raise
            return self._mark_duplicate(
                podcast_id,
                duplicate_of=int(owner["id"]),
                reason="content_sha256",
                sha256=sha256,
                metadata=metadata,
                bytes_total=final_size,
            )

        return IngestResult(
            podcast_id=podcast_id,
            status="downloaded",
            local_audio_path=stored_path,
            content_sha256=sha256,
            bytes_total=final_size,
            resumed_from_bytes=effective_resume_from,
            duration_ms=duration_ms,
            download_attempts=attempts,
        )
