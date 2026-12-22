from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest

from shorts_factory.agents.base import AgentTask
from shorts_factory.agents.rights_gate import RightsGateAgent
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.licenses import match_license
from shorts_factory.research import (
    FeedLicenseCandidate,
    LicenseEvidence,
    choose_license_candidate,
    parse_feed,
    upsert_source,
)
from shorts_factory.rights import RightsGate

RSS_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
     xmlns:podcast="https://podcastindex.org/namespace/1.0">
  <channel>
    <title>{title}</title>
    <link>https://example.com/show</link>
    <language>en-us</language>
    <description>{description}</description>
    <copyright>{copyright}</copyright>
    {license_tag}
    <item>
      <title>Episode 1: Testing</title>
      <guid>episode-1-guid</guid>
      <link>https://example.com/show/episode-1</link>
      <pubDate>Mon, 01 Dec 2025 10:00:00 GMT</pubDate>
      <description>Short episode description.</description>
      <enclosure url="https://example.com/audio/episode-1.mp3" type="audio/mpeg" length="12345" />
      <itunes:duration>00:42:07</itunes:duration>
    </item>
    <item>
      <title>Video only</title>
      <guid>video-only</guid>
      <enclosure url="https://example.com/audio/episode-2.mp4" type="video/mp4" />
    </item>
    <item>
      <title>No audio</title>
      <guid>no-audio</guid>
      <description>Missing enclosure.</description>
    </item>
  </channel>
