"""Command line entrypoint: ``python -m shorts_factory``."""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from collections.abc import Sequence

import uvicorn

from shorts_factory.capabilities import run_capability_probe
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.pipeline.runner import (
    build_runtime,
    run_analytics_task,
    run_production_task,
    run_publish_task,
    run_research_task,
    run_seo_task,
)
from shorts_factory.scheduler import AutomationScheduler
from shorts_factory.youtube_auth import (
    OAuthError,
    build_preflight,
    complete_oauth_via_local_server,
    token_summary,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="shorts-factory",
        description="Local Shorts Factory API and automation runtime.",
    )
    subparsers = parser.add_subparsers(dest="command")

    serve = subparsers.add_parser("serve", help="Run the FastAPI server (default).")
    serve.add_argument("--host", default=None, help="Bind address (default: SF_HOST).")
    serve.add_argument("--port", type=int, default=None, help="Port (default: SF_PORT).")
    serve.add_argument(
        "--reload",
        action="store_true",
        help="Reload on source changes (development only).",
    )

    subparsers.add_parser("init-db", help="Create data directories and apply migrations.")
    subparsers.add_parser(
        "check",
        help="Probe local capabilities and print a JSON report (exit 1 if not ready).",
    )

    research = subparsers.add_parser(
        "research",
        help=(
            "Run Researcher -> Transcriber through the durable orchestrator on real "
            "show pages, RSS feeds and/or iTunes search queries."
        ),
    )
    research.add_argument(
        "--query",
        action="append",
        dest="queries",
        default=None,
        help="iTunes Search query for real podcasts (repeatable).",
    )
    research.add_argument(
        "--show-url",
        action="append",
        dest="show_urls",
        default=None,
        help="Public show page URL to inspect for feed and license evidence (repeatable).",
    )
    research.add_argument(
        "--feed-url",
        action="append",
        dest="feed_urls",
        default=None,
        help="RSS feed URL to evaluate directly (repeatable).",
    )
    research.add_argument("--max-episodes", type=int, default=1)
    research.add_argument("--min-episode-seconds", type=int, default=120)
    research.add_argument("--max-episode-seconds", type=int, default=5400)
    research.add_argument("--max-feeds", type=int, default=None)
    research.add_argument(
        "--key",
        default=None,
        help="Idempotency key for the research task (default: timestamped).",
    )

    produce = subparsers.add_parser(
        "produce",
        help=(
            "Run Clip Detector -> Editor -> Quality Gate through the durable "
            "orchestrator on a stored podcast transcript."
        ),
    )
    produce.add_argument(
        "--podcast-id",
        type=int,
        required=True,
        help="Podcast episode ID whose stored transcript should be processed.",
    )
    produce.add_argument("--max-clips", type=int, default=None)
    produce.add_argument("--render-top-n", type=int, default=None)
    produce.add_argument(
        "--key",
        default=None,
        help="Idempotency key for the clip-detector task (default: clip_detect:podcast:ID:v1).",
    )

    auth = subparsers.add_parser(
        "auth",
        help="Run installed-app YouTube OAuth (requires Desktop-app client secrets).",
    )
    auth.add_argument("--no-browser", action="store_true", help="Do not open a browser.")
    auth.add_argument(
        "--timeout", type=int, default=300, help="Loopback callback timeout seconds."
    )

    seo = subparsers.add_parser(
        "seo",
        help="Run the deterministic SEO Agent and persist metadata for one clip.",
    )
    seo.add_argument("--clip-id", type=int, required=True)
    seo.add_argument("--key", default=None, help="Idempotency key (default: seo:clip:ID).")

    publish = subparsers.add_parser(
        "publish",
        help="Run the YouTube Publisher (refuses with exact blockers when OAuth is missing).",
    )
    publish.add_argument("--clip-id", type=int, required=True)
    publish.add_argument("--key", default=None)

    analytics = subparsers.add_parser(
        "analytics",
        help="Run YouTube Analytics ingestion and logged scoring calibration.",
    )
    analytics.add_argument("--publication-id", type=int, default=None)
    analytics.add_argument("--key", default=None)

    scheduler = subparsers.add_parser(
        "scheduler",
        help="Inspect, tick or run APScheduler automation over the durable task store.",
    )
    scheduler_sub = scheduler.add_subparsers(dest="scheduler_command")
    scheduler_sub.add_parser("status", help="Inspect scheduler state and persisted jobs.")
    sched_tick = scheduler_sub.add_parser(
        "tick", help="Run one pipeline sweep and drain due durable tasks."
    )
    sched_tick.add_argument(
        "--skip-research",
        action="store_true",
        help="Do not enqueue a new Researcher task during this sweep.",
    )
    sched_tick.add_argument(
        "--no-drain", action="store_true", help="Only enqueue tasks; do not execute them."
    )
    sched_tick.add_argument("--max-iterations", type=int, default=50)
    sched_run = scheduler_sub.add_parser(
        "run", help="Start APScheduler and block until Ctrl+C (or --duration)."
    )
    sched_run.add_argument(
        "--duration",
        type=float,
        default=0.0,
        help="Stop automatically after N seconds (0 = run until interrupted).",
    )
    return parser


