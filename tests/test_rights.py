from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest

from shorts_factory.agents.base import AgentTask, PermanentAgentError
from shorts_factory.agents.transcriber import TranscriberAgent
from shorts_factory.database import Database
from shorts_factory.licenses import match_license
from shorts_factory.rights import RightsGate


def _insert_source(conn: sqlite3.Connection, **overrides: Any) -> int:
    values: dict[str, Any] = {
        "name": "Test Source",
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


def _insert_podcast(conn: sqlite3.Connection, source_id: int, **overrides: Any) -> int:
    values: dict[str, Any] = {
        "source_id": source_id,
        "external_id": "episode-1",
        "title": "Episode One",
        "webpage_url": "https://example.com/episode-1",
        "media_url": "https://example.com/audio/episode-1.mp3",
        "status": "discovered",
        "language": "en",
    }
    values.update(overrides)
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    cursor = conn.execute(
        f"INSERT INTO podcasts ({columns}) VALUES ({placeholders})",
        tuple(values.values()),
    )
    assert cursor.lastrowid is not None
    return int(cursor.lastrowid)


def _license_id(gate: RightsGate, text: str = "CC BY 4.0") -> int:
    definition = match_license(text)
    assert definition is not None
    return gate.upsert_license(definition)


def test_gate_allows_reusable_license_and_records_every_evaluation(
    database: Database,
) -> None:
    gate = RightsGate(database)
    license_id = _license_id(gate)
    with database.connection() as conn:
        source_id = _insert_source(
            conn,
            license_id=license_id,
            rights_evidence_url="https://example.com/about",
            rights_notes="CC BY 4.0 — recordings are licensed under CC BY 4.0",
            discovery_evidence_json=json.dumps(
                {
                    "evidence_kind": "about_page",
                    "evidence_url": "https://example.com/about",
                    "evidence_excerpt": "all recordings are CC BY 4.0",
                }
            ),
        )
        podcast_id = _insert_podcast(conn, source_id)

    first = gate.evaluate(source_id, podcast_id=podcast_id, checked_by="test-suite")
    assert first.allowed is True
    assert first.reasons == []
    assert first.check_id > 0
    assert first.policy_version == "rights-gate-v1"

    with database.connection() as conn:
        source = conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
        podcast = conn.execute("SELECT * FROM podcasts WHERE id = ?", (podcast_id,)).fetchone()
        check = conn.execute(
            "SELECT * FROM rights_checks WHERE id = ?", (first.check_id,)
        ).fetchone()
    assert source["rights_status"] == "verified"
    assert source["rights_verified_at"] is not None
    assert podcast["status"] == "approved"
    assert check["allowed"] == 1
    assert check["checked_by"] == "test-suite"
    assert json.loads(check["reasons_json"]) == []
    evidence = json.loads(check["evidence_json"])
    assert evidence["source"]["id"] == source_id
    assert evidence["license"]["spdx_id"] == "CC-BY-4.0"
    assert evidence["podcast"]["id"] == podcast_id

    second = gate.evaluate(source_id, podcast_id=podcast_id, checked_by="test-suite")
    assert second.allowed is True
    checks = gate.list_checks(source_id=source_id)
    assert [item["id"] for item in checks] == [second.check_id, first.check_id]
    assert all(item["allowed"] for item in checks)


def test_gate_refuses_missing_license_evidence_even_if_status_was_marked_verified(
    database: Database,
) -> None:
    gate = RightsGate(database)
    with database.connection() as conn:
        source_id = _insert_source(
            conn,
            license_id=None,
            rights_status="verified",
            rights_evidence_url=None,
            rights_notes=None,
        )
        podcast_id = _insert_podcast(conn, source_id)

    result = gate.evaluate(source_id, podcast_id=podcast_id, checked_by="test-suite")
    assert result.allowed is False
    codes = [reason.code for reason in result.reasons]
    assert "missing_license" in codes
    assert "missing_evidence_url" in codes
    assert "missing_license_terms" in codes

    with database.connection() as conn:
        source = conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
        podcast = conn.execute("SELECT * FROM podcasts WHERE id = ?", (podcast_id,)).fetchone()
        check = conn.execute(
            "SELECT * FROM rights_checks WHERE id = ?", (result.check_id,)
        ).fetchone()
    assert source["rights_status"] == "rejected"
    assert source["rights_verified_at"] is None
    assert podcast["status"] == "rejected"
    assert check["allowed"] == 0
    stored_reasons = json.loads(check["reasons_json"])
    assert {item["code"] for item in stored_reasons} == set(codes)
    evidence = json.loads(check["evidence_json"])
    assert evidence["license"] is None
    assert evidence["reasons"][0]["code"] in codes
    refused = gate.list_checks(source_id=source_id, allowed=False)
    assert len(refused) == 1
    assert refused[0]["allowed"] is False


@pytest.mark.parametrize(
    ("license_text", "expected_codes"),
    [
        ("CC BY-NC 4.0", {"commercial_use_not_allowed"}),
        ("CC BY-ND 4.0", {"derivatives_not_allowed"}),
        ("CC BY-NC-ND 4.0", {"commercial_use_not_allowed", "derivatives_not_allowed"}),
    ],
)
def test_gate_refuses_noncommercial_and_noderiv_licenses(
    database: Database,
    license_text: str,
    expected_codes: set[str],
) -> None:
    gate = RightsGate(database)
    license_id = _license_id(gate, license_text)
    with database.connection() as conn:
        source_id = _insert_source(
            conn,
            url=f"https://example.com/feed-{license_id}.xml",
            license_id=license_id,
            rights_evidence_url="https://example.com/license",
            rights_notes="Recorded license statement",
        )
    result = gate.evaluate(source_id, checked_by="test-suite")
    assert result.allowed is False
    assert {reason.code for reason in result.reasons} == expected_codes
    with database.connection() as conn:
        source = conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
    assert source["rights_status"] == "rejected"


def test_gate_refuses_invalid_evidence_url_missing_terms_inactive_and_wrong_episode(
    database: Database,
) -> None:
    gate = RightsGate(database)
    license_id = _license_id(gate)
    with database.connection() as conn:
        invalid_url_source = _insert_source(
            conn,
            url="https://example.com/invalid-url",
            license_id=license_id,
            rights_evidence_url="ftp://example.com/license",
            rights_notes="CC BY 4.0 statement",
        )
        missing_terms_source = _insert_source(
            conn,
            url="https://example.com/missing-terms",
            license_id=license_id,
            rights_evidence_url="https://example.com/license",
            rights_notes=None,
        )
        inactive_source = _insert_source(
            conn,
            url="https://example.com/inactive",
            license_id=license_id,
            rights_evidence_url="https://example.com/license",
            rights_notes="CC BY 4.0 statement",
            active=0,
        )
        owner_source = _insert_source(
            conn,
            url="https://example.com/owner",
            license_id=license_id,
            rights_evidence_url="https://example.com/license",
            rights_notes="CC BY 4.0 statement",
        )
        foreign_podcast = _insert_podcast(conn, owner_source)

    invalid_result = gate.evaluate(invalid_url_source)
    assert {reason.code for reason in invalid_result.reasons} == {"invalid_evidence_url"}

    missing_terms_result = gate.evaluate(missing_terms_source)
    assert {reason.code for reason in missing_terms_result.reasons} == {"missing_license_terms"}

    inactive_result = gate.evaluate(inactive_source)
    assert {reason.code for reason in inactive_result.reasons} == {"source_inactive"}

    # The podcast belongs to owner_source, so evaluating it against another source must fail.
    mismatch = gate.evaluate(inactive_source, podcast_id=foreign_podcast)
    mismatch_codes = {reason.code for reason in mismatch.reasons}
    assert "podcast_source_mismatch" in mismatch_codes
    assert "source_inactive" in mismatch_codes
    with database.connection() as conn:
        owner = conn.execute("SELECT * FROM sources WHERE id = ?", (owner_source,)).fetchone()
    assert owner["rights_status"] == "pending"


def test_gate_can_verify_after_evidence_is_fixed_and_keeps_both_audits(
    database: Database,
) -> None:
    gate = RightsGate(database)
    with database.connection() as conn:
        source_id = _insert_source(conn)
    refused = gate.evaluate(source_id, checked_by="test-suite")
    assert refused.allowed is False

    license_id = _license_id(gate, "CC BY-SA 4.0")
    with database.connection() as conn:
        conn.execute(
            """
            UPDATE sources
            SET license_id = ?, rights_evidence_url = ?, rights_notes = ?
            WHERE id = ?
            """,
            (license_id, "https://example.com/license", "CC BY-SA 4.0 statement", source_id),
        )
    allowed = gate.evaluate(source_id, checked_by="test-suite")
    assert allowed.allowed is True
    checks = gate.list_checks(source_id=source_id)
    assert [item["allowed"] for item in checks] == [True, False]
    with database.connection() as conn:
        source = conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
    assert source["rights_status"] == "verified"
    assert source["rights_verified_at"] is not None


def test_upsert_license_is_idempotent(database: Database) -> None:
    gate = RightsGate(database)
    first = _license_id(gate, "CC BY-SA 4.0")
    second = _license_id(gate, "CC BY-SA 4.0")
    assert first == second
    with database.connection() as conn:
        row = conn.execute("SELECT * FROM licenses WHERE id = ?", (first,)).fetchone()
    assert row["spdx_id"] == "CC-BY-SA-4.0"
    assert row["commercial_use_allowed"] == 1
    assert row["derivatives_allowed"] == 1
    assert row["share_alike_required"] == 1


@pytest.mark.asyncio
async def test_transcriber_agent_refuses_unlicensed_episode_before_ingestion(
    database: Database, settings: Any
) -> None:
    with database.connection() as conn:
        source_id = _insert_source(conn)
        podcast_id = _insert_podcast(conn, source_id)

    class _MustNotRun:
        async def ingest(self, _podcast_id: int) -> Any:
            raise AssertionError("ingestion must not run when the gate refuses")

        def transcribe(self, _podcast_id: int) -> Any:
            raise AssertionError("transcription must not run when the gate refuses")

    agent = TranscriberAgent(database, settings)
    agent.ingestor = _MustNotRun()  # type: ignore[assignment]
    agent.transcription = _MustNotRun()  # type: ignore[assignment]
    task = AgentTask(
        id=1,
        pipeline_run_id=None,
        stage="transcription",
        agent_name="transcriber",
        idempotency_key=f"transcribe:podcast:{podcast_id}",
        attempt=1,
        max_attempts=3,
        payload={"podcast_id": podcast_id},
    )

    with pytest.raises(PermanentAgentError, match="Rights gate refused"):
        await agent.execute(task)

    with database.connection() as conn:
        podcast = conn.execute("SELECT * FROM podcasts WHERE id = ?", (podcast_id,)).fetchone()
        check = conn.execute(
            "SELECT * FROM rights_checks WHERE podcast_id = ? ORDER BY id DESC",
            (podcast_id,),
        ).fetchone()
    assert podcast["status"] == "rejected"
    assert check is not None
    assert check["allowed"] == 0
    assert "missing_license" in {
        item["code"] for item in json.loads(check["reasons_json"])
    }
