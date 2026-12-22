"""FastAPI application factory and ASGI entrypoint."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from shorts_factory import __version__
from shorts_factory.agents.analytics import AnalyticsAgent
from shorts_factory.agents.clip_detector import ClipDetectorAgent
from shorts_factory.agents.editor import EditorAgent
from shorts_factory.agents.ingestor import IngestorAgent
from shorts_factory.agents.publisher import PublisherAgent
from shorts_factory.agents.quality_gate import QualityGateAgent
from shorts_factory.agents.researcher import ResearcherAgent
from shorts_factory.agents.rights_gate import RightsGateAgent
from shorts_factory.agents.seo import SeoAgent
from shorts_factory.agents.transcriber import TranscriberAgent
from shorts_factory.api.routes import (
    agents,
    analytics,
    clips,
    health,
    podcasts,
    publications,
    renders,
    scheduler,
    sources,
    tasks,
    youtube,
)
from shorts_factory.config import PROJECT_ROOT, Settings, get_settings
from shorts_factory.database import Database
from shorts_factory.orchestrator.core import Orchestrator
from shorts_factory.scheduler import AutomationScheduler

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        settings.ensure_directories()
        database = Database(settings.database_path)
        schema_version = await asyncio.to_thread(database.migrate)
        orchestrator = Orchestrator(database, settings)
        orchestrator.register(ResearcherAgent(database, settings))
        orchestrator.register(RightsGateAgent(database, settings))
        orchestrator.register(IngestorAgent(database, settings))
        orchestrator.register(TranscriberAgent(database, settings))
        orchestrator.register(ClipDetectorAgent(database, settings))
        orchestrator.register(EditorAgent(database, settings))
        orchestrator.register(QualityGateAgent(database, settings))
        orchestrator.register(SeoAgent(database, settings))
        orchestrator.register(PublisherAgent(database, settings))
        orchestrator.register(AnalyticsAgent(database, settings))
        recovered = await asyncio.to_thread(orchestrator.recover_interrupted_tasks)
        automation = AutomationScheduler(orchestrator, settings)
        await asyncio.to_thread(automation.ensure_default_jobs)
        if (
            settings.worker_enabled
            and settings.scheduler_jobs_enabled
            and settings.environment != "test"
        ):
            await asyncio.to_thread(automation.start)
        app.state.database = database
        app.state.orchestrator = orchestrator
        app.state.scheduler = automation
        logger.info(
            "%s %s started: db=%s schema=v%s recovered_tasks=%s scheduler=%s",
            settings.service_name,
            __version__,
            settings.display_path(database.path),
            schema_version,
            recovered,
            "running" if automation.running else "stopped",
        )
        try:
            yield
        finally:
            await asyncio.to_thread(automation.stop)

    app = FastAPI(
        title="Shorts Factory API",
        version=__version__,
        description=(
            "Local API for the Shorts Factory pipeline. Exposes live runtime health, "
            "the agent registry, discovered sources, rights checks, episodes, transcripts "
            "and durable task results."
        ),
        lifespan=lifespan,
    )
    app.state.settings = settings

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    api = APIRouter(prefix="/api")
    api.include_router(health.router)
    api.include_router(agents.router)
    api.include_router(sources.router)
    api.include_router(podcasts.router)
    api.include_router(clips.router)
    api.include_router(renders.router)
    api.include_router(publications.router)
    api.include_router(analytics.router)
    api.include_router(youtube.router)
    api.include_router(scheduler.router)
    api.include_router(tasks.router)
    app.include_router(api)

    dashboard_dist = PROJECT_ROOT / "dashboard" / "dist"
    if (dashboard_dist / "index.html").is_file():
        app.mount("/app", StaticFiles(directory=dashboard_dist, html=True), name="dashboard")

        @app.get("/", include_in_schema=False)
        async def root_redirect() -> RedirectResponse:
            return RedirectResponse(url="/app/")
    else:

        @app.get("/", include_in_schema=False)
        async def root_info() -> dict[str, object]:
            return {
                "service": settings.service_name,
                "version": __version__,
                "docs": "/docs",
                "health": "/api/health",
                "dashboard_built": False,
            }

    return app


app = create_app()
