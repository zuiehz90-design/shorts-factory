"""Persisted APScheduler automation over the durable task store.

APScheduler provides interval triggers; job definitions, last results and next
run times are persisted in SQLite (``scheduler_jobs``) and rebuilt on process
start. All real work is enqueued as idempotent ``TaskSpec`` rows and executed
one task at a time by the existing orchestrator, so retries/backoff are the
same durable mechanics used by the CLI and API.

Scheduled work covers the whole pipeline:

* active verified RSS sources -> Researcher -> Rights -> Ingestor -> Transcriber
  -> Clip Detector -> Editor -> Quality Gate -> SEO -> Publisher -> Analytics;
* a sweep enqueues clip detection for newly transcribed episodes, SEO for
  QC-passed clips without metadata, Publisher retries when OAuth is ready and
  Analytics ingestion for published videos;
* the task worker drains due tasks sequentially (one heavy task at a time to
  respect the 16 GB RAM target).
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from datetime import datetime, timedelta
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from shorts_factory.agents.base import TaskSpec
from shorts_factory.clock import parse_iso, to_iso, utc_now
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.orchestrator.core import Orchestrator
from shorts_factory.orchestrator.store import TaskRecord
from shorts_factory.youtube_auth import build_preflight

logger = logging.getLogger(__name__)

_DEFAULT_JOBS: tuple[dict[str, Any], ...] = (
    {
        "id": "durable_task_worker",
        "name": "Durable task worker",
        "description": "Execute due durable orchestrator tasks one at a time.",
        "handler": "task_worker",
        "schedule_kind": "interval",
        "interval_setting": "worker_poll_seconds",
        "payload": {},
        "enabled": 1,
    },
    {
        "id": "pipeline_tick",
        "name": "Pipeline sweep",
        "description": (
            "Research active verified feeds, sweep transcribed episodes into clip "
            "detection/rendering/QC/SEO, and retry publishing when OAuth is ready."
        ),
        "handler": "pipeline_tick",
        "schedule_kind": "interval",
        "interval_setting": "pipeline_interval_seconds",
        "payload": {},
        "enabled": 1,
    },
    {
        "id": "analytics_sync",
        "name": "Analytics sync",
        "description": (
            "Fetch real YouTube Analytics for published videos and log bounded "
            "scoring-weight calibration; reports honestly when nothing is published."
        ),
        "handler": "analytics_sync",
        "schedule_kind": "interval",
        "interval_setting": "analytics_interval_seconds",
        "payload": {},
        "enabled": 1,
    },
)


def _json_dumps(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _load_json_object(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _slot_bucket(now: datetime, period_seconds: float) -> str:
    period = max(1, int(round(period_seconds)))
    bucket = int(now.timestamp() // period)
    return str(bucket)


class AutomationScheduler:
    """Thread-safe wrapper around BackgroundScheduler + persisted job rows."""

    def __init__(self, orchestrator: Orchestrator, settings: Settings) -> None:
        self.orchestrator = orchestrator
        self.database: Database = orchestrator.database
        self.settings = settings
        self._lock = threading.RLock()
        self._scheduler: BackgroundScheduler | None = None

    # Persistence ----------------------------------------------------------

    def ensure_default_jobs(self) -> list[dict[str, Any]]:
        now_iso = to_iso(utc_now())
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO scheduler_state (
                        id, scheduler_enabled, updated_at
                    )
                    VALUES (1, 0, ?)
                    """,
                    (now_iso,),
                )
                for job in _DEFAULT_JOBS:
                    interval = float(getattr(self.settings, str(job["interval_setting"])))
                    conn.execute(
                        """
                        INSERT INTO scheduler_jobs (
                            id, name, description, handler, schedule_kind,
                            interval_seconds, payload_json, enabled,
                            created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO NOTHING
                        """,
                        (
                            job["id"],
                            job["name"],
                            job["description"],
                            job["handler"],
                            job["schedule_kind"],
                            interval,
                            _json_dumps(job["payload"]),
                            int(job["enabled"]),
                            now_iso,
                            now_iso,
                        ),
                    )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return self.list_jobs()

    def _row_to_job(self, row: Any) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "description": row["description"],
            "handler": row["handler"],
            "schedule_kind": row["schedule_kind"],
            "interval_seconds": float(row["interval_seconds"])
            if row["interval_seconds"] is not None
            else None,
            "cron_expression": row["cron_expression"],
            "payload": _load_json_object(row["payload_json"]),
            "enabled": bool(row["enabled"]),
            "next_run_at": row["next_run_at"],
            "last_run_at": row["last_run_at"],
            "last_status": row["last_status"],
            "last_error": row["last_error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_jobs(self) -> list[dict[str, Any]]:
        with self.database.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM scheduler_jobs
                ORDER BY CASE id
                    WHEN 'durable_task_worker' THEN 1
                    WHEN 'pipeline_tick' THEN 2
                    WHEN 'analytics_sync' THEN 3
                    ELSE 4
                END, created_at ASC, id ASC
                """
            ).fetchall()
        return [self._row_to_job(row) for row in rows]

    def _get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.database.connection() as conn:
            row = conn.execute(
                "SELECT * FROM scheduler_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return self._row_to_job(row) if row is not None else None

    def _persist_job_run(
        self,
        job_id: str,
        *,
        status: str,
        error: str | None,
        next_run_at: str | None,
        finished_at: datetime,
    ) -> None:
        with self.database.connection() as conn:
            conn.execute(
                """
                UPDATE scheduler_jobs
                SET last_run_at = ?, last_status = ?, last_error = ?,
                    next_run_at = COALESCE(?, next_run_at), updated_at = ?
                WHERE id = ?
                """,
                (
                    to_iso(finished_at),
                    status,
                    error[:1000] if error else None,
                    next_run_at,
                    to_iso(finished_at),
                    job_id,
                ),
            )

    def _persist_state(
        self,
        *,
        enabled: bool | None = None,
        started_at: str | None = None,
        stopped_at: str | None = None,
        last_tick_at: str | None = None,
    ) -> None:
        now_iso = to_iso(utc_now())
        with self.database.connection() as conn:
            conn.execute(
                """
                INSERT INTO scheduler_state (
                    id, scheduler_enabled, started_at, stopped_at,
                    last_tick_at, updated_at
                )
                VALUES (1, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    scheduler_enabled = COALESCE(?, scheduler_state.scheduler_enabled),
                    started_at = COALESCE(?, scheduler_state.started_at),
                    stopped_at = COALESCE(?, scheduler_state.stopped_at),
                    last_tick_at = COALESCE(?, scheduler_state.last_tick_at),
                    updated_at = excluded.updated_at
                """,
                (
                    int(enabled) if enabled is not None else 0,
                    started_at,
                    stopped_at,
                    last_tick_at,
                    now_iso,
                    int(enabled) if enabled is not None else None,
                    started_at,
                    stopped_at,
                    last_tick_at,
                ),
            )

    def _state_row(self) -> dict[str, Any]:
        with self.database.connection() as conn:
            row = conn.execute("SELECT * FROM scheduler_state WHERE id = 1").fetchone()
        if row is None:
            return {
                "scheduler_enabled": False,
                "started_at": None,
                "stopped_at": None,
                "last_tick_at": None,
                "updated_at": None,
            }
        return {
            "scheduler_enabled": bool(row["scheduler_enabled"]),
            "started_at": row["started_at"],
            "stopped_at": row["stopped_at"],
            "last_tick_at": row["last_tick_at"],
            "updated_at": row["updated_at"],
        }

    # Lifecycle ------------------------------------------------------------

    @property
    def running(self) -> bool:
        scheduler = self._scheduler
        return bool(scheduler is not None and scheduler.running)

    def status(self) -> dict[str, Any]:
        with self._lock:
            jobs = self.list_jobs()
            scheduler = self._scheduler
            if scheduler is not None and scheduler.running:
                next_runs: dict[str, str | None] = {}
                for job in jobs:
                    live = scheduler.get_job(job["id"])
                    if live is not None and live.next_run_time is not None:
                        next_runs[job["id"]] = to_iso(live.next_run_time)
                for job in jobs:
                    if job["id"] in next_runs:
                        job["next_run_at"] = next_runs[job["id"]]
            state = self._state_row()
            return {
                "running": self.running,
                "scheduler_enabled": state["scheduler_enabled"],
                "started_at": state["started_at"],
                "stopped_at": state["stopped_at"],
                "last_tick_at": state["last_tick_at"],
                "worker_poll_seconds": self.settings.worker_poll_seconds,
                "pipeline_interval_seconds": self.settings.pipeline_interval_seconds,
                "analytics_interval_seconds": self.settings.analytics_interval_seconds,
                "jobs": jobs,
                "durable_task_counts": self._task_counts(),
            }

    def _task_counts(self) -> dict[str, int]:
        with self.database.connection() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS count FROM tasks GROUP BY status"
            ).fetchall()
        return {str(row["status"]): int(row["count"]) for row in rows}

    def start(self) -> dict[str, Any]:
        with self._lock:
            self.ensure_default_jobs()
            if self.running:
                return self.status()
            scheduler = BackgroundScheduler(
                timezone="UTC",
                executors={"default": {"type": "threadpool", "max_workers": 1}},
                job_defaults={
                    "coalesce": True,
                    "max_instances": 1,
                    "misfire_grace_time": 120,
                },
            )
            now = utc_now()
            for job in self.list_jobs():
                if not job["enabled"]:
                    continue
                if job["schedule_kind"] != "interval" or not job["interval_seconds"]:
                    continue
                next_run: datetime | None = None
                persisted_next = job.get("next_run_at")
                if isinstance(persisted_next, str) and persisted_next.strip():
                    try:
                        parsed = parse_iso(persisted_next)
                        next_run = parsed if parsed > now else now
                    except ValueError:
                        next_run = None
                if next_run is None:
                    if job["handler"] == "task_worker":
                        next_run = now
                    else:
                        next_run = now + timedelta(seconds=float(job["interval_seconds"]))
                scheduler.add_job(
                    self._run_job,
                    trigger=IntervalTrigger(
                        seconds=float(job["interval_seconds"]), timezone="UTC"
                    ),
                    id=job["id"],
                    name=job["name"],
                    args=[job["id"]],
                    replace_existing=True,
                    next_run_time=next_run,
                )
            scheduler.start()
            self._scheduler = scheduler
            self._persist_state(enabled=True, started_at=to_iso(now))
            self._persist_next_run_times()
            logger.info(
                "Automation scheduler started with %s job(s)", len(self.list_jobs())
            )
            return self.status()

    def _persist_next_run_times(self) -> None:
        scheduler = self._scheduler
        if scheduler is None or not scheduler.running:
            return
        for job in self.list_jobs():
            live = scheduler.get_job(job["id"])
            if live is not None and live.next_run_time is not None:
                with self.database.connection() as conn:
                    conn.execute(
                        "UPDATE scheduler_jobs SET next_run_at = ?, updated_at = ? WHERE id = ?",
                        (to_iso(live.next_run_time), to_iso(utc_now()), job["id"]),
                    )

    def stop(self) -> dict[str, Any]:
        with self._lock:
            scheduler = self._scheduler
            if scheduler is not None:
                try:
                    self._persist_next_run_times()
                except Exception:  # noqa: BLE001 - best effort snapshot before stop
                    logger.exception("Could not persist next run times before stop")
                try:
                    scheduler.shutdown(wait=False)
                finally:
                    self._scheduler = None
            self._persist_state(enabled=False, stopped_at=to_iso(utc_now()))
            logger.info("Automation scheduler stopped")
            return self.status()

    # Job execution --------------------------------------------------------

    def _run_job(self, job_id: str) -> Any:
        job = self._get_job(job_id)
        if job is None or not job["enabled"]:
            return None
        handler = str(job["handler"])
        payload = job["payload"] if isinstance(job["payload"], dict) else {}
        finished_at = utc_now()
        try:
            result = self._dispatch(handler, payload)
            status = "succeeded"
            error: str | None = None
        except Exception as exc:  # noqa: BLE001 - recorded durably, scheduler stays alive
            result = None
            status = "failed"
            error = f"{type(exc).__name__}: {exc}"
            logger.exception("Scheduled job %s failed", job_id)
        finished_at = utc_now()
        next_run_at: str | None = None
        scheduler = self._scheduler
        if scheduler is not None and scheduler.running:
            live = scheduler.get_job(job_id)
            if live is not None and live.next_run_time is not None:
                next_run_at = to_iso(live.next_run_time)
        self._persist_job_run(
            job_id,
            status=status,
            error=error,
            next_run_at=next_run_at,
            finished_at=finished_at,
        )
        if handler in ("pipeline_tick", "task_worker", "analytics_sync"):
            self._persist_state(last_tick_at=to_iso(finished_at))
        return result

    def _dispatch(self, handler: str, payload: dict[str, Any]) -> Any:
        if handler == "task_worker":
            return self.job_task_worker(payload)
        if handler == "pipeline_tick":
            return self.pipeline_tick(
                research_enabled=bool(
                    payload.get("research_enabled", self.settings.automation_research_enabled)
                ),
                now=utc_now(),
            )
        if handler == "analytics_sync":
            return self.analytics_sync_tick(now=utc_now())
        raise ValueError(f"Unknown scheduler handler {handler!r}")

    def job_task_worker(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        raw_limit = (payload or {}).get("limit", self.settings.worker_task_batch_limit)
        try:
            limit = max(1, min(20, int(raw_limit)))
        except (TypeError, ValueError):
            limit = 1
        records = asyncio.run(self.orchestrator.run_due_tasks(limit=limit))
        return {
            "status": "executed",
            "executed": [
                {
                    "id": record.id,
                    "agent_name": record.agent_name,
                    "status": record.status,
                    "error_type": record.error_type,
                    "error_message": record.error_message,
                }
                for record in records
            ],
        }

    # Pipeline orchestration ----------------------------------------------

    def _submit(
        self, agent_name: str, key: str, payload: dict[str, Any], *, priority: int = 5
    ) -> dict[str, Any]:
        record, created = self.orchestrator.submit_task(
            TaskSpec(
                agent_name=agent_name,
                idempotency_key=key,
                payload=payload,
                priority=priority,
            )
        )
        return {
            "agent_name": agent_name,
            "idempotency_key": key,
            "task_id": record.id,
            "created": created,
            "status": record.status,
        }

    def _active_feed_urls(self) -> list[str]:
        with self.database.connection() as conn:
            rows = conn.execute(
                """
                SELECT url FROM sources
                WHERE active = 1 AND rights_status = 'verified' AND platform = 'rss'
                ORDER BY id ASC
                """
            ).fetchall()
        urls: list[str] = []
        for row in rows:
            url = str(row["url"] or "").strip()
            if url.startswith(("http://", "https://")) and url not in urls:
                urls.append(url)
        return urls

    def pipeline_tick(
        self,
        *,
        research_enabled: bool | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        tick_now = now or utc_now()
        enable_research = (
            self.settings.automation_research_enabled
            if research_enabled is None
            else research_enabled
        )
        enqueued: list[dict[str, Any]] = []
        skipped: dict[str, Any] = {}

        if enable_research:
            feed_urls = self._active_feed_urls()
            if feed_urls:
                bucket = _slot_bucket(tick_now, self.settings.pipeline_interval_seconds)
                enqueued.append(
                    self._submit(
                        "researcher",
                        f"scheduler:research:{bucket}",
                        {
                            "feed_urls": feed_urls,
                            "max_episodes": self.settings.automation_max_episodes,
                            "min_episode_seconds": 120,
                            "max_episode_seconds": 5400,
                        },
                        priority=1,
                    )
                )
            else:
                skipped["research"] = "no_active_verified_rss_sources"
        else:
            skipped["research"] = "disabled_for_this_tick"

        with self.database.connection() as conn:
            missing_clips = conn.execute(
                """
                SELECT p.id FROM podcasts p
                JOIN transcripts t ON t.podcast_id = p.id AND t.status = 'completed'
                WHERE NOT EXISTS (SELECT 1 FROM clips c WHERE c.podcast_id = p.id)
                ORDER BY p.id ASC
                """
            ).fetchall()
            missing_seo = conn.execute(
                """
                SELECT DISTINCT c.id FROM clips c
                JOIN renders r ON r.clip_id = c.id AND r.qc_status = 'passed'
                WHERE NOT EXISTS (SELECT 1 FROM seo_metadata sm WHERE sm.clip_id = c.id)
                ORDER BY c.id ASC
                """
            ).fetchall()
            publication_candidates = conn.execute(
                """
                SELECT sm.clip_id FROM seo_metadata sm
                LEFT JOIN publications p
                       ON p.clip_id = sm.clip_id AND p.platform = 'youtube'
                WHERE p.id IS NULL
                   OR (p.youtube_video_id IS NULL
                       AND p.status IN ('draft', 'ready', 'failed'))
                ORDER BY sm.clip_id ASC
                """
            ).fetchall()
        for row in missing_clips:
            podcast_id = int(row["id"])
            enqueued.append(
                self._submit(
                    "clip_detector",
                    f"clip_detect:podcast:{podcast_id}:v1",
                    {
                        "podcast_id": podcast_id,
                        "max_clips": self.settings.clip_max_candidates,
                        "render_top_n": self.settings.clip_render_top_n,
                    },
                    priority=5,
                )
            )
        for row in missing_seo:
            clip_id = int(row["id"])
            enqueued.append(
                self._submit(
                    "seo",
                    f"seo:clip:{clip_id}",
                    {"clip_id": clip_id},
                    priority=5,
                )
            )
        preflight = build_preflight(self.settings)
        if preflight.ready:
            bucket = _slot_bucket(tick_now, self.settings.pipeline_interval_seconds)
            for row in publication_candidates:
                clip_id = int(row["clip_id"])
                enqueued.append(
                    self._submit(
                        "publisher",
                        f"publish:clip:{clip_id}:scheduled:{bucket}",
                        {"clip_id": clip_id},
                        priority=5,
                    )
                )
        elif publication_candidates:
            skipped["publisher_retry"] = {
                "reason": "youtube_oauth_not_ready",
                "blockers": preflight.blockers,
                "published_candidate_clips": [
                    int(row["clip_id"]) for row in publication_candidates
                ],
            }
        return {
            "status": "enqueued" if enqueued else "idle",
            "tick_at": to_iso(now or utc_now()),
            "research_enabled": enable_research,
            "enqueued": enqueued,
            "skipped": skipped,
        }

    def analytics_sync_tick(self, *, now: datetime | None = None) -> dict[str, Any]:
        tick_now = now or utc_now()
        with self.database.connection() as conn:
            published = int(
                conn.execute(
                    "SELECT COUNT(*) FROM publications WHERE youtube_video_id IS NOT NULL "
                    "AND youtube_video_id <> ''"
                ).fetchone()[0]
            )
        if published == 0:
            return {
                "status": "no_published_videos",
                "message": (
                    "No published YouTube videos exist; analytics sync was skipped "
                    "without inventing metrics or changing scoring weights."
                ),
                "published_video_count": 0,
                "enqueued": [],
            }
        preflight = build_preflight(self.settings)
        if not preflight.ready:
            return {
                "status": "blocked",
                "message": "Published videos exist but YouTube OAuth is not ready.",
                "blockers": preflight.blockers,
                "published_video_count": published,
                "enqueued": [],
            }
        bucket = _slot_bucket(tick_now, self.settings.analytics_interval_seconds)
        submission = self._submit(
            "analytics",
            f"scheduler:analytics:{bucket}",
            {"publication_id": None},
            priority=5,
        )
        return {
            "status": "enqueued",
            "message": f"Enqueued Analytics ingestion for {published} published video(s).",
            "published_video_count": published,
            "enqueued": [submission],
        }

    def _drain_due_tasks(self, *, max_iterations: int = 50, limit: int = 5) -> list[TaskRecord]:
        executed: list[TaskRecord] = []
        for _ in range(max_iterations):
            due_ids = self.orchestrator.store.list_due_task_ids(
                now=utc_now(), limit=limit
            )
            if not due_ids:
                break
            records = asyncio.run(self.orchestrator.run_due_tasks(limit=limit))
            if not records:
                break
            executed.extend(records)
        return executed

    def tick_now(
        self,
        *,
        research_enabled: bool | None = None,
        drain: bool = True,
        max_iterations: int = 50,
    ) -> dict[str, Any]:
        ticked_at = utc_now()
        pipeline = self.pipeline_tick(research_enabled=research_enabled, now=ticked_at)
        analytics = self.analytics_sync_tick(now=ticked_at)
        executed: list[TaskRecord] = []
        if drain:
            executed = self._drain_due_tasks(max_iterations=max_iterations)
        self._persist_state(last_tick_at=to_iso(ticked_at))
        task_summaries = [
            {
                "id": record.id,
                "agent_name": record.agent_name,
                "status": record.status,
                "attempt": record.attempt,
                "error_type": record.error_type,
                "error_message": record.error_message,
                "result": record.result,
            }
            for record in executed
        ]
        failed = [item for item in task_summaries if item["status"] != "succeeded"]
        return {
            "ok": not failed,
            "tick_at": to_iso(ticked_at),
            "pipeline": pipeline,
            "analytics": analytics,
            "executed_tasks": task_summaries,
            "failed_tasks": failed,
        }
