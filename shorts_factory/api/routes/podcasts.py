"""API routes exposing episodes and their stored transcripts."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi import status as http_status

from shorts_factory.api.schemas import (
    LicenseInfo,
    PodcastDetail,
    PodcastsResponse,
    PodcastSummary,
    TranscriptResponse,
    TranscriptSegmentInfo,
    TranscriptWordInfo,
)
from shorts_factory.database import Database

router = APIRouter(tags=["podcasts"])

_PODCAST_SELECT = """
SELECT p.*,
       s.name AS source_name,
       t.id AS transcript_id,
       t.status AS transcript_status,
       t.segment_count AS transcript_segment_count,
       t.word_count AS transcript_word_count
FROM podcasts p
JOIN sources s ON s.id = p.source_id
LEFT JOIN transcripts t ON t.podcast_id = p.id
"""


def _load_json_object(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _podcast_summary(row: sqlite3.Row) -> PodcastSummary:
    return PodcastSummary(
        id=int(row["id"]),
        source_id=int(row["source_id"]),
        source_name=row["source_name"],
        title=row["title"],
        external_id=row["external_id"],
        webpage_url=row["webpage_url"],
        media_url=row["media_url"],
        duration_ms=row["duration_ms"],
        published_at=row["published_at"],
        language=row["language"],
        status=row["status"],
        content_sha256=row["content_sha256"],
        local_audio_path=row["local_audio_path"],
        downloaded_at=row["downloaded_at"],
        transcript_id=(
            int(row["transcript_id"]) if row["transcript_id"] is not None else None
        ),
        transcript_status=row["transcript_status"],
        transcript_segment_count=(
            int(row["transcript_segment_count"])
            if row["transcript_segment_count"] is not None
            else None
        ),
        transcript_word_count=(
            int(row["transcript_word_count"])
            if row["transcript_word_count"] is not None
            else None
        ),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


@router.get(
    "/podcasts",
    response_model=PodcastsResponse,
    summary="Discovered podcast episodes and their processing status",
)
def list_podcasts(
    request: Request,
    source_id: int | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=500),
) -> PodcastsResponse:
    database: Database = request.app.state.database
    clauses: list[str] = []
    params: list[Any] = []
    if source_id is not None:
        clauses.append("p.source_id = ?")
        params.append(source_id)
    if status_filter is not None:
        clauses.append("p.status = ?")
        params.append(status_filter)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with database.connection() as conn:
        rows = conn.execute(
            f"{_PODCAST_SELECT} {where} ORDER BY p.id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
    podcasts = [_podcast_summary(row) for row in rows]
    return PodcastsResponse(count=len(podcasts), podcasts=podcasts)


@router.get(
    "/podcasts/{podcast_id}",
    response_model=PodcastDetail,
    summary="Episode detail including processing metadata",
)
def get_podcast(podcast_id: int, request: Request) -> PodcastDetail:
    database: Database = request.app.state.database
    with database.connection() as conn:
        row = conn.execute(f"{_PODCAST_SELECT} WHERE p.id = ?", (podcast_id,)).fetchone()
    if row is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Podcast {podcast_id} was not found.",
        )
    summary = _podcast_summary(row)
    return PodcastDetail(
        **summary.model_dump(),
        description=row["description"],
        thumbnail_url=row["thumbnail_url"],
        metadata=_load_json_object(row["metadata_json"]),
    )


@router.get(
    "/podcasts/{podcast_id}/transcript",
    response_model=TranscriptResponse,
    summary="Stored transcript with segments and word-level timestamps",
)
def get_transcript(podcast_id: int, request: Request) -> TranscriptResponse:
    database: Database = request.app.state.database
    with database.connection() as conn:
        podcast = conn.execute(
            """
            SELECT p.id, p.title, p.source_id, p.webpage_url,
                   s.name AS source_name, s.url AS source_url, s.license_id,
                   l.name AS license_name, l.spdx_id AS license_spdx_id,
                   l.license_type AS license_license_type, l.url AS license_url,
                   l.commercial_use_allowed AS license_commercial_use_allowed,
                   l.derivatives_allowed AS license_derivatives_allowed,
                   l.attribution_required AS license_attribution_required,
                   l.share_alike_required AS license_share_alike_required,
                   l.notes AS license_notes
            FROM podcasts p
            JOIN sources s ON s.id = p.source_id
            LEFT JOIN licenses l ON l.id = s.license_id
            WHERE p.id = ?
            """,
            (podcast_id,),
        ).fetchone()
        if podcast is None:
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail=f"Podcast {podcast_id} was not found.",
            )
        transcript = conn.execute(
            "SELECT * FROM transcripts WHERE podcast_id = ?", (podcast_id,)
        ).fetchone()
        if transcript is None:
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail=f"No transcript has been stored for podcast {podcast_id}.",
            )
        segment_rows = conn.execute(
            """
            SELECT * FROM transcript_segments
            WHERE transcript_id = ?
            ORDER BY segment_index ASC
            """,
            (transcript["id"],),
        ).fetchall()
        word_rows = conn.execute(
            """
            SELECT w.*, ts.id AS segment_row_id
            FROM transcript_words w
            JOIN transcript_segments ts ON ts.id = w.segment_id
            WHERE ts.transcript_id = ?
            ORDER BY ts.segment_index ASC, w.word_index ASC
            """,
            (transcript["id"],),
        ).fetchall()

    words_by_segment: dict[int, list[TranscriptWordInfo]] = defaultdict(list)
    for word in word_rows:
        words_by_segment[int(word["segment_row_id"])].append(
            TranscriptWordInfo(
                word_index=int(word["word_index"]),
                start_ms=int(word["start_ms"]),
                end_ms=int(word["end_ms"]),
                word=word["word"],
                probability=word["probability"],
            )
        )
    segments = [
        TranscriptSegmentInfo(
            segment_index=int(segment["segment_index"]),
            start_ms=int(segment["start_ms"]),
            end_ms=int(segment["end_ms"]),
            text=segment["text"],
            avg_logprob=segment["avg_logprob"],
            no_speech_prob=segment["no_speech_prob"],
            words=words_by_segment[int(segment["id"])],
        )
        for segment in segment_rows
    ]

    license_info: LicenseInfo | None = None
    if podcast["license_id"] is not None and podcast["license_name"] is not None:
        license_info = LicenseInfo(
            id=int(podcast["license_id"]),
            name=podcast["license_name"],
            spdx_id=podcast["license_spdx_id"],
            license_type=podcast["license_license_type"],
            url=podcast["license_url"],
            commercial_use_allowed=bool(podcast["license_commercial_use_allowed"]),
            derivatives_allowed=bool(podcast["license_derivatives_allowed"]),
            attribution_required=bool(podcast["license_attribution_required"]),
            share_alike_required=bool(podcast["license_share_alike_required"]),
            notes=podcast["license_notes"],
        )

    return TranscriptResponse(
        podcast_id=int(podcast["id"]),
        podcast_title=podcast["title"],
        source_id=int(podcast["source_id"]),
        source_name=podcast["source_name"],
        source_url=podcast["source_url"],
        license=license_info,
        transcript_id=int(transcript["id"]),
        status=transcript["status"],
        model=transcript["model"],
        language=transcript["language"],
        language_probability=transcript["language_probability"],
        duration_ms=transcript["duration_ms"],
        segment_count=int(transcript["segment_count"]),
        word_count=int(transcript["word_count"]),
        started_at=transcript["started_at"],
        completed_at=transcript["completed_at"],
        error=transcript["error"],
        metrics=_load_json_object(transcript["metrics_json"]),
        segments=segments,
    )
