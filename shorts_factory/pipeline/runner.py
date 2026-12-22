"""Run the research -> transcription slice through the durable orchestrator."""

from __future__ import annotations

import json
from typing import Any

from shorts_factory.agents.analytics import AnalyticsAgent
from shorts_factory.agents.base import TaskSpec
from shorts_factory.agents.clip_detector import ClipDetectorAgent
from shorts_factory.agents.editor import EditorAgent
from shorts_factory.agents.ingestor import IngestorAgent
from shorts_factory.agents.publisher import PublisherAgent
from shorts_factory.agents.quality_gate import QualityGateAgent
from shorts_factory.agents.researcher import ResearcherAgent
from shorts_factory.agents.rights_gate import RightsGateAgent
from shorts_factory.agents.seo import SeoAgent
from shorts_factory.agents.transcriber import TranscriberAgent
from shorts_factory.clock import to_iso, utc_now
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.orchestrator.core import Orchestrator
from shorts_factory.orchestrator.store import TaskRecord


def build_runtime(settings: Settings) -> tuple[Database, Orchestrator]:
    """Create directories, migrate the DB and register implemented agents."""
    settings.ensure_directories()
    database = Database(settings.database_path)
    database.migrate()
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
    return database, orchestrator


def _load_json_object(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _stored_production_outputs(
    database: Database, clip_ids: list[int]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Latest persisted render and QC summary for clips touched by a task."""
    if not clip_ids:
        return [], []
    placeholders = ",".join("?" for _ in clip_ids)
    with database.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT r.* FROM renders r
            JOIN (
                SELECT clip_id, MAX(version) AS max_version
                FROM renders
                WHERE clip_id IN ({placeholders})
                GROUP BY clip_id
            ) latest
              ON latest.clip_id = r.clip_id AND latest.max_version = r.version
            ORDER BY r.clip_id ASC
            """,
            clip_ids,
        ).fetchall()
    renders: list[dict[str, Any]] = []
    quality_reports: list[dict[str, Any]] = []
    for row in rows:
        metrics = _load_json_object(row["metrics_json"])
        renders.append(
            {
                "clip_id": int(row["clip_id"]),
                "render_id": int(row["id"]),
                "status": row["status"],
                "output_path": row["output_path"],
                "thumbnail_path": row["thumbnail_path"],
                "width": int(row["width"]),
                "height": int(row["height"]),
                "fps": int(row["fps"]),
                "duration_ms": row["duration_ms"],
                "file_size_bytes": row["file_size_bytes"],
                "metrics": metrics,
            }
        )
        report = _load_json_object(row["qc_report_json"])
        if not report:
            continue
        checks = report.get("checks") if isinstance(report.get("checks"), dict) else {}
        failed_checks = [
            name
            for name, check in checks.items()
            if isinstance(check, dict) and not check.get("passed")
        ]
        passed = bool(report.get("passed"))
        quality_reports.append(
            {
                "clip_id": int(row["clip_id"]),
                "render_id": int(row["id"]),
                "status": "passed" if passed else "failed",
                "passed": passed,
                "qc_status": report.get("qc_status"),
                "failed_checks": failed_checks,
                "reasons": report.get("reasons", []),
                "measured": report.get("measured", {}),
                "checked_at": report.get("checked_at"),
            }
        )
    return renders, quality_reports


def _task_summary(task: TaskRecord) -> dict[str, Any]:
    return {
        "id": task.id,
        "agent_name": task.agent_name,
        "status": task.status,
        "attempt": task.attempt,
        "max_attempts": task.max_attempts,
        "duration_ms": task.duration_ms,
        "error_type": task.error_type,
        "error_message": task.error_message,
        "metrics": task.metrics,
        "result": task.result,
    }


async def run_research_task(
    settings: Settings,
    payload: dict[str, Any],
    *,
    idempotency_key: str | None = None,
    max_drain_iterations: int = 50,
) -> dict[str, Any]:
    """Submit one Researcher task and drain due tasks (research -> transcriber)."""
    database, orchestrator = build_runtime(settings)
    key = idempotency_key or f"research:cli:{to_iso(utc_now())}"
    submitted, created = orchestrator.submit_task(
        TaskSpec(agent_name="researcher", idempotency_key=key, payload=payload)
    )
    executed_ids: list[int] = []
    if submitted.status in ("queued", "retrying"):
        executed = await orchestrator.run_task(submitted.id)
        executed_ids.append(executed.id)

    for _ in range(max_drain_iterations):
        due_ids = orchestrator.store.list_due_task_ids(now=utc_now(), limit=5)
        if not due_ids:
            break
        records = await orchestrator.run_due_tasks(limit=5)
        newly_run = [record.id for record in records if record.id not in executed_ids]
        executed_ids.extend(newly_run)
        if not newly_run:
            break

    research_task = orchestrator.get_task(submitted.id)
    assert research_task is not None
    tasks: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for task_id in executed_ids:
        if task_id in seen_ids:
            continue
        seen_ids.add(task_id)
        record = orchestrator.get_task(task_id)
        if record is not None:
            tasks.append(_task_summary(record))

    transcripts: list[dict[str, Any]] = []
    for item in tasks:
        if item["agent_name"] != "transcriber" or not isinstance(item["result"], dict):
            continue
        transcript = item["result"].get("transcript")
        if isinstance(transcript, dict):
            transcripts.append(
                {
                    "podcast_id": item["result"].get("podcast_id"),
                    **transcript,
                    "metrics": item["result"].get("metrics"),
                }
            )

    failed_tasks = [item for item in tasks if item["status"] not in ("succeeded",)]
    ok = research_task.status == "succeeded" and not failed_tasks
    return {
        "ok": ok,
        "created": created,
        "idempotency_key": key,
        "database": settings.display_path(database.path),
        "research_task_id": research_task.id,
        "research_task": _task_summary(research_task),
        "tasks": tasks,
        "transcripts": transcripts,
    }


async def run_production_task(
    settings: Settings,
    podcast_id: int,
    *,
    max_clips: int | None = None,
    render_top_n: int | None = None,
    idempotency_key: str | None = None,
    max_drain_iterations: int = 50,
) -> dict[str, Any]:
    """Submit one Clip Detector task and drain through Editor and Quality Gate."""
    database, orchestrator = build_runtime(settings)
    payload: dict[str, Any] = {"podcast_id": podcast_id}
    if max_clips is not None:
        payload["max_clips"] = max_clips
    if render_top_n is not None:
        payload["render_top_n"] = render_top_n
    key = idempotency_key or f"clip_detect:podcast:{podcast_id}:v1"
    submitted, created = orchestrator.submit_task(
        TaskSpec(agent_name="clip_detector", idempotency_key=key, payload=payload)
    )
    executed_ids: list[int] = []
    if submitted.status in ("queued", "retrying"):
        executed = await orchestrator.run_task(submitted.id)
        executed_ids.append(executed.id)

    for _ in range(max_drain_iterations):
        due_ids = orchestrator.store.list_due_task_ids(now=utc_now(), limit=5)
        if not due_ids:
            break
        records = await orchestrator.run_due_tasks(limit=5)
        newly_run = [record.id for record in records if record.id not in executed_ids]
        executed_ids.extend(newly_run)
        if not newly_run:
            break

    detection_task = orchestrator.get_task(submitted.id)
    assert detection_task is not None
    tasks: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for task_id in executed_ids:
        if task_id in seen_ids:
            continue
        seen_ids.add(task_id)
        record = orchestrator.get_task(task_id)
        if record is not None:
            tasks.append(_task_summary(record))

    clips: list[dict[str, Any]] = []
    if isinstance(detection_task.result, dict):
        raw_clips = detection_task.result.get("clips")
        if isinstance(raw_clips, list):
            clips = [item for item in raw_clips if isinstance(item, dict)]

    renders: list[dict[str, Any]] = []
    quality_reports: list[dict[str, Any]] = []
    for item in tasks:
        result = item.get("result")
        if not isinstance(result, dict):
            continue
        if item["agent_name"] == "editor":
            renders.append(
                {
                    "clip_id": result.get("clip_id"),
                    "render_id": result.get("render_id"),
                    "status": result.get("status"),
                    "output_path": result.get("output_path"),
                    "thumbnail_path": result.get("thumbnail_path"),
                    "width": result.get("width"),
                    "height": result.get("height"),
                    "fps": result.get("fps"),
                    "duration_ms": result.get("duration_ms"),
                    "file_size_bytes": result.get("file_size_bytes"),
                    "metrics": result.get("metrics"),
                }
            )
        elif item["agent_name"] == "quality_gate":
            quality_reports.append(
                {
                    "clip_id": result.get("clip_id"),
                    "render_id": result.get("render_id"),
                    "status": result.get("status"),
                    "passed": result.get("passed"),
                    "qc_status": result.get("qc_status"),
                    "failed_checks": result.get("failed_checks"),
                    "reasons": result.get("reasons"),
                    "measured": result.get("measured"),
                    "checked_at": result.get("checked_at"),
                }
            )

    # Idempotent re-runs (same key, or duplicate next-task keys) execute no new
    # editor/QC tasks; surface the already-persisted renders and QC reports for
    # the detected clips instead of reporting an empty, misleading result.
    detected_clip_ids = [
        int(clip["clip_id"])
        for clip in clips
        if isinstance(clip.get("clip_id"), int) and not isinstance(clip.get("clip_id"), bool)
    ]
    recorded_clip_ids = {
        int(item["clip_id"])
        for item in renders
        if isinstance(item.get("clip_id"), int) and not isinstance(item.get("clip_id"), bool)
    }
    missing_clip_ids = [
        clip_id for clip_id in detected_clip_ids if clip_id not in recorded_clip_ids
    ]
    if missing_clip_ids:
        stored_renders, stored_reports = _stored_production_outputs(
            database, missing_clip_ids
        )
        renders.extend(stored_renders)
        quality_reports.extend(stored_reports)

    failed_tasks = [item for item in tasks if item["status"] not in ("succeeded",)]
    rendered_clip_ids = {
        int(item["clip_id"])
        for item in renders
        if isinstance(item.get("clip_id"), int) and not isinstance(item.get("clip_id"), bool)
    }
    checked_render_ids = {
        int(item["render_id"])
        for item in quality_reports
        if isinstance(item.get("render_id"), int)
        and not isinstance(item.get("render_id"), bool)
    }
    latest_rendered_ids = {
        int(item["render_id"])
        for item in renders
        if isinstance(item.get("render_id"), int) and not isinstance(item.get("render_id"), bool)
    }
    all_renders_checked = latest_rendered_ids <= checked_render_ids
    qc_ok = bool(quality_reports) and all(
        bool(report.get("passed")) for report in quality_reports
    )
    ok = (
        detection_task.status == "succeeded"
        and not failed_tasks
        and bool(renders)
        and bool(quality_reports)
        and all_renders_checked
        and rendered_clip_ids >= set(detected_clip_ids[:1])
        and qc_ok
    )
    return {
        "ok": ok,
        "created": created,
        "idempotency_key": key,
        "database": settings.display_path(database.path),
        "detection_task_id": detection_task.id,
        "detection_task": _task_summary(detection_task),
        "tasks": tasks,
        "clips": clips,
        "renders": renders,
        "quality_reports": quality_reports,
    }


async def run_agent_task(
    settings: Settings,
    agent_name: str,
    payload: dict[str, Any],
    *,
    idempotency_key: str,
    priority: int = 10,
    max_drain_iterations: int = 50,
) -> dict[str, Any]:
    """Submit one agent task by name and drain follow-up durable tasks.

    Used by the SEO, publish, analytics and scheduler CLI commands. The exact
    same durable task store, retry/backoff and duplicate suppression are used as
    the scheduled pipeline.
    """
    database, orchestrator = build_runtime(settings)
    submitted, created = orchestrator.submit_task(
        TaskSpec(
            agent_name=agent_name,
            idempotency_key=idempotency_key,
            payload=payload,
            priority=priority,
        )
    )
    executed_ids: list[int] = []
    if submitted.status in ("queued", "retrying"):
        executed = await orchestrator.run_task(submitted.id)
        executed_ids.append(executed.id)

    for _ in range(max_drain_iterations):
        due_ids = orchestrator.store.list_due_task_ids(now=utc_now(), limit=5)
        if not due_ids:
            break
        records = await orchestrator.run_due_tasks(limit=5)
        newly_run = [record.id for record in records if record.id not in executed_ids]
        executed_ids.extend(newly_run)
        if not newly_run:
            break

    primary = orchestrator.get_task(submitted.id)
    assert primary is not None
    tasks: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for task_id in [submitted.id, *executed_ids]:
        if task_id in seen_ids:
            continue
        seen_ids.add(task_id)
        record = orchestrator.get_task(task_id)
        if record is not None:
            tasks.append(_task_summary(record))
    failed_tasks = [item for item in tasks if item["status"] != "succeeded"]
    blockers: list[str] = []
    for item in failed_tasks:
        error = item.get("error_message")
        if isinstance(error, str) and error.strip():
            blockers.append(error.strip())
    return {
        "ok": primary.status == "succeeded" and not failed_tasks,
        "created": created,
        "idempotency_key": idempotency_key,
        "database": settings.display_path(database.path),
        "agent_name": agent_name,
        "task_id": primary.id,
        "task": _task_summary(primary),
        "tasks": tasks,
        "failed_tasks": failed_tasks,
        "blockers": blockers,
    }


async def run_seo_task(
    settings: Settings,
    clip_id: int,
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    key = idempotency_key or f"seo:clip:{clip_id}"
    return await run_agent_task(
        settings,
        "seo",
        {"clip_id": clip_id},
        idempotency_key=key,
        max_drain_iterations=10,
    )


async def run_publish_task(
    settings: Settings,
    clip_id: int,
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    key = idempotency_key or f"publish:clip:{clip_id}:cli:{to_iso(utc_now())}"
    return await run_agent_task(
        settings,
        "publisher",
        {"clip_id": clip_id},
        idempotency_key=key,
        max_drain_iterations=10,
    )


async def run_analytics_task(
    settings: Settings,
    *,
    publication_id: int | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    key = idempotency_key or f"analytics:cli:{to_iso(utc_now())}"
    payload: dict[str, Any] = {"publication_id": publication_id}
    return await run_agent_task(
        settings,
        "analytics",
        payload,
        idempotency_key=key,
        max_drain_iterations=10,
    )
