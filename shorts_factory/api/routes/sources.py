"""API routes exposing discovered sources, license evidence and rights checks."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status

from shorts_factory.api.schemas import (
    LicenseInfo,
    RightsCheckInfo,
    RightsChecksResponse,
    SourceDetail,
    SourcesResponse,
    SourceSummary,
)
from shorts_factory.database import Database
from shorts_factory.rights import RightsGate

router = APIRouter(tags=["sources"])

_SOURCE_SELECT = """
SELECT s.*,
       l.name AS license_name,
       l.spdx_id AS license_spdx_id,
       l.license_type AS license_license_type,
       l.url AS license_url,
       l.commercial_use_allowed AS license_commercial_use_allowed,
       l.derivatives_allowed AS license_derivatives_allowed,
       l.attribution_required AS license_attribution_required,
       l.share_alike_required AS license_share_alike_required,
       l.notes AS license_notes
FROM sources s
LEFT JOIN licenses l ON l.id = s.license_id
"""


def _load_json_object(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _license_info(row: sqlite3.Row) -> LicenseInfo | None:
    if row["license_id"] is None or row["license_name"] is None:
        return None
    return LicenseInfo(
        id=int(row["license_id"]),
        name=row["license_name"],
        spdx_id=row["license_spdx_id"],
        license_type=row["license_license_type"],
        url=row["license_url"],
        commercial_use_allowed=bool(row["license_commercial_use_allowed"]),
        derivatives_allowed=bool(row["license_derivatives_allowed"]),
        attribution_required=bool(row["license_attribution_required"]),
        share_alike_required=bool(row["license_share_alike_required"]),
        notes=row["license_notes"],
    )


def _source_summary(row: sqlite3.Row) -> SourceSummary:
    return SourceSummary(
        id=int(row["id"]),
        name=row["name"],
        platform=row["platform"],
        url=row["url"],
        site_url=row["site_url"],
        external_id=row["external_id"],
        description=row["description"],
        language=row["language"],
        license=_license_info(row),
        rights_status=row["rights_status"],
        rights_evidence_url=row["rights_evidence_url"],
        rights_notes=row["rights_notes"],
        rights_verified_at=row["rights_verified_at"],
        active=bool(row["active"]),
        discovery_evidence=_load_json_object(row["discovery_evidence_json"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _check_info(check: dict[str, Any]) -> RightsCheckInfo:
    return RightsCheckInfo(**check)


@router.get(
    "/sources",
    response_model=SourcesResponse,
    summary="Discovered podcast sources with recorded license evidence",
)
def list_sources(request: Request) -> SourcesResponse:
    database: Database = request.app.state.database
    with database.connection() as conn:
        rows = conn.execute(f"{_SOURCE_SELECT} ORDER BY s.id DESC").fetchall()
    sources = [_source_summary(row) for row in rows]
    return SourcesResponse(count=len(sources), sources=sources)


@router.get(
    "/sources/{source_id}",
    response_model=SourceDetail,
    summary="Source details with license evidence and rights-check history",
)
def get_source(source_id: int, request: Request) -> SourceDetail:
    database: Database = request.app.state.database
    with database.connection() as conn:
        row = conn.execute(
            f"{_SOURCE_SELECT} WHERE s.id = ?", (source_id,)
        ).fetchone()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Source {source_id} was not found.",
        )
    summary = _source_summary(row)
    checks = [
        _check_info(check)
        for check in RightsGate(database).list_checks(source_id=source_id, limit=50)
    ]
    return SourceDetail(**summary.model_dump(), rights_checks=checks)


@router.get(
    "/rights/checks",
    response_model=RightsChecksResponse,
    summary="Audit log of rights-gate evaluations (allowed and refused)",
)
def list_rights_checks(
    request: Request,
    source_id: int | None = Query(default=None),
    podcast_id: int | None = Query(default=None),
    allowed: bool | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> RightsChecksResponse:
    database: Database = request.app.state.database
    checks = [
        _check_info(check)
        for check in RightsGate(database).list_checks(
            source_id=source_id,
            podcast_id=podcast_id,
            allowed=allowed,
            limit=limit,
        )
    ]
    return RightsChecksResponse(count=len(checks), checks=checks)