def _audit_payload(
    *,
    ok: bool,
    error: str | None,
    message: str,
    blockers: list[str],
    extra: dict[str, object] | None = None,
) -> str:
    payload: dict[str, object] = {
        "ok": ok,
        "error": error,
        "message": message,
        "blockers": blockers,
    }
    if extra:
        payload.update(extra)
    return json.dumps(payload, indent=2, ensure_ascii=False)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    settings = Settings()

    if args.command in (None, "serve"):
        host = args.host or settings.host
        port = args.port or settings.port
        reload_enabled = bool(getattr(args, "reload", False))
        uvicorn.run(
            "shorts_factory.api.app:app",
            host=host,
            port=port,
            reload=reload_enabled,
            log_level=settings.log_level.lower(),
        )
        return 0

    if args.command == "init-db":
        settings.ensure_directories()
        version = Database(settings.database_path).migrate()
        print(
            f"Database ready at {settings.display_path(settings.database_path)} "
            f"(schema v{version})."
        )
        return 0

    if args.command == "check":
        report = asyncio.run(run_capability_probe(settings))
        print(json.dumps(report.model_dump(mode="json"), indent=2))
        return 0 if report.ready else 1

    if args.command == "research":
        payload: dict[str, object] = {
            "max_episodes": args.max_episodes,
            "min_episode_seconds": args.min_episode_seconds,
            "max_episode_seconds": args.max_episode_seconds,
        }
        if args.queries:
            payload["queries"] = args.queries
        if args.show_urls:
            payload["show_urls"] = args.show_urls
        if args.feed_urls:
            payload["feed_urls"] = args.feed_urls
        if args.max_feeds is not None:
            payload["max_feeds"] = args.max_feeds
        output = asyncio.run(
            run_research_task(settings, payload, idempotency_key=args.key)
        )
        print(json.dumps(output, indent=2, ensure_ascii=False))
        return 0 if output["ok"] else 1

    if args.command == "produce":
        output = asyncio.run(
            run_production_task(
                settings,
                args.podcast_id,
                max_clips=args.max_clips,
                render_top_n=args.render_top_n,
                idempotency_key=args.key,
            )
        )
        print(json.dumps(output, indent=2, ensure_ascii=False))
        return 0 if output["ok"] else 1

    if args.command == "auth":
        settings.ensure_directories()
        database = Database(settings.database_path)
        database.migrate()
        preflight = build_preflight(settings)
        if not preflight.client_secrets_present or preflight.client_secrets_error:
            print(
                _audit_payload(
                    ok=False,
                    error="OAuthBlockedError",
                    message=preflight.blockers[0] if preflight.blockers else "OAuth blocked.",
                    blockers=preflight.blockers,
                    extra={"preflight": preflight.model_dump(mode="json")},
                )
            )
            return 1
        try:
            complete_oauth_via_local_server(
                settings,
                database,
                timeout_seconds=args.timeout,
                open_browser=not args.no_browser,
            )
        except OAuthError as exc:
            print(
                _audit_payload(
                    ok=False,
                    error=type(exc).__name__,
                    message=str(exc),
                    blockers=list(getattr(exc, "blockers", [str(exc)])),
                )
            )
            return 1
        print(
            _audit_payload(
                ok=True,
                error=None,
                message="YouTube OAuth completed and token stored.",
                blockers=[],
                extra={
                    "connected": True,
                    "token": token_summary(settings).model_dump(mode="json"),
                    "preflight": build_preflight(settings).model_dump(mode="json"),
                },
            )
        )
        return 0

    if args.command == "seo":
        output = asyncio.run(run_seo_task(settings, args.clip_id, idempotency_key=args.key))
        print(json.dumps(output, indent=2, ensure_ascii=False))
        return 0 if output["ok"] else 1

    if args.command == "publish":
        output = asyncio.run(
            run_publish_task(settings, args.clip_id, idempotency_key=args.key)
        )
        print(json.dumps(output, indent=2, ensure_ascii=False))
        return 0 if output["ok"] else 1

    if args.command == "analytics":
        output = asyncio.run(
            run_analytics_task(
                settings,
                publication_id=args.publication_id,
                idempotency_key=args.key,
            )
        )
        print(json.dumps(output, indent=2, ensure_ascii=False))
        return 0 if output["ok"] else 1

    if args.command == "scheduler":
        database, orchestrator = build_runtime(settings)
        automation = AutomationScheduler(orchestrator, settings)
        automation.ensure_default_jobs()
        action = getattr(args, "scheduler_command", None) or "status"
        if action == "status":
            print(json.dumps(automation.status(), indent=2, ensure_ascii=False))
            return 0
        if action == "tick":
            result = automation.tick_now(
                research_enabled=not args.skip_research,
                drain=not args.no_drain,
                max_iterations=args.max_iterations,
            )
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0 if result["ok"] else 1
        if action == "run":
            automation.start()
            print(
                json.dumps(automation.status(), indent=2, ensure_ascii=False),
                flush=True,
            )
            deadline = (
                time.monotonic() + args.duration
                if args.duration and args.duration > 0
                else None
            )
            try:
                while deadline is None or time.monotonic() < deadline:
                    time.sleep(0.2)
            except KeyboardInterrupt:
                pass
            finally:
                final_status = automation.stop()
            print(
                json.dumps(
                    {"stopped": True, "status": final_status},
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
