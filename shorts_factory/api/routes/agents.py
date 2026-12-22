"""Agent registry and pipeline stage catalog endpoint."""

from __future__ import annotations

from fastapi import APIRouter, Request

from shorts_factory.api.schemas import AgentsResponse, StageInfo
from shorts_factory.orchestrator.core import Orchestrator
from shorts_factory.pipeline.stages import PIPELINE_STAGES

router = APIRouter(tags=["agents"])


@router.get(
    "/agents",
    response_model=AgentsResponse,
    summary="Registered agents and planned pipeline stages",
)
def list_agents(request: Request) -> AgentsResponse:
    orchestrator: Orchestrator = request.app.state.orchestrator
    registered = list(orchestrator.registered_agents())
    registered_names = {info.name for info in registered}
    stages = [
        StageInfo(
            order=stage.order,
            key=stage.key,
            title=stage.title,
            agent_name=stage.agent_name,
            description=stage.description,
            depends_on=list(stage.depends_on),
            registered=stage.agent_name in registered_names,
        )
        for stage in PIPELINE_STAGES
    ]
    return AgentsResponse(
        registered_count=len(registered),
        planned_count=len(PIPELINE_STAGES),
        registered=registered,
        stages=stages,
    )
