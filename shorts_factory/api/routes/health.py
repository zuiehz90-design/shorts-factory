"""Health endpoint: database status plus live runtime capability checks."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request, Response, status

from shorts_factory import __version__
from shorts_factory.api.schemas import AgentsSummary, DatabaseInfo, HealthResponse
from shorts_factory.capabilities import probe_system, run_capability_probe
from shorts_factory.clock import to_iso, utc_now
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.orchestrator.core import Orchestrator
from shorts_factory.pipeline.stages import PIPELINE_STAGES

router = APIRouter(tags=["system"])


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="API, database and runtime readiness",
)
async def health(request: Request, response: Response) -> HealthResponse:
    settings: Settings = request.app.state.settings
    database: Database = request.app.state.database
    orchestrator: Orchestrator = request.app.state.orchestrator

    db_status, capabilities, system = await asyncio.gather(
        asyncio.to_thread(database.health),
        run_capability_probe(settings),
        asyncio.to_thread(probe_system),
    )

    database_info = DatabaseInfo(
        connected=db_status.connected,
        schema_version=db_status.schema_version,
        expected_schema_version=db_status.expected_schema_version,
        error=db_status.error,
    )
    if db_status.connected and db_status.schema_version != db_status.expected_schema_version:
        database_info.error = (
            f"Database schema is at version {db_status.schema_version}; "
            f"expected {db_status.expected_schema_version}."
        )

    healthy = db_status.ok
    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    registered = [info.name for info in orchestrator.registered_agents()]
    return HealthResponse(
        status="ok" if healthy else "error",
        service=settings.service_name,
        version=__version__,
        environment=settings.environment,
        timestamp=to_iso(utc_now()),
        database=database_info,
        system=system,
        capabilities=capabilities,
        agents=AgentsSummary(
            registered_count=len(registered),
            planned_count=len(PIPELINE_STAGES),
            registered=registered,
        ),
    )
