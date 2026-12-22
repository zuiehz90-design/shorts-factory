from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from shorts_factory.agents.base import AgentError
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.ingestion import EpisodeIngestor, normalize_media_url


class _AudioServer:
    """Tiny local HTTP server with Range support and optional mid-stream drop."""

    def __init__(
        self,
        payload: bytes,
        *,
        drop_first_after: int | None = None,
        support_range: bool = True,
    ) -> None:
        self.payload = payload
        self.drop_first_after = drop_first_after
        self.support_range = support_range
        self.requests: list[dict[str, str | None]] = []
        self.drop_done = False
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802 - stdlib naming
                path = urlsplit(self.path).path
                outer.requests.append(
                    {
                        "path": path,
                        "range": self.headers.get("Range"),
                        "if_range": self.headers.get("If-Range"),
                    }
                )
                if path not in ("/audio.mp3", "/copy.mp3"):
                    self.send_error(404)
                    return
                etag = '"test-etag-1"'
                status = 200
                start = 0
                range_header = self.headers.get("Range")
                if range_header and outer.support_range:
                    match = re.fullmatch(r"bytes=(\d+)-", range_header.strip())
                    if match:
                        start = int(match.group(1))
                        if start >= len(outer.payload):
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{len(outer.payload)}")
                            self.send_header("Content-Length", "0")
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.close_connection = True
                            return
                        if_range = self.headers.get("If-Range")
                        if if_range and if_range != etag:
                            start = 0
                            status = 200
                        else:
                            status = 206
                body = outer.payload[start:]
                self.send_response(status)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", etag)
                self.send_header("Connection", "close")
                if status == 206:
                    self.send_header(
                        "Content-Range",
                        f"bytes {start}-{len(outer.payload) - 1}/{len(outer.payload)}",
                    )
                self.end_headers()
                self.close_connection = True
                if outer.drop_first_after is not None and not outer.drop_done and start == 0:
                    outer.drop_done = True
                    self.wfile.write(body[: outer.drop_first_after])
                    self.wfile.flush()
                    return
                self.wfile.write(body)
                self.wfile.flush()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="sf-test-audio-server",
            daemon=True,
        )
        self._thread.start()
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


@pytest.fixture
def audio_server_factory() -> Iterator[Any]:
    servers: list[_AudioServer] = []

    def factory(payload: bytes, **kwargs: Any) -> _AudioServer:
        server = _AudioServer(payload, **kwargs)
        servers.append(server)
        return server

    yield factory
    for server in servers:
        server.close()


def _insert_source(conn: sqlite3.Connection) -> int:
    cursor = conn.execute(
        """
        INSERT INTO sources (
            name, platform, url, language, rights_status, active
        )
        VALUES ('Test Source', 'rss', 'https://example.com/feed.xml', 'en', 'verified', 1)
        """
    )
    assert cursor.lastrowid is not None
    return int(cursor.lastrowid)


def _insert_podcast(
    conn: sqlite3.Connection,
    source_id: int,
    *,
    external_id: str,
    media_url: str,
    duration_ms: int = 300_000,
) -> int:
    cursor = conn.execute(
        """
        INSERT INTO podcasts (
            source_id, external_id, title, webpage_url, media_url, duration_ms,
            language, status
        )
        VALUES (?, ?, ?, ?, ?, ?, 'en', 'approved')
        """,
        (
            source_id,
            external_id,
            f"Episode {external_id}",
            f"https://example.com/episodes/{external_id}",
            media_url,
            duration_ms,
        ),
    )
    assert cursor.lastrowid is not None
    return int(cursor.lastrowid)


def test_normalize_media_url_strips_fragment_and_tracking_params() -> None:
    assert normalize_media_url(
        "HTTPS://Example.COM/audio.mp3?utm_source=x&b=2&a=1&fbclid=abc#frag"
    ) == "https://example.com/audio.mp3?a=1&b=2"


