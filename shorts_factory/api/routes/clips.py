"""API routes exposing detected clips, rubric scores and their renders."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status

from shorts_factory.api.schemas import (
    ClipDetail,
    ClipInfo,
    ClipScoreInfo,
    ClipsResponse,
    RenderInfo,
)
from shorts_factory.database import Database

router = APIRouter(tags=["clips"])

_CLIP_COLUMNS = """
c.id, c.podcast_id, c.transcript_id, c.start_ms, c.end_ms, c.duration_ms,
c.text, c.hook, c.title, c.status, c.dedupe_hash, c.created_at, c.updated_at
"""


def _load_json_object(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _load_json_or_none(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def score_from_row(row: sqlite3.Row) -> ClipScoreInfo:
    return ClipScoreInfo(
        id=int(row["id"]),
        clip_id=int(row["clip_id"]),
        total_score=float(row["total_score"]),
        hook_score=float(row["hook_score"]),
        emotion_score=float(row["emotion_score"]),
        clarity_score=float(row["clarity_score"]),
        novelty_score=float(row["novelty_score"]),
        retention_score=float(row["retention_score"]),
        rationale=row["rationale"],
        model=row["model"],
        prompt_version=row["prompt_version"],
        features=_load_json_object(row["features_json"]),
        is_current=bool(row["is_current"]),
        created_at=row["created_at"],
    )


def render_from_row(row: sqlite3.Row) -> RenderInfo:
    render_id = int(row["id"])
    output_path = row["output_path"]
    thumbnail_path = row["thumbnail_path"]
    return RenderInfo(
        id=render_id,
        clip_id=int(row["clip_id"]),
        version=int(row["version"]),
        status=row["status"],
        output_path=output_path,
        thumbnail_path=thumbnail_path,
        width=int(row["width"]),
        height=int(row["height"]),
        fps=int(row["fps"]),
        duration_ms=row["duration_ms"],
        video_codec=row["video_codec"],
        audio_codec=row["audio_codec"],
        file_size_bytes=row["file_size_bytes"],
        subtitle_style=row["subtitle_style"],
        edit_plan=_load_json_object(row["edit_plan_json"]),
        qc_status=row["qc_status"],
        qc_report=_load_json_or_none(row["qc_report_json"]),
        metrics=_load_json_object(row["metrics_json"]),
        error=row["error"],
        started_at=row["started_at"],
        completed_at=row["completed_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        file_url=f"/api/renders/{render_id}/file" if output_path else None,
        thumbnail_url=f"/api/renders/{render_id}/thumbnail" if thumbnail_path else None,
    )


def _clip_info(database: Database, row: sqlite3.Row) -> ClipInfo:
    clip_id = int(row["id"])
    with database.connection() as conn:
        score_row = conn.execute(
            "SELECT * FROM clip_scores WHERE clip_id = ? AND is_current = 1",
            (clip_id,),
        ).fetchone()
        latest_render = conn.execute(
            """
            SELECT id, status, qc_status FROM renders
            WHERE clip_id = ? ORDER BY version DESC LIMIT 1
            """,
            (clip_id,),
        ).fetchone()
        render_count = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM renders WHERE clip_id = ?", (clip_id,)
            ).fetchone()["n"]
        )
    return ClipInfo(
        id=clip_id,
        podcast_id=int(row["podcast_id"]),
        transcript_id=int(row["transcript_id"]),
        start_ms=int(row["start_ms"]),
        end_ms=int(row["end_ms"]),
        duration_ms=int(row["duration_ms"]),
        text=row["text"],
        hook=row["hook"],
        title=row["title"],
        status=row["status"],
        dedupe_hash=row["dedupe_hash"],
        score=score_from_row(score_row) if score_row is not None else None,
        latest_render_id=int(latest_render["id"]) if latest_render is not None else None,
        latest_render_status=latest_render["status"] if latest_render is not None else None,
        latest_qc_status=latest_render["qc_status"] if latest_render is not None else None,
        render_count=render_count,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _list_clips(
    request: Request,
    *,
    podcast_id: int | None,
    status_filter: str | None,
    limit: int,
) -> ClipsResponse:
    database: Database = request.app.state.database
    clauses: list[str] = []
    params: list[Any] = []
    if podcast_id is not None:
        clauses.append("podcast_id = ?")
        params.append(podcast_id)
    if status_filter is not None:
        clauses.append("status = ?")
        params.append(status_filter)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with database.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT {_CLIP_COLUMNS} FROM clips c {where}
            ORDER BY c.id DESC LIMIT ?
            """,
            (*params, limit),
        ).fetchall()
    clips = [_clip_info(database, row) for row in rows]
    return ClipsResponse(count=len(clips), clips=clips)


@router.get(
    "/clips",
    response_model=ClipsResponse,
    summary="Detected clips with rubric scores and render status",
)
def list_clips(
    request: Request,
    podcast_id: int | None = Query(default=None, ge=1),
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=500),
) -> ClipsResponse:
    return _list_clips(
        request, podcast_id=podcast_id, status_filter=status_filter, limit=limit
    )


@router.get(
    "/podcasts/{podcast_id}/clips",
    response_model=ClipsResponse,
    summary="Clips detected for one podcast episode",
)
def list_podcast_clips(
    podcast_id: int,
    request: Request,
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=500),
) -> ClipsResponse:
    database: Database = request.app.state.database
    with database.connection() as conn:
        podcast = conn.execute(
            "SELECT id FROM podcasts WHERE id = ?", (podcast_id,)
        ).fetchone()
    if podcast is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Podcast {podcast_id} was not found.",
        )
    return _list_clips(
        request, podcast_id=podcast_id, status_filter=status_filter, limit=limit
    )


@router.get(
    "/clips/{clip_id}",
    response_model=ClipDetail,
    summary="One clip with rubric score, reasoning, features and renders",
)
def get_clip(clip_id: int, request: Request) -> ClipDetail:
    database: Database = request.app.state.database
    with database.connection() as conn:
        row = conn.execute(
            f"SELECT {_CLIP_COLUMNS} FROM clips c WHERE c.id = ?", (clip_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Clip {clip_id} was not found.",
            )
        render_rows = conn.execute(
            "SELECT * FROM renders WHERE clip_id = ? ORDER BY version DESC",
            (clip_id,),
        ).fetchall()
    info = _clip_info(database, row)
    return ClipDetail(
        **info.model_dump(),
        renders=[render_from_row(render_row) for render_row in render_rows],
    )
