"""API routes exposing vertical Short renders, QC reports and media downloads."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import FileResponse

from shorts_factory.api.routes.clips import render_from_row
from shorts_factory.api.schemas import RenderDetail, RendersResponse
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.ingestion import resolve_stored_path

router = APIRouter(tags=["renders"])

_RENDER_DETAIL_SELECT = """
SELECT r.*, c.title AS clip_title, c.status AS clip_status,
       c.podcast_id AS podcast_id, p.title AS podcast_title
FROM renders r
JOIN clips c ON c.id = r.clip_id
JOIN podcasts p ON p.id = c.podcast_id
"""


def _get_render_row(database: Database, render_id: int) -> Any:
    with database.connection() as conn:
        return conn.execute(
            f"{_RENDER_DETAIL_SELECT} WHERE r.id = ?", (render_id,)
        ).fetchone()


@router.get(
    "/renders",
    response_model=RendersResponse,
    summary="Rendered vertical Shorts with measured QC status and metrics",
)
def list_renders(
    request: Request,
    clip_id: int | None = Query(default=None, ge=1),
    qc_status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
) -> RendersResponse:
    database: Database = request.app.state.database
    clauses: list[str] = []
    params: list[Any] = []
    if clip_id is not None:
        clauses.append("r.clip_id = ?")
        params.append(clip_id)
    if qc_status is not None:
        clauses.append("r.qc_status = ?")
        params.append(qc_status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with database.connection() as conn:
        rows = conn.execute(
            f"{_RENDER_DETAIL_SELECT} {where} ORDER BY r.id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
    renders = [render_from_row(row) for row in rows]
    return RendersResponse(count=len(renders), renders=renders)


@router.get(
    "/clips/{clip_id}/renders",
    response_model=RendersResponse,
    summary="All render versions for one clip",
)
def list_clip_renders(clip_id: int, request: Request) -> RendersResponse:
    database: Database = request.app.state.database
    with database.connection() as conn:
        clip = conn.execute("SELECT id FROM clips WHERE id = ?", (clip_id,)).fetchone()
        if clip is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Clip {clip_id} was not found.",
            )
        rows = conn.execute(
            f"{_RENDER_DETAIL_SELECT} WHERE r.clip_id = ? ORDER BY r.version DESC",
            (clip_id,),
        ).fetchall()
    return RendersResponse(
        count=len(rows), renders=[render_from_row(row) for row in rows]
    )


@router.get(
    "/renders/{render_id}",
    response_model=RenderDetail,
    summary="One render with edit plan, measured metrics and QC report",
)
def get_render(render_id: int, request: Request) -> RenderDetail:
    database: Database = request.app.state.database
    row = _get_render_row(database, render_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Render {render_id} was not found.",
        )
    info = render_from_row(row)
    return RenderDetail(
        **info.model_dump(),
        clip_title=row["clip_title"],
        podcast_id=int(row["podcast_id"]),
        podcast_title=row["podcast_title"],
        clip_status=row["clip_status"],
    )


def _stored_media_path(
    request: Request, render_id: int, *, column: str, directory_name: str
) -> tuple[Settings, Any, Any]:
    database: Database = request.app.state.database
    settings: Settings = request.app.state.settings
    row = _get_render_row(database, render_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Render {render_id} was not found.",
        )
    stored = row[column]
    if not stored:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Render {render_id} has no {directory_name}.",
        )
    path = resolve_stored_path(settings, stored)
    if not path.is_file() or path.stat().st_size <= 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Render {render_id} {directory_name} file is missing.",
        )
    base_dir = getattr(settings, f"{directory_name}_dir").resolve()
    try:
        path.resolve().relative_to(base_dir)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Render {render_id} {directory_name} path is outside storage.",
        ) from exc
    return settings, row, path


@router.get(
    "/renders/{render_id}/file",
    summary="Download the rendered MP4 file",
)
def download_render_file(render_id: int, request: Request) -> FileResponse:
    _, _, path = _stored_media_path(
        request, render_id, column="output_path", directory_name="renders"
    )
    return FileResponse(
        path,
        media_type="video/mp4",
        filename=path.name,
        headers={"Cache-Control": "no-store"},
    )


@router.get(
    "/renders/{render_id}/thumbnail",
    summary="Download the extracted render thumbnail JPEG",
)
def download_render_thumbnail(render_id: int, request: Request) -> FileResponse:
    _, _, path = _stored_media_path(
        request, render_id, column="thumbnail_path", directory_name="thumbnails"
    )
    return FileResponse(
        path,
        media_type="image/jpeg",
        filename=path.name,
        headers={"Cache-Control": "no-store"},
    )