@pytest.mark.asyncio
async def test_ingestion_deduplicates_by_url_and_content_hash_and_is_idempotent(
    database: Database,
    settings: Settings,
    audio_server_factory: Any,
) -> None:
    payload = bytes((index * 37 + 11) % 256 for index in range(60_000))
    payload_sha = hashlib.sha256(payload).hexdigest()
    server = audio_server_factory(payload)
    test_settings = settings.model_copy(
        update={"download_chunk_bytes": 4096, "download_timeout_seconds": 5.0}
    )
    with database.connection() as conn:
        source_id = _insert_source(conn)
        first_id = _insert_podcast(
            conn, source_id, external_id="episode-a", media_url=f"{server.base_url}/audio.mp3"
        )
        url_duplicate_id = _insert_podcast(
            conn,
            source_id,
            external_id="episode-b",
            media_url=f"{server.base_url}/audio.mp3?utm_source=test",
        )
        content_duplicate_id = _insert_podcast(
            conn,
            source_id,
            external_id="episode-c",
            media_url=f"{server.base_url}/copy.mp3",
        )

    ingestor = EpisodeIngestor(database, test_settings)

    first = await ingestor.ingest(first_id)
    assert first.status == "downloaded"
    assert first.content_sha256 == payload_sha
    assert first.bytes_total == len(payload)
    assert first.resumed_from_bytes == 0
    assert first.local_audio_path is not None
    final_path = Path(first.local_audio_path)
    assert final_path.is_file()
    assert final_path.read_bytes() == payload
    assert len(server.requests) == 1

    # Re-ingesting the same podcast row is a no-op with no additional network request.
    repeated = await ingestor.ingest(first_id)
    assert repeated.status == "already_downloaded"
    assert repeated.content_sha256 == payload_sha
    assert len(server.requests) == 1

    # A second episode row with the same enclosure URL is rejected before download.
    duplicate_by_url = await ingestor.ingest(url_duplicate_id)
    assert duplicate_by_url.status == "duplicate"
    assert duplicate_by_url.duplicate_of_podcast_id == first_id
    assert duplicate_by_url.duplicate_reason == "normalized_media_url"
    assert len(server.requests) == 1

    # A different URL serving identical bytes is rejected after hashing.
    duplicate_by_content = await ingestor.ingest(content_duplicate_id)
    assert duplicate_by_content.status == "duplicate"
    assert duplicate_by_content.duplicate_of_podcast_id == first_id
    assert duplicate_by_content.duplicate_reason == "content_sha256"
    assert duplicate_by_content.bytes_total == len(payload)
    assert len(server.requests) == 2

    with database.connection() as conn:
        first_row = conn.execute("SELECT * FROM podcasts WHERE id = ?", (first_id,)).fetchone()
        duplicate_row = conn.execute(
            "SELECT * FROM podcasts WHERE id = ?", (url_duplicate_id,)
        ).fetchone()
        content_row = conn.execute(
            "SELECT * FROM podcasts WHERE id = ?", (content_duplicate_id,)
        ).fetchone()
        rows_with_hash = conn.execute(
            "SELECT COUNT(*) AS n FROM podcasts WHERE content_sha256 = ?", (payload_sha,)
        ).fetchone()
    assert first_row["status"] == "downloaded"
    assert first_row["content_sha256"] == payload_sha
    assert first_row["local_audio_path"] == first.local_audio_path
    assert duplicate_row["status"] == "rejected"
    assert duplicate_row["content_sha256"] is None
    assert duplicate_row["local_audio_path"] is None
    assert content_row["status"] == "rejected"
    assert content_row["content_sha256"] is None
    assert content_row["local_audio_path"] is None
    assert rows_with_hash["n"] == 1
    duplicate_meta = _metadata(duplicate_row["metadata_json"])
    assert duplicate_meta["duplicate"]["duplicate_of_podcast_id"] == first_id
    assert duplicate_meta["duplicate"]["reason"] == "normalized_media_url"

    stored_files = sorted(
        path for path in test_settings.downloads_dir.iterdir() if path.is_file()
    )
    assert stored_files == [final_path]
    assert not any(path.name.endswith(".part") for path in stored_files)


@pytest.mark.asyncio
async def test_interrupted_download_resumes_with_range_and_if_range(
    database: Database,
    settings: Settings,
    audio_server_factory: Any,
) -> None:
    payload = bytes((index * 13 + 5) % 256 for index in range(80_000))
    payload_sha = hashlib.sha256(payload).hexdigest()
    drop_after = 24_000
    server = audio_server_factory(payload, drop_first_after=drop_after)
    test_settings = settings.model_copy(
        update={"download_chunk_bytes": 4096, "download_timeout_seconds": 5.0}
    )
    with database.connection() as conn:
        source_id = _insert_source(conn)
        podcast_id = _insert_podcast(
            conn, source_id, external_id="episode-resume", media_url=f"{server.base_url}/audio.mp3"
        )

    ingestor = EpisodeIngestor(database, test_settings)
    with pytest.raises(AgentError) as exc_info:
        await ingestor.ingest(podcast_id)
    assert exc_info.value.retryable is True

    part_path = test_settings.downloads_dir / f"episode-{podcast_id}.part"
    assert part_path.is_file()
    partial_size = part_path.stat().st_size
    assert 0 < partial_size < len(payload)
    assert len(server.requests) == 1
    assert server.requests[0]["range"] is None

    with database.connection() as conn:
        row = conn.execute("SELECT * FROM podcasts WHERE id = ?", (podcast_id,)).fetchone()
    assert row["status"] == "approved"
    assert row["local_audio_path"] is None
    metadata = _metadata(row["metadata_json"])
    assert metadata["download"]["status"] in ("failed", "incomplete")
    assert metadata["download"]["bytes_downloaded"] == partial_size

    resumed = await ingestor.ingest(podcast_id)
    assert resumed.status == "downloaded"
    assert resumed.content_sha256 == payload_sha
    assert resumed.bytes_total == len(payload)
    assert resumed.resumed_from_bytes == partial_size
    assert resumed.download_attempts == 2
    assert len(server.requests) == 2
    assert server.requests[1]["range"] == f"bytes={partial_size}-"
    assert server.requests[1]["if_range"] == '"test-etag-1"'
    assert not part_path.exists()
    assert resumed.local_audio_path is not None
    assert Path(resumed.local_audio_path).read_bytes() == payload
    with database.connection() as conn:
        row = conn.execute("SELECT * FROM podcasts WHERE id = ?", (podcast_id,)).fetchone()
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM podcasts WHERE content_sha256 = ?", (payload_sha,)
        ).fetchone()
    assert row["status"] == "downloaded"
    assert row["duration_ms"] == 300_000  # ffprobe failed on synthetic bytes; feed duration kept
    assert count["n"] == 1


def _metadata(raw: str | None) -> dict[str, Any]:
    import json

    assert raw
    parsed = json.loads(raw)
    assert isinstance(parsed, dict)
    return parsed
