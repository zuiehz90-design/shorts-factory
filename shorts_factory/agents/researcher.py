"""Researcher agent: discover real, licensed English podcast sources.

The agent fetches public show pages, RSS feeds and (optionally) iTunes Search
results at run time. It records only license evidence that actually appears in
the fetched documents, then enqueues durable ``rights_gate`` tasks. The rights
gate, not this agent, is the authority on whether ingestion may proceed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from shorts_factory.agents.base import (
    AgentResult,
    AgentTask,
    BaseAgent,
    NextTask,
    PermanentAgentError,
)
from shorts_factory.clock import to_iso, utc_now
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.research import (
    DEFAULT_DISCOVERY_QUERIES,
    DiscoveryError,
    FeedEpisode,
    FeedLicenseCandidate,
    PageInspection,
    ParsedFeed,
    build_http_client,
    choose_license_candidate,
    fetch_limited,
    inspect_show_page,
    parse_feed,
    search_itunes,
    upsert_episode,
    upsert_source,
)
from shorts_factory.rights import RightsGate


@dataclass
class _FeedCandidate:
    feed_url: str
    discovery_methods: list[str] = field(default_factory=list)
    queries: list[str] = field(default_factory=list)
    show_url: str | None = None


def _valid_http_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


class ResearcherAgent(BaseAgent):
    name = "researcher"
    title = "Researcher"
    description = (
        "Fetches real English podcast show pages, RSS feeds and iTunes search results; "
        "records license evidence and enqueues rights-gate tasks for every source."
    )

    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings
        self.gate = RightsGate(database)  # used here only to persist license definitions

    # Payload parsing ------------------------------------------------------

    @staticmethod
    def _string_list(payload: dict[str, Any], key: str) -> list[str]:
        raw = payload.get(key)
        if raw is None:
            return []
        if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
            raise PermanentAgentError(f"Payload field '{key}' must be a list of strings.")
        values: list[str] = []
        for item in raw:
            cleaned = item.strip()
            if cleaned and cleaned not in values:
                values.append(cleaned)
        return values

    @staticmethod
    def _int_option(
        payload: dict[str, Any], key: str, default: int, *, minimum: int, maximum: int
    ) -> int:
        raw = payload.get(key, default)
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise PermanentAgentError(f"Payload field '{key}' must be an integer.")
        if raw < minimum or raw > maximum:
            raise PermanentAgentError(
                f"Payload field '{key}' must be between {minimum} and {maximum}."
            )
        return raw

    def _parse_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        feed_urls = self._string_list(payload, "feed_urls")
        show_urls = self._string_list(payload, "show_urls")
        for url in [*feed_urls, *show_urls]:
            if not _valid_http_url(url):
                raise PermanentAgentError(f"Seed URL is not a valid HTTP(S) URL: {url!r}")

        has_queries_key = "queries" in payload
        queries = self._string_list(payload, "queries")
        if not feed_urls and not show_urls and not has_queries_key:
            queries = list(DEFAULT_DISCOVERY_QUERIES)

        max_feeds = self._int_option(
            payload,
            "max_feeds",
            self.settings.discovery_max_feeds_per_run,
            minimum=1,
            maximum=100,
        )
        max_episodes = self._int_option(payload, "max_episodes", 1, minimum=1, maximum=50)
        min_episode_seconds = self._int_option(
            payload, "min_episode_seconds", 120, minimum=1, maximum=86_400
        )
        max_episode_seconds = self._int_option(
            payload, "max_episode_seconds", 5_400, minimum=1, maximum=86_400
        )
        if min_episode_seconds >= max_episode_seconds:
            raise PermanentAgentError(
                "min_episode_seconds must be smaller than max_episode_seconds."
            )
        itunes_limit = self._int_option(
            payload, "itunes_limit_per_query", 25, minimum=1, maximum=100
        )
        return {
            "feed_urls": feed_urls,
            "show_urls": show_urls,
            "queries": queries,
            "max_feeds": max_feeds,
            "max_episodes": max_episodes,
            "min_episode_seconds": min_episode_seconds,
            "max_episode_seconds": max_episode_seconds,
            "itunes_limit_per_query": itunes_limit,
        }

    # Episode selection ----------------------------------------------------

    @staticmethod
    def _select_episodes(
        episodes: list[FeedEpisode],
        *,
        min_seconds: int,
        max_seconds: int,
        limit: int,
    ) -> list[FeedEpisode]:
        if limit <= 0:
            return []
        selected: list[tuple[int, FeedEpisode]] = []
        for index, episode in enumerate(episodes):
            if episode.duration_ms is None:
                continue
            seconds = episode.duration_ms / 1000
            if seconds < min_seconds or seconds > max_seconds:
                continue
            selected.append((index, episode))
        selected.sort(
            key=lambda item: (item[1].published_at or "", -item[0]),
            reverse=True,
        )
        return [episode for _, episode in selected[:limit]]

    # Candidate discovery --------------------------------------------------

    async def _collect_candidates(
        self,
        client: Any,
        options: dict[str, Any],
        skipped: list[dict[str, Any]],
    ) -> list[_FeedCandidate]:
        candidates: list[_FeedCandidate] = []
        by_feed_url: dict[str, _FeedCandidate] = {}

        def add_feed(
            feed_url: str,
            *,
            method: str,
            query: str | None = None,
            show_url: str | None = None,
        ) -> _FeedCandidate:
            existing = by_feed_url.get(feed_url)
            if existing is None:
                existing = _FeedCandidate(feed_url=feed_url)
                by_feed_url[feed_url] = existing
                candidates.append(existing)
            if method not in existing.discovery_methods:
                existing.discovery_methods.append(method)
            if query and query not in existing.queries:
                existing.queries.append(query)
            if show_url and not existing.show_url:
                existing.show_url = show_url
            return existing

        for show_url in options["show_urls"]:
            try:
                inspection = await inspect_show_page(client, show_url, self.settings)
            except DiscoveryError as exc:
                skipped.append(
                    {
                        "seed_show_url": show_url,
                        "reason": "show_page_fetch_failed",
                        "detail": str(exc)[:300],
                    }
                )
                continue
            if inspection.is_feed:
                add_feed(inspection.page_url, method="seed_show_page_feed")
                continue
            if not inspection.feed_urls:
                skipped.append(
                    {
                        "seed_show_url": show_url,
                        "reason": "no_feed_discovered_on_show_page",
                        "inspected_pages": inspection.fetched_pages,
                    }
                )
                continue
            add_feed(
                inspection.feed_urls[0],
                method="seed_show_page",
                show_url=inspection.page_url,
            )

        for feed_url in options["feed_urls"]:
            add_feed(feed_url, method="seed_feed")

        seed_count = len(candidates)
        max_feeds = max(options["max_feeds"], seed_count)
        for query in options["queries"]:
            try:
                results = await search_itunes(
                    client,
                    query,
                    limit=options["itunes_limit_per_query"],
                )
            except DiscoveryError as exc:
                skipped.append(
                    {"query": query, "reason": "itunes_search_failed", "detail": str(exc)[:300]}
                )
                continue
            for result in results:
                # iTunes collectionViewUrl is a third-party directory, not the show's
                # official site; never use it as license evidence. The feed's own
                # <link> (parsed.site_url) is inspected instead.
                if result.feed_url in by_feed_url:
                    add_feed(result.feed_url, method="itunes_search", query=query)
                elif len(candidates) < max_feeds:
                    add_feed(result.feed_url, method="itunes_search", query=query)
        return candidates[:max_feeds]

    # Main execution -------------------------------------------------------

    async def execute(self, task: AgentTask) -> AgentResult:
        options = self._parse_payload(task.payload)
        skipped: list[dict[str, Any]] = []
        stored_sources: list[dict[str, Any]] = []
        episodes_output: list[dict[str, Any]] = []
        next_tasks: list[NextTask] = []
        next_task_keys: list[str] = []
        feeds_fetched = 0
        feeds_attempted = 0
        episodes_created = 0

        def register_next_task(task: NextTask) -> None:
            if task.idempotency_key in next_task_keys:
                return
            next_task_keys.append(task.idempotency_key)
            next_tasks.append(task)

        async with build_http_client(self.settings) as client:
            candidates = await self._collect_candidates(client, options, skipped)
            seeds = options["feed_urls"] + options["show_urls"]
            if not seeds:
                candidates = candidates[: options["max_feeds"]]

            for candidate in candidates:
                feeds_attempted += 1
                try:
                    resource = await fetch_limited(
                        client,
                        candidate.feed_url,
                        max_bytes=self.settings.discovery_max_feed_bytes,
                    )
                    parsed: ParsedFeed = parse_feed(resource.content, resource.final_url)
                except DiscoveryError as exc:
                    skipped.append(
                        {
                            "feed_url": candidate.feed_url,
                            "reason": "feed_fetch_or_parse_failed",
                            "detail": str(exc)[:300],
                        }
                    )
                    continue
                except Exception as exc:  # noqa: BLE001 - malformed feeds are skipped, not fatal
                    skipped.append(
                        {
                            "feed_url": candidate.feed_url,
                            "reason": "feed_parse_error",
                            "detail": f"{type(exc).__name__}: {exc}"[:300],
                        }
                    )
                    continue

                feeds_fetched += 1
                if parsed.language != "en":
                    skipped.append(
                        {
                            "feed_url": parsed.feed_url,
                            "name": parsed.title,
                            "reason": "not_verified_english",
                            "language": parsed.raw_language,
                        }
                    )
                    continue

                candidates_for_license: list[FeedLicenseCandidate] = list(
                    parsed.license_candidates
                )
                show_page_url = candidate.show_url or parsed.site_url
                inspection: PageInspection | None = None
                if show_page_url:
                    try:
                        inspection = await inspect_show_page(
                            client,
                            show_page_url,
                            self.settings,
                            expected_title=parsed.title,
                        )
                    except DiscoveryError as exc:
                        skipped.append(
                            {
                                "feed_url": parsed.feed_url,
                                "reason": "show_page_inspection_failed",
                                "detail": str(exc)[:300],
                            }
                        )
                inspected_pages: list[str] = []
                if inspection is not None:
                    candidates_for_license.extend(inspection.license_candidates)
                    inspected_pages = list(inspection.fetched_pages)
                    if inspection.page_url:
                        show_page_url = inspection.page_url
                chosen = choose_license_candidate(candidates_for_license)
                if chosen is None:
                    skipped.append(
                        {
                            "feed_url": parsed.feed_url,
                            "name": parsed.title,
                            "reason": "no_license_evidence",
                        }
                    )
                    continue

                # License notes describe the shared license itself. Source-specific
                # evidence (URL, excerpt, kind) lives on the source row so another
                # show using the same license can never read another show's evidence.
                license_id = self.gate.upsert_license(
                    chosen.license,
                    notes=chosen.license.name,
                )
                evidence_url = chosen.evidence.evidence_url
                rights_notes = (
                    f"{chosen.license.name} — {chosen.evidence.excerpt}"
                )[:1000]
                discovery_evidence = {
                    "researcher_task_id": task.id,
                    "researcher_attempt": task.attempt,
                    "discovery_methods": candidate.discovery_methods,
                    "discovery_queries": candidate.queries,
                    "feed_url": parsed.feed_url,
                    "feed_requested_url": candidate.feed_url,
                    "show_page_url": show_page_url,
                    "inspected_pages": inspected_pages,
                    "evidence_kind": chosen.evidence.kind,
                    "evidence_url": evidence_url,
                    "evidence_excerpt": chosen.evidence.excerpt,
                    "license_url": chosen.evidence.license_url,
                    "license_key": chosen.license.key,
                    "license_spdx_id": chosen.license.spdx_id,
                    "all_detected_licenses": sorted(
                        {item.license.key for item in candidates_for_license}
                    ),
                    "feed_copyright": parsed.copyright,
                    "feed_language": parsed.raw_language,
                    "fetched_at": to_iso(utc_now()),
                }
                source_upsert = upsert_source(
                    self.database,
                    name=parsed.title,
                    feed_url=parsed.feed_url,
                    site_url=show_page_url or parsed.site_url,
                    description=parsed.description,
                    license_id=license_id,
                    evidence_url=evidence_url,
                    rights_notes=rights_notes,
                    discovery_evidence=discovery_evidence,
                )
                stored_sources.append(
                    {
                        "source_id": source_upsert.source_id,
                        "parsed": parsed,
                        "created": source_upsert.created,
                        "license": chosen.license,
                        "show_page_url": show_page_url or parsed.site_url,
                        "license_reusable": bool(
                            chosen.license.commercial_use_allowed
                            and chosen.license.derivatives_allowed
                        ),
                        "evidence": chosen.evidence,
                        "gate_task_keys": [],
                        "episodes_selected": 0,
                    }
                )

        if feeds_attempted > 0 and feeds_fetched == 0:
            detail = skipped[0]["detail"] if skipped and "detail" in skipped[0] else "unknown error"
            raise DiscoveryError(f"Researcher could not fetch any candidate feed: {detail}")

        # Select episodes from reusable-looking sources first; restrictive sources
        # are still stored and sent to the rights gate for an explicit refusal audit.
        ordered_sources = sorted(stored_sources, key=lambda entry: not entry["license_reusable"])
        remaining_episodes = options["max_episodes"]
        for entry in ordered_sources:
            parsed = entry["parsed"]
            source_id = entry["source_id"]
            selected_episodes: list[FeedEpisode] = []
            if entry["license_reusable"] and remaining_episodes > 0:
                selected_episodes = self._select_episodes(
                    parsed.episodes,
                    min_seconds=options["min_episode_seconds"],
                    max_seconds=options["max_episode_seconds"],
                    limit=remaining_episodes,
                )
            entry["episodes_selected"] = len(selected_episodes)
            remaining_episodes -= len(selected_episodes)

            for episode in selected_episodes:
                episode_upsert = upsert_episode(
                    self.database,
                    source_id=source_id,
                    episode=episode,
                    feed_url=parsed.feed_url,
                )
                key = f"rights_check:podcast:{episode_upsert.podcast_id}"
                register_next_task(
                    NextTask(
                        agent_name="rights_gate",
                        idempotency_key=key,
                        payload={
                            "source_id": source_id,
                            "podcast_id": episode_upsert.podcast_id,
                        },
                        priority=10,
                    )
                )
                entry["gate_task_keys"].append(key)
                episodes_output.append(
                    {
                        "podcast_id": episode_upsert.podcast_id,
                        "source_id": source_id,
                        "title": episode.title,
                        "external_id": episode.external_id,
                        "media_url": episode.media_url,
                        "duration_ms": episode.duration_ms,
                        "published_at": episode.published_at,
                        "created": episode_upsert.created,
                        "rights_gate_task_key": key,
                    }
                )
                if episode_upsert.created:
                    episodes_created += 1

            if not selected_episodes:
                key = f"rights_check:source:{source_id}"
                register_next_task(
                    NextTask(
                        agent_name="rights_gate",
                        idempotency_key=key,
                        payload={"source_id": source_id},
                        priority=5,
                    )
                )
                entry["gate_task_keys"].append(key)

        sources_output: list[dict[str, Any]] = []
        for entry in stored_sources:
            parsed = entry["parsed"]
            chosen = entry["license"]
            source_id = entry["source_id"]
            with self.database.connection() as conn:
                source_row = conn.execute(
                    "SELECT rights_status FROM sources WHERE id = ?",
                    (source_id,),
                ).fetchone()
            sources_output.append(
                {
                    "source_id": source_id,
                    "name": parsed.title,
                    "feed_url": parsed.feed_url,
                    "show_page_url": entry["show_page_url"],
                    "created": entry["created"],
                    "license": {
                        "key": chosen.key,
                        "name": chosen.name,
                        "spdx_id": chosen.spdx_id,
                        "commercial_use_allowed": chosen.commercial_use_allowed,
                        "derivatives_allowed": chosen.derivatives_allowed,
                        "share_alike_required": chosen.share_alike_required,
                    },
                    "evidence_kind": entry["evidence"].kind,
                    "evidence_url": entry["evidence"].evidence_url,
                    "evidence_excerpt": entry["evidence"].excerpt,
                    "rights_status": source_row["rights_status"] if source_row else "pending",
                    "episodes_in_feed": len(parsed.episodes),
                    "episodes_selected": entry["episodes_selected"],
                    "gate_task_keys": entry["gate_task_keys"],
                }
            )

        metrics = {
            "feeds_attempted": feeds_attempted,
            "feeds_fetched": feeds_fetched,
            "sources_stored": len(sources_output),
            "episodes_stored": len(episodes_output),
            "episodes_created": episodes_created,
            "next_tasks": len(next_tasks),
        }
        output = {
            "status": "completed",
            "queries_used": options["queries"],
            "feed_urls_requested": options["feed_urls"],
            "show_urls_requested": options["show_urls"],
            "selection": {
                "max_episodes": options["max_episodes"],
                "min_episode_seconds": options["min_episode_seconds"],
                "max_episode_seconds": options["max_episode_seconds"],
            },
            "feeds_attempted": feeds_attempted,
            "feeds_fetched": feeds_fetched,
            "feeds_skipped": len(skipped),
            "skipped": skipped[:60],
            "sources": sources_output,
            "episodes": episodes_output,
            "next_task_keys": next_task_keys,
        }
        notes = (
            f"Fetched {feeds_fetched} feed(s): stored {len(sources_output)} source(s) and "
            f"{len(episodes_output)} episode(s); enqueued {len(next_tasks)} rights-gate task(s)."
        )
        return AgentResult(
            output=output,
            metrics=metrics,
            notes=notes[:2000],
            next_tasks=next_tasks,
        )