</rss>
"""


def _feed_xml(
    *,
    title: str = "Example Show",
    description: str = "A show about testing.",
    copyright_text: str = "",
    license_tag: str = "",
) -> str:
    return RSS_TEMPLATE.format(
        title=title,
        description=description,
        copyright=copyright_text,
        license_tag=license_tag,
    )


def test_parse_feed_extracts_language_episode_and_podcast_license_tag() -> None:
    xml = _feed_xml(
        license_tag=(
            '<podcast:license url="https://creativecommons.org/licenses/by/4.0/">'
            "cc-by-4.0</podcast:license>"
        ),
        copyright_text="CC BY 4.0",
    )
    parsed = parse_feed(xml, "https://example.com/feed.xml")
    assert parsed.title == "Example Show"
    assert parsed.language == "en"
    assert parsed.raw_language == "en-us"
    assert parsed.site_url == "https://example.com/show"
    assert len(parsed.episodes) == 1
    episode = parsed.episodes[0]
    assert episode.external_id == "episode-1-guid"
    assert episode.title == "Episode 1: Testing"
    assert episode.media_url == "https://example.com/audio/episode-1.mp3"
    assert episode.duration_ms == 42 * 60_000 + 7_000
    assert episode.published_at == "2025-12-01T10:00:00.000Z"
    chosen = choose_license_candidate(parsed.license_candidates)
    assert chosen is not None
    assert chosen.license.key == "cc-by-4.0"
    assert chosen.evidence.kind == "feed_license_tag"
    assert chosen.evidence.evidence_url == "https://example.com/feed.xml"
    assert chosen.evidence.license_url == "https://creativecommons.org/licenses/by/4.0/"


def test_parse_feed_detects_license_in_copyright_and_restrictive_description() -> None:
    copyright_only = parse_feed(
        _feed_xml(copyright_text="© Example. Creative Commons Attribution 4.0 International"),
        "https://example.com/feed.xml",
    )
    chosen = choose_license_candidate(copyright_only.license_candidates)
    assert chosen is not None
    assert chosen.license.key == "cc-by-4.0"
    assert chosen.evidence.kind == "feed_copyright"

    no_license = parse_feed(
        _feed_xml(copyright_text="All rights reserved."),
        "https://example.com/feed.xml",
    )
    assert choose_license_candidate(no_license.license_candidates) is None

    restrictive = parse_feed(
        _feed_xml(copyright_text="© Example — Licensed CC BY-NC-ND 4.0"),
        "https://example.com/feed.xml",
    )
    chosen_restrictive = choose_license_candidate(restrictive.license_candidates)
    assert chosen_restrictive is not None
    assert chosen_restrictive.license.key == "cc-by-nc-nd-4.0"
    assert chosen_restrictive.license.commercial_use_allowed is False
    assert chosen_restrictive.license.derivatives_allowed is False


def test_parse_feed_rejects_non_rss_documents() -> None:
    from shorts_factory.research import FeedParseError

    with pytest.raises(FeedParseError):
        parse_feed("<html><body>Not a feed</body></html>", "https://example.com/feed.xml")
    with pytest.raises(FeedParseError):
        parse_feed("<not xml", "https://example.com/feed.xml")


def _insert_source(conn: sqlite3.Connection, **overrides: Any) -> int:
    values: dict[str, Any] = {
        "name": "Example Show",
        "platform": "rss",
        "url": "https://example.com/feed.xml",
        "language": "en",
        "license_id": None,
        "rights_status": "pending",
        "rights_evidence_url": None,
        "rights_notes": None,
        "active": 1,
    }
    values.update(overrides)
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    cursor = conn.execute(
        f"INSERT INTO sources ({columns}) VALUES ({placeholders})",
        tuple(values.values()),
    )
    assert cursor.lastrowid is not None
    return int(cursor.lastrowid)


def _insert_podcast(conn: sqlite3.Connection, source_id: int) -> int:
    cursor = conn.execute(
        """
        INSERT INTO podcasts (
            source_id, external_id, title, webpage_url, media_url, language, status
        )
        VALUES (?, 'episode-1', 'Episode 1', 'https://example.com/ep', 'https://example.com/a.mp3',
                'en', 'discovered')
        """,
        (source_id,),
    )
    assert cursor.lastrowid is not None
    return int(cursor.lastrowid)


@pytest.mark.asyncio
async def test_rights_gate_agent_refuses_and_enqueues_ingestion_only_when_allowed(
    database: Database, settings: Settings
) -> None:
    gate = RightsGate(database)
    definition = match_license("CC BY 4.0")
    assert definition is not None
    candidate = choose_license_candidate(
        [
            FeedLicenseCandidate(
                license=definition,
                evidence=LicenseEvidence(
                    kind="show_page",
                    evidence_url="https://example.com/about",
                    excerpt="Licensed CC BY 4.0",
                ),
            )
        ]
    )
    assert candidate is not None
    license_id = gate.upsert_license(candidate.license)

    with database.connection() as conn:
        allowed_source = _insert_source(
            conn,
            license_id=license_id,
            rights_evidence_url="https://example.com/about",
            rights_notes="CC BY 4.0 statement",
        )
        allowed_podcast = _insert_podcast(conn, allowed_source)
        refused_source = _insert_source(
            conn,
            url="https://example.com/unlicensed-feed.xml",
            rights_notes=None,
        )
        refused_podcast = _insert_podcast(conn, refused_source)

    agent = RightsGateAgent(database, settings)
    allowed_task = AgentTask(
        id=1,
        pipeline_run_id=None,
        stage="rights_check",
        agent_name="rights_gate",
        idempotency_key=f"rights_check:podcast:{allowed_podcast}",
        attempt=1,
        max_attempts=3,
        payload={"source_id": allowed_source, "podcast_id": allowed_podcast},
    )
    allowed_result = await agent.execute(allowed_task)
    assert allowed_result.output["allowed"] is True
    assert allowed_result.output["status"] == "allowed"
    assert [task.agent_name for task in allowed_result.next_tasks] == ["ingestor"]
    assert allowed_result.next_tasks[0].idempotency_key == f"ingest:podcast:{allowed_podcast}"
    assert allowed_result.next_tasks[0].payload == {"podcast_id": allowed_podcast}

    refused_task = AgentTask(
        id=2,
        pipeline_run_id=None,
        stage="rights_check",
        agent_name="rights_gate",
        idempotency_key=f"rights_check:podcast:{refused_podcast}",
        attempt=1,
        max_attempts=3,
        payload={"source_id": refused_source, "podcast_id": refused_podcast},
    )
    refused_result = await agent.execute(refused_task)
    assert refused_result.output["allowed"] is False
    assert refused_result.output["status"] == "refused"
    assert refused_result.next_tasks == []
    reason_codes = {reason["code"] for reason in refused_result.output["reasons"]}
    assert "missing_license" in reason_codes

    with database.connection() as conn:
        allowed_row = conn.execute(
            "SELECT * FROM podcasts WHERE id = ?", (allowed_podcast,)
        ).fetchone()
        refused_row = conn.execute(
            "SELECT * FROM podcasts WHERE id = ?", (refused_podcast,)
        ).fetchone()
        checks = conn.execute("SELECT * FROM rights_checks ORDER BY id").fetchall()
    assert allowed_row["status"] == "approved"
    assert refused_row["status"] == "rejected"
    assert [(row["allowed"], row["checked_by"]) for row in checks] == [
        (1, "rights_gate"),
        (0, "rights_gate"),
    ]
    assert json.loads(checks[1]["reasons_json"])[0]["code"] in reason_codes


def test_upsert_source_persists_site_url_and_license_evidence(database: Database) -> None:
    gate = RightsGate(database)
    definition = match_license("CC BY 4.0")
    assert definition is not None
    license_id = gate.upsert_license(definition, notes=definition.name)
    evidence = {
        "evidence_kind": "about_page",
        "evidence_url": "https://example.com/about",
        "evidence_excerpt": "all recordings are CC BY 4.0",
    }
    created = upsert_source(
        database,
        name="Example Show",
        feed_url="https://example.com/feed.xml",
        site_url="https://example.com/show",
        description="A show about testing.",
        license_id=license_id,
        evidence_url="https://example.com/about",
        rights_notes="CC BY 4.0 statement",
        discovery_evidence=evidence,
    )
    assert created.created is True
    with database.connection() as conn:
        row = conn.execute("SELECT * FROM sources WHERE id = ?", (created.source_id,)).fetchone()
    assert row["site_url"] == "https://example.com/show"
    assert row["license_id"] == license_id
    assert row["rights_evidence_url"] == "https://example.com/about"
    assert row["rights_notes"] == "CC BY 4.0 statement"
    assert json.loads(row["discovery_evidence_json"]) == evidence
    assert row["rights_status"] == "pending"

    updated = upsert_source(
        database,
        name="Example Show",
        feed_url="https://example.com/feed.xml",
        site_url=None,
        description="A show about testing.",
        license_id=license_id,
        evidence_url="https://example.com/about",
        rights_notes="CC BY 4.0 statement",
        discovery_evidence=evidence,
    )
    assert updated.created is False
    assert updated.source_id == created.source_id
    with database.connection() as conn:
        row = conn.execute(
            "SELECT site_url FROM sources WHERE id = ?", (created.source_id,)
        ).fetchone()
    assert row["site_url"] == "https://example.com/show"
