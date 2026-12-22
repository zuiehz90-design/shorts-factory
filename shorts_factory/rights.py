"""Deterministic rights gate.

The gate is the only authority on whether a source or episode may be ingested
and transcribed. It re-reads the license record and the recorded evidence from
SQLite on every evaluation; ``sources.rights_status`` and
``discovery_evidence_json`` are never trusted as a shortcut. Every evaluation,
allowed or refused, appends an immutable row to ``rights_checks`` with
structured reasons so a refusal can always be explained later.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict

from shorts_factory.clock import to_iso, utc_now
from shorts_factory.database import Database
from shorts_factory.licenses import LicenseDefinition

RIGHTS_POLICY_VERSION = "rights-gate-v1"


class SourceNotFoundError(LookupError):
    """Raised when a gate evaluation references a missing source."""


class RightsReason(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    message: str


class RightsCheckResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    check_id: int
    source_id: int
    podcast_id: int | None
    allowed: bool
    reasons: list[RightsReason]
    policy_version: str
    checked_by: str
    checked_at: str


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
        return {"unparsed": raw[:2000]}
    return parsed if isinstance(parsed, dict) else {"value": parsed}


def _valid_http_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


class RightsGate:
    """Evaluate and record license eligibility for sources and episodes."""

    def __init__(self, database: Database) -> None:
        self.database = database

    # License and evidence persistence ------------------------------------

    def upsert_license(
        self,
        definition: LicenseDefinition,
        *,
        notes: str | None = None,
        attribution_text: str | None = None,
    ) -> int:
        """Insert or update a normalized license row; returns its id."""
        now_iso = to_iso(utc_now())
        flags = (
            int(definition.commercial_use_allowed),
            int(definition.derivatives_allowed),
            int(definition.attribution_required),
            int(definition.share_alike_required),
        )
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = None
                if definition.spdx_id:
                    row = conn.execute(
                        "SELECT id FROM licenses WHERE spdx_id = ?", (definition.spdx_id,)
                    ).fetchone()
                if row is None:
                    row = conn.execute(
                        "SELECT id FROM licenses WHERE name = ? AND license_type = ?",
                        (definition.name, definition.license_type),
                    ).fetchone()
                if row is not None:
                    license_id = int(row["id"])
                    conn.execute(
                        """
                        UPDATE licenses
                        SET name = ?,
                            spdx_id = ?,
                            license_type = ?,
                            url = ?,
                            commercial_use_allowed = ?,
                            derivatives_allowed = ?,
                            attribution_required = ?,
                            share_alike_required = ?,
                            notes = COALESCE(?, notes),
                            attribution_text = COALESCE(?, attribution_text),
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            definition.name,
                            definition.spdx_id,
                            definition.license_type,
                            definition.url,
                            *flags,
                            notes,
                            attribution_text,
                            now_iso,
                            license_id,
                        ),
                    )
                else:
                    cursor = conn.execute(
                        """
                        INSERT INTO licenses (
                            name, spdx_id, license_type, url,
                            commercial_use_allowed, derivatives_allowed,
                            attribution_required, share_alike_required,
                            attribution_text, notes, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            definition.name,
                            definition.spdx_id,
                            definition.license_type,
                            definition.url,
                            *flags,
                            attribution_text,
                            notes,
                            now_iso,
                            now_iso,
                        ),
                    )
                    assert cursor.lastrowid is not None
                    license_id = int(cursor.lastrowid)
                conn.execute("COMMIT")
                return license_id
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    # Gate evaluation ------------------------------------------------------

    def evaluate(
        self,
        source_id: int,
        *,
        podcast_id: int | None = None,
        checked_by: str = "rights_gate",
    ) -> RightsCheckResult:
        """Evaluate a source (and optionally an episode) against gate policy.

        Persists a ``rights_checks`` audit row and updates ``sources`` (and the
        episode's status when applicable) inside one transaction.
        """
        now = utc_now()
        now_iso = to_iso(now)
        checked_at = now
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                source = conn.execute(
                    "SELECT * FROM sources WHERE id = ?", (source_id,)
                ).fetchone()
                if source is None:
                    raise SourceNotFoundError(f"Source {source_id} was not found.")

                reasons: list[RightsReason] = []
                license_row: sqlite3.Row | None = None
                license_payload: dict[str, Any] | None = None
                if source["license_id"] is None:
                    reasons.append(
                        RightsReason(
                            code="missing_license",
                            message="Source has no recorded license_id.",
                        )
                    )
                else:
                    license_row = conn.execute(
                        "SELECT * FROM licenses WHERE id = ?", (source["license_id"],)
                    ).fetchone()
                    if license_row is None:
                        reasons.append(
                            RightsReason(
                                code="missing_license_record",
                                message=(
                                    f"License {source['license_id']} referenced by the source "
                                    "does not exist."
                                ),
                            )
                        )
                    else:
                        license_payload = {
                            "id": int(license_row["id"]),
                            "name": license_row["name"],
                            "spdx_id": license_row["spdx_id"],
                            "license_type": license_row["license_type"],
                            "url": license_row["url"],
                            "commercial_use_allowed": bool(license_row["commercial_use_allowed"]),
                            "derivatives_allowed": bool(license_row["derivatives_allowed"]),
                            "attribution_required": bool(license_row["attribution_required"]),
                            "share_alike_required": bool(license_row["share_alike_required"]),
                        }
                        if not license_row["commercial_use_allowed"]:
                            reasons.append(
                                RightsReason(
                                    code="commercial_use_not_allowed",
                                    message=(
                                        f"License '{license_row['name']}' does not allow "
                                        "commercial use."
                                    ),
                                )
                            )
                        if not license_row["derivatives_allowed"]:
                            reasons.append(
                                RightsReason(
                                    code="derivatives_not_allowed",
                                    message=(
                                        f"License '{license_row['name']}' does not allow "
                                        "derivative works (editing, captions, re-framing)."
                                    ),
                                )
                            )

                if not source["active"]:
                    reasons.append(
                        RightsReason(
                            code="source_inactive",
                            message="Source is marked inactive and cannot be used.",
                        )
                    )

                evidence_url = (source["rights_evidence_url"] or "").strip()
                if not evidence_url:
                    reasons.append(
                        RightsReason(
                            code="missing_evidence_url",
                            message="No license evidence URL is recorded for this source.",
                        )
                    )
                elif not _valid_http_url(evidence_url):
                    reasons.append(
                        RightsReason(
                            code="invalid_evidence_url",
                            message=(
                                f"License evidence URL is not a valid HTTP(S) URL: {evidence_url!r}"
                            ),
                        )
                    )

                discovery_evidence = _load_json_object(source["discovery_evidence_json"])
                terms_candidates: list[str | None] = [
                    source["rights_notes"],
                    discovery_evidence.get("evidence_excerpt")
                    if isinstance(discovery_evidence.get("evidence_excerpt"), str)
                    else None,
                    discovery_evidence.get("terms")
                    if isinstance(discovery_evidence.get("terms"), str)
                    else None,
                    license_row["notes"] if license_row is not None else None,
                ]
                if not any(
                    isinstance(candidate, str) and candidate.strip()
                    for candidate in terms_candidates
                ):
                    reasons.append(
                        RightsReason(
                            code="missing_license_terms",
                            message=(
                                "No recorded license terms or quoted evidence excerpt "
                                "accompanies the license."
                            ),
                        )
                    )

                podcast_row: sqlite3.Row | None = None
                if podcast_id is not None:
                    podcast_row = conn.execute(
                        "SELECT * FROM podcasts WHERE id = ?", (podcast_id,)
                    ).fetchone()
                    if podcast_row is None:
                        reasons.append(
                            RightsReason(
                                code="missing_podcast",
                                message=(
                                    f"Podcast {podcast_id} referenced by the task was not found."
                                ),
                            )
                        )
                    elif int(podcast_row["source_id"]) != int(source_id):
                        reasons.append(
                            RightsReason(
                                code="podcast_source_mismatch",
                                message=(
                                    f"Podcast {podcast_id} belongs to source "
                                    f"{podcast_row['source_id']}, not source {source_id}."
                                ),
                            )
                        )

                allowed = not reasons
                evidence_snapshot = {
                    "policy_version": RIGHTS_POLICY_VERSION,
                    "source": {
                        "id": int(source["id"]),
                        "name": source["name"],
                        "platform": source["platform"],
                        "url": source["url"],
                        "site_url": source["site_url"],
                        "language": source["language"],
                        "license_id": source["license_id"],
                        "rights_status": source["rights_status"],
                        "rights_evidence_url": source["rights_evidence_url"],
                        "rights_notes": source["rights_notes"],
                        "active": bool(source["active"]),
                    },
                    "license": license_payload,
                    "discovery_evidence": discovery_evidence,
                    "podcast": (
                        {
                            "id": int(podcast_row["id"]),
                            "source_id": int(podcast_row["source_id"]),
                            "external_id": podcast_row["external_id"],
                            "title": podcast_row["title"],
                            "status": podcast_row["status"],
                            "media_url": podcast_row["media_url"],
                        }
                        if podcast_row is not None
                        else None
                    ),
                    "reasons": [reason.model_dump() for reason in reasons],
                }
                cursor = conn.execute(
                    """
                    INSERT INTO rights_checks (
                        source_id, podcast_id, allowed, reasons_json, evidence_json,
                        policy_version, checked_by, checked_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        source_id,
                        podcast_id,
                        int(allowed),
                        _json_dumps([reason.model_dump() for reason in reasons]),
                        _json_dumps(evidence_snapshot),
                        RIGHTS_POLICY_VERSION,
                        checked_by,
                        now_iso,
                    ),
                )
                assert cursor.lastrowid is not None
                check_id = int(cursor.lastrowid)

                conn.execute(
                    """
                    UPDATE sources
                    SET rights_status = ?,
                        rights_verified_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        "verified" if allowed else "rejected",
                        now_iso if allowed else None,
                        now_iso,
                        source_id,
                    ),
                )

                if podcast_row is not None and int(podcast_row["source_id"]) == int(source_id):
                    current_status = podcast_row["status"]
                    if allowed and current_status in ("discovered", "rejected", "failed"):
                        conn.execute(
                            """
                            UPDATE podcasts
                            SET status = 'approved', updated_at = ?
                            WHERE id = ?
                            """,
                            (now_iso, podcast_id),
                        )
                    elif not allowed and current_status in ("discovered", "approved", "failed"):
                        conn.execute(
                            """
                            UPDATE podcasts
                            SET status = 'rejected', updated_at = ?
                            WHERE id = ?
                            """,
                            (now_iso, podcast_id),
                        )

                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return RightsCheckResult(
            check_id=check_id,
            source_id=source_id,
            podcast_id=podcast_id,
            allowed=allowed,
            reasons=reasons,
            policy_version=RIGHTS_POLICY_VERSION,
            checked_by=checked_by,
            checked_at=to_iso(checked_at),
        )

    # Read helpers ---------------------------------------------------------

    def list_checks(
        self,
        *,
        source_id: int | None = None,
        podcast_id: int | None = None,
        allowed: bool | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        capped = max(1, min(limit, 500))
        clauses: list[str] = []
        params: list[Any] = []
        if source_id is not None:
            clauses.append("source_id = ?")
            params.append(source_id)
        if podcast_id is not None:
            clauses.append("podcast_id = ?")
            params.append(podcast_id)
        if allowed is not None:
            clauses.append("allowed = ?")
            params.append(int(allowed))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.database.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT id, source_id, podcast_id, allowed, reasons_json, evidence_json,
                       policy_version, checked_by, checked_at
                FROM rights_checks
                {where}
                ORDER BY id DESC
                LIMIT ?
                """,
                (*params, capped),
            ).fetchall()
        checks: list[dict[str, Any]] = []
        for row in rows:
            checks.append(
                {
                    "id": int(row["id"]),
                    "source_id": int(row["source_id"]),
                    "podcast_id": (
                        int(row["podcast_id"]) if row["podcast_id"] is not None else None
                    ),
                    "allowed": bool(row["allowed"]),
                    "reasons": json.loads(row["reasons_json"]),
                    "evidence": json.loads(row["evidence_json"]),
                    "policy_version": row["policy_version"],
                    "checked_by": row["checked_by"],
                    "checked_at": row["checked_at"],
                }
            )
        return checks
