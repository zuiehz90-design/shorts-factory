"""YouTube Analytics ingestion and measured scoring-weight calibration.

No numbers are invented. If there are no published videos the service returns
an explicit ``no_published_videos`` result without calling Google. Only real
snapshots fetched from the YouTube Analytics API can create a bounded, logged
scoring-weight adjustment (requires at least two published clips with
retention data).
"""

from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timedelta
from typing import Any

import httpx

from shorts_factory.clipping import RUBRIC_WEIGHTS
from shorts_factory.clock import parse_iso, to_iso, utc_now
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.youtube_api import YouTubeApiError, parse_youtube_error
from shorts_factory.youtube_auth import (
    OAuthBlockedError,
    OAuthTokenError,
    build_preflight,
    get_valid_token,
)

CALIBRATION_MODEL = "analytics-calibration-v1"
CALIBRATION_METHOD = "rank-half-weight-shift-v1"
CALIBRATION_LEARNING_RATE = 0.5
CALIBRATION_MAX_RELATIVE_SHIFT = 0.15
WEIGHT_KEYS = (
    "hook",
    "self_contained",
    "emotional_payoff",
    "quotable_density",
    "length_fit",
)
ANALYTICS_METRICS = (
    "views",
    "estimatedMinutesWatched",
    "averageViewDuration",
    "averageViewPercentage",
    "likes",
    "comments",
    "shares",
    "subscribersGained",
)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class AnalyticsError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        quota_exceeded: bool = False,
        code: str = "analytics_error",
    ) -> None:
        self.retryable = retryable
        self.quota_exceeded = quota_exceeded
        self.code = code
        super().__init__(message)


class AnalyticsApiError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        quota_exceeded: bool = False,
        code: str = "analytics_error",
    ) -> None:
        self.retryable = retryable
        self.quota_exceeded = quota_exceeded
        self.code = code
        super().__init__(message)


class AnalyticsBlockedError(RuntimeError):
    def __init__(self, blockers: list[str]) -> None:
        self.blockers = list(blockers)
        super().__init__("YouTube Analytics blocked: " + " ".join(self.blockers))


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


def _to_int(value: Any) -> int:
    try:
        return max(0, int(round(float(value))))
    except (TypeError, ValueError):
        return 0


def _to_float(value: Any) -> float | None:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric) or numeric < 0:
        return None
    return numeric


def _normalise_weights(weights: dict[str, float]) -> dict[str, float]:
    missing = [key for key in WEIGHT_KEYS if key not in weights]
    if missing:
        raise ValueError(f"Missing rubric weight(s): {', '.join(missing)}")
    values = {key: float(weights[key]) for key in WEIGHT_KEYS}
    if any(not math.isfinite(value) or value <= 0 for value in values.values()):
        raise ValueError("Rubric weights must be positive finite numbers.")
    total = sum(values.values())
    normalised = {key: values[key] / total for key in WEIGHT_KEYS}
    # Round while keeping the sum exactly 1 within storage precision.
    rounded = {key: round(normalised[key], 4) for key in WEIGHT_KEYS}
    residual = round(1.0 - sum(rounded.values()), 4)
    if residual:
        largest = max(rounded, key=lambda key: rounded[key])
        rounded[largest] = round(rounded[largest] + residual, 4)
    return rounded


def compute_calibrated_weights(
    samples: list[dict[str, Any]],
    *,
    base_weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Deterministically compute a bounded weight shift from real snapshots."""
    base = _normalise_weights(dict(base_weights or RUBRIC_WEIGHTS))
    usable = [
        sample
        for sample in samples
        if sample.get("average_view_percentage") is not None
        and sample.get("average_view_percentage") >= 0
    ]
    if len(usable) < 2:
        return {
            "created": False,
            "reason": "insufficient_real_samples",
            "sample_size": len(usable),
            "base_weights": base,
            "adjusted_weights": base,
        }
    ordered = sorted(
        usable,
        key=lambda item: (
            -float(item["average_view_percentage"]),
            int(item["clip_id"]),
        ),
    )
    half = max(1, len(ordered) // 2)
    high = ordered[:half]
    low = ordered[half:]
    if not low:
        low = ordered[-1:]
        high = ordered[:-1]
    high_mean = sum(
        float(item["average_view_percentage"]) for item in high
    ) / len(high)
    low_mean = sum(float(item["average_view_percentage"]) for item in low) / len(low)
    factors: dict[str, float] = {}
    signals: dict[str, float] = {}
    dimension_evidence: dict[str, dict[str, float]] = {}
    for dimension in WEIGHT_KEYS:
        high_dim = sum(float(item["subscores"][dimension]) for item in high) / len(high)
        low_dim = sum(float(item["subscores"][dimension]) for item in low) / len(low)
        signal = (high_dim - low_dim) / 100.0
        signals[dimension] = round(signal, 6)
        factor = max(
            1.0 - CALIBRATION_MAX_RELATIVE_SHIFT,
            min(
                1.0 + CALIBRATION_MAX_RELATIVE_SHIFT,
                1.0 + CALIBRATION_LEARNING_RATE * signal,
            ),
        )
        factors[dimension] = factor
        dimension_evidence[dimension] = {
            "high_performer_mean": round(high_dim, 2),
            "low_performer_mean": round(low_dim, 2),
            "signal": round(signal, 4),
            "factor": round(factor, 4),
        }
    raw_adjusted = {
        dimension: base[dimension] * factors[dimension] for dimension in WEIGHT_KEYS
    }
    adjusted = _normalise_weights(raw_adjusted)
    deltas = {
        dimension: round(adjusted[dimension] - base[dimension], 4)
        for dimension in WEIGHT_KEYS
    }
    changed = any(abs(delta) >= 0.0001 for delta in deltas.values())
    return {
        "created": changed,
        "reason": "calibrated" if changed else "weights_unchanged",
        "sample_size": len(usable),
        "base_weights": base,
        "adjusted_weights": adjusted,
        "deltas": deltas,
        "signals": signals,
        "factors": {key: round(value, 4) for key, value in factors.items()},
        "dimension_evidence": dimension_evidence,
        "high_performer_count": len(high),
        "low_performer_count": len(low),
        "high_performance_mean": round(high_mean, 3),
        "low_performance_mean": round(low_mean, 3),
        "performance_metric": "average_view_percentage",
    }


class AnalyticsService:
    def __init__(
        self,
        database: Database,
        settings: Settings,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.database = database
        self.settings = settings
        self._http_client = http_client

    # Data loading ---------------------------------------------------------

    def _published_publications(self, publication_id: int | None = None) -> list[dict[str, Any]]:
        clauses = ["youtube_video_id IS NOT NULL", "youtube_video_id <> ''"]
        params: list[Any] = []
        if publication_id is not None:
            clauses.append("id = ?")
            params.append(publication_id)
        with self.database.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT p.*, c.podcast_id, c.start_ms, c.end_ms, c.title AS clip_title,
                       po.title AS podcast_title
                FROM publications p
                JOIN clips c ON c.id = p.clip_id
                JOIN podcasts po ON po.id = c.podcast_id
                WHERE {' AND '.join(clauses)}
                ORDER BY p.id ASC
                """,
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    # YouTube Analytics API ------------------------------------------------

    def _make_client(self) -> tuple[httpx.Client, bool]:
        if self._http_client is not None:
            return self._http_client, False
        return httpx.Client(timeout=30.0, trust_env=False), True

    @staticmethod
    def _date_range(
        publication: dict[str, Any], now: datetime, lookback_days: int
    ) -> tuple[str, str]:
        end_date = now.date()
        start_date = end_date - timedelta(days=lookback_days)
        published_raw = publication.get("published_at")
        if isinstance(published_raw, str) and published_raw.strip():
            try:
                published_date = parse_iso(published_raw).date()
                if published_date > start_date:
                    start_date = published_date
            except ValueError:
                pass
        if start_date > end_date:
            start_date = end_date
        return start_date.isoformat(), end_date.isoformat()

    def fetch_video_report(
        self,
        video_id: str,
        access_token: str,
        start_date: str,
        end_date: str,
        client: httpx.Client,
    ) -> dict[str, Any] | None:
        if not _DATE_RE.match(start_date) or not _DATE_RE.match(end_date):
            raise AnalyticsApiError(
                f"Invalid analytics date range {start_date!r}..{end_date!r}; expected YYYY-MM-DD."
            )
        try:
            start = date.fromisoformat(start_date)
            end = date.fromisoformat(end_date)
        except ValueError as exc:
            raise AnalyticsApiError(f"Invalid analytics date range: {exc}") from exc
        if end < start:
            raise AnalyticsApiError("Analytics endDate must not precede startDate.")
        url = f"{self.settings.youtube_analytics_api_base.rstrip('/')}/reports"
        params = {
            "ids": "channel==MINE",
            "startDate": start_date,
            "endDate": end_date,
            "metrics": ",".join(ANALYTICS_METRICS),
            "filters": f"video=={video_id}",
        }
        headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}
        try:
            response = client.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise AnalyticsApiError(
                f"YouTube Analytics request failed with network error: {exc}",
                retryable=True,
                code="analytics_network_error",
            ) from exc
        if response.status_code >= 400:
            api_error: YouTubeApiError = parse_youtube_error(
                response, action=f"YouTube Analytics reports.query for {video_id}"
            )
            raise AnalyticsApiError(
                str(api_error),
                retryable=api_error.retryable,
                quota_exceeded=api_error.quota_exceeded,
                code="quota_exceeded" if api_error.quota_exceeded else "analytics_api_error",
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise AnalyticsApiError("YouTube Analytics returned invalid JSON.") from exc
        if not isinstance(payload, dict):
            raise AnalyticsApiError("YouTube Analytics returned a non-object payload.")
        headers_list = payload.get("columnHeaders")
        rows = payload.get("rows")
        if not isinstance(headers_list, list) or not isinstance(rows, list) or not rows:
            return None
        names = [
            str(item.get("name"))
            for item in headers_list
            if isinstance(item, dict) and item.get("name")
        ]
        first_row = rows[0]
        if not isinstance(first_row, list) or len(first_row) < len(names):
            return None
        raw = dict(zip(names, first_row, strict=False))
        return {
            "video_id": video_id,
            "views": _to_int(raw.get("views")),
            "watch_time_minutes": _to_float(raw.get("estimatedMinutesWatched")),
            "average_view_duration_seconds": _to_float(raw.get("averageViewDuration")),
            "average_view_percentage": _to_float(raw.get("averageViewPercentage")),
            "likes": _to_int(raw.get("likes")),
            "comments": _to_int(raw.get("comments")),
            "shares": _to_int(raw.get("shares")),
            "subscribers_gained": _to_int(raw.get("subscribersGained")),
            "raw": raw,
        }

    def _store_snapshot(
        self,
        publication_id: int,
        metrics: dict[str, Any],
        *,
        captured_at: str,
    ) -> int:
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO analytics_snapshots (
                        publication_id, captured_at, source, views, likes, comments,
                        shares, subscribers_gained, watch_time_minutes,
                        average_view_duration_seconds, average_view_percentage
                    )
                    VALUES (?, ?, 'youtube_analytics_api', ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (publication_id, source, captured_at) DO UPDATE SET
                        views = excluded.views,
                        likes = excluded.likes,
                        comments = excluded.comments,
                        shares = excluded.shares,
                        subscribers_gained = excluded.subscribers_gained,
                        watch_time_minutes = excluded.watch_time_minutes,
                        average_view_duration_seconds = excluded.average_view_duration_seconds,
                        average_view_percentage = excluded.average_view_percentage
                    """,
                    (
                        publication_id,
                        captured_at,
                        int(metrics.get("views", 0)),
                        int(metrics.get("likes", 0)),
                        int(metrics.get("comments", 0)),
                        int(metrics.get("shares", 0)),
                        int(metrics.get("subscribers_gained", 0)),
                        metrics.get("watch_time_minutes"),
                        metrics.get("average_view_duration_seconds"),
                        metrics.get("average_view_percentage"),
                    ),
                )
                snapshot_row = conn.execute(
                    """
                    SELECT id FROM analytics_snapshots
                    WHERE publication_id = ? AND source = 'youtube_analytics_api'
                      AND captured_at = ?
                    """,
                    (publication_id, captured_at),
                ).fetchone()
                assert snapshot_row is not None
                conn.execute(
                    """
                    UPDATE publications
                    SET analytics_synced_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (captured_at, captured_at, publication_id),
                )
                conn.execute("COMMIT")
                return int(snapshot_row["id"])
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    # Calibration ----------------------------------------------------------

    def _calibration_samples(self) -> list[dict[str, Any]]:
        with self.database.connection() as conn:
            rows = conn.execute(
                """
                SELECT p.id AS publication_id, p.clip_id, p.youtube_video_id,
                       s.views, s.average_view_percentage, s.average_view_duration_seconds,
                       s.captured_at,
                       cs.hook_score, cs.emotion_score, cs.clarity_score,
                       cs.novelty_score, cs.retention_score, cs.total_score
                FROM publications p
                JOIN clips c ON c.id = p.clip_id
                JOIN clip_scores cs ON cs.clip_id = p.clip_id AND cs.is_current = 1
                JOIN analytics_snapshots s ON s.id = (
                    SELECT s2.id FROM analytics_snapshots s2
                    WHERE s2.publication_id = p.id
                    ORDER BY s2.captured_at DESC, s2.id DESC LIMIT 1
                )
                WHERE p.youtube_video_id IS NOT NULL AND p.youtube_video_id <> ''
                ORDER BY p.id ASC
                """
            ).fetchall()
        samples: list[dict[str, Any]] = []
        for row in rows:
            samples.append(
                {
                    "publication_id": int(row["publication_id"]),
                    "clip_id": int(row["clip_id"]),
                    "youtube_video_id": row["youtube_video_id"],
                    "views": int(row["views"] or 0),
                    "average_view_percentage": (
                        float(row["average_view_percentage"])
                        if row["average_view_percentage"] is not None
                        else None
                    ),
                    "average_view_duration_seconds": (
                        float(row["average_view_duration_seconds"])
                        if row["average_view_duration_seconds"] is not None
                        else None
                    ),
                    "captured_at": row["captured_at"],
                    "subscores": {
                        "hook": float(row["hook_score"]),
                        "self_contained": float(row["clarity_score"]),
                        "emotional_payoff": float(row["emotion_score"]),
                        "quotable_density": float(row["novelty_score"]),
                        "length_fit": float(row["retention_score"]),
                    },
                    "total_score": float(row["total_score"]),
                }
            )
        return samples

    def recompute_scoring_adjustment(self, *, now: datetime | None = None) -> dict[str, Any]:
        samples = self._calibration_samples()
        result = compute_calibrated_weights(samples)
        if result["created"]:
            active = self.current_adjustment()
            if (
                active is not None
                and active["base_weights"] == result["base_weights"]
                and active["adjusted_weights"] == result["adjusted_weights"]
                and active["sample_size"] == result["sample_size"]
            ):
                return {
                    "created": False,
                    "reason": "already_applied",
                    "adjustment_id": active["id"],
                    "insight_id": active["insight_id"],
                    "sample_size": active["sample_size"],
                    "base_weights": active["base_weights"],
                    "adjusted_weights": active["adjusted_weights"],
                    "deltas": result["deltas"],
                    "rationale": active["rationale"],
                    "period_start": active["period_start"],
                    "period_end": active["period_end"],
                    "samples": [
                        {
                            "clip_id": sample["clip_id"],
                            "publication_id": sample["publication_id"],
                            "youtube_video_id": sample["youtube_video_id"],
                            "views": sample["views"],
                            "average_view_percentage": sample["average_view_percentage"],
                        }
                        for sample in samples
                    ],
                }
        if not result["created"]:
            return {
                "created": False,
                "reason": result["reason"],
                "sample_size": int(result["sample_size"]),
                "base_weights": result["base_weights"],
                "adjusted_weights": result["adjusted_weights"],
                "samples": [
                    {
                        "clip_id": sample["clip_id"],
                        "publication_id": sample["publication_id"],
                        "youtube_video_id": sample["youtube_video_id"],
                        "views": sample["views"],
                        "average_view_percentage": sample["average_view_percentage"],
                    }
                    for sample in samples
                ],
                "active_adjustment_id": self._active_adjustment_id(),
            }
        now_iso = to_iso(now or utc_now())
        captured_dates = sorted(
            str(sample["captured_at"])[:10] for sample in samples if sample.get("captured_at")
        )
        period_start = captured_dates[0] if captured_dates else now_iso[:10]
        period_end = captured_dates[-1] if captured_dates else now_iso[:10]
        rationale = (
            f"{CALIBRATION_METHOD}: {result['sample_size']} real published clip(s) ranked by "
            f"average_view_percentage; high-performer mean "
            f"{result['high_performance_mean']:.2f}% vs low-performer mean "
            f"{result['low_performance_mean']:.2f}%. Bounded weight shift (max "
            f"±{int(CALIBRATION_MAX_RELATIVE_SHIFT * 100)}% factor per dimension, normalized): "
            + ", ".join(
                f"{dimension} {result['deltas'][dimension]:+.4f}"
                for dimension in WEIGHT_KEYS
            )
            + "."
        )
        metrics = {
            "sample_size": result["sample_size"],
            "performance_metric": result["performance_metric"],
            "high_performance_mean": result["high_performance_mean"],
            "low_performance_mean": result["low_performance_mean"],
            "signals": result["signals"],
            "factors": result["factors"],
            "dimension_evidence": result["dimension_evidence"],
            "base_weights": result["base_weights"],
            "adjusted_weights": result["adjusted_weights"],
            "samples": samples,
        }
        recommendations = [
            {
                "dimension": dimension,
                "delta": result["deltas"][dimension],
                "factor": result["factors"][dimension],
                "signal": result["signals"][dimension],
            }
            for dimension in WEIGHT_KEYS
        ]
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                insight_cursor = conn.execute(
                    """
                    INSERT INTO analytics_insights (
                        period_start, period_end, insight_type, summary,
                        recommendations_json, metrics_json, model, prompt_version, created_at
                    )
                    VALUES (?, ?, 'scoring_calibration', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        period_start,
                        period_end,
                        rationale,
                        _json_dumps(recommendations),
                        _json_dumps(metrics),
                        CALIBRATION_MODEL,
                        CALIBRATION_METHOD,
                        now_iso,
                    ),
                )
                assert insight_cursor.lastrowid is not None
                insight_id = int(insight_cursor.lastrowid)
                conn.execute(
                    "UPDATE scoring_weight_adjustments SET is_active = 0 WHERE is_active = 1"
                )
                adjacency = conn.execute(
                    """
                    INSERT INTO scoring_weight_adjustments (
                        created_at, insight_id, period_start, period_end,
                        base_weights_json, adjusted_weights_json, is_active,
                        sample_size, method, rationale, metrics_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                    """,
                    (
                        now_iso,
                        insight_id,
                        period_start,
                        period_end,
                        _json_dumps(result["base_weights"]),
                        _json_dumps(result["adjusted_weights"]),
                        result["sample_size"],
                        CALIBRATION_METHOD,
                        rationale,
                        _json_dumps(metrics),
                    ),
                )
                assert adjacency.lastrowid is not None
                adjustment_id = int(adjacency.lastrowid)
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return {
            "created": True,
            "adjustment_id": adjustment_id,
            "insight_id": insight_id,
            "sample_size": result["sample_size"],
            "base_weights": result["base_weights"],
            "adjusted_weights": result["adjusted_weights"],
            "deltas": result["deltas"],
            "rationale": rationale,
            "period_start": period_start,
            "period_end": period_end,
            "samples": [
                {
                    "clip_id": sample["clip_id"],
                    "publication_id": sample["publication_id"],
                    "youtube_video_id": sample["youtube_video_id"],
                    "views": sample["views"],
                    "average_view_percentage": sample["average_view_percentage"],
                }
                for sample in samples
            ],
        }

    def _active_adjustment_id(self) -> int | None:
        with self.database.connection() as conn:
            row = conn.execute(
                "SELECT id FROM scoring_weight_adjustments "
                "WHERE is_active = 1 ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return int(row["id"]) if row is not None else None

    # Sync ----------------------------------------------------------------

    def sync(
        self,
        *,
        publication_id: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        publications = self._published_publications(publication_id)
        if not publications:
            return {
                "status": "no_published_videos",
                "message": (
                    "No published YouTube videos exist; no analytics snapshots were "
                    "fetched and no scoring weights were changed. No metrics were invented."
                ),
                "published_video_count": 0,
                "snapshots_created": 0,
                "videos_without_data": 0,
                "scoring_adjustment": {
                    "created": False,
                    "reason": "no_published_videos",
                    "sample_size": 0,
                },
            }
        preflight = build_preflight(self.settings)
        if not preflight.ready:
            raise AnalyticsBlockedError(preflight.blockers)

        run_now = now or utc_now()
        captured_at = to_iso(run_now)
        client, owns_client = self._make_client()
        try:
            try:
                lease = get_valid_token(self.settings, http_client=client)
            except (OAuthBlockedError, OAuthTokenError) as exc:
                if isinstance(exc, OAuthBlockedError):
                    raise AnalyticsBlockedError(exc.blockers) from exc
                raise AnalyticsApiError(
                    f"YouTube OAuth token refresh failed: {exc}",
                    retryable=exc.retryable,
                    code="oauth_refresh_failed",
                ) from exc
            reports: list[dict[str, Any]] = []
            snapshots_created = 0
            videos_without_data: list[str] = []
            for publication in publications:
                video_id = str(publication["youtube_video_id"])
                start_date, end_date = self._date_range(
                    publication, run_now, self.settings.youtube_analytics_lookback_days
                )
                metrics = self.fetch_video_report(
                    video_id,
                    lease.access_token,
                    start_date,
                    end_date,
                    client,
                )
                if metrics is None:
                    videos_without_data.append(video_id)
                    reports.append(
                        {
                            "publication_id": int(publication["id"]),
                            "clip_id": int(publication["clip_id"]),
                            "youtube_video_id": video_id,
                            "date_range": {"start": start_date, "end": end_date},
                            "metrics": None,
                            "snapshot_id": None,
                        }
                    )
                    continue
                snapshot_id = self._store_snapshot(
                    int(publication["id"]), metrics, captured_at=captured_at
                )
                snapshots_created += 1
                reports.append(
                    {
                        "publication_id": int(publication["id"]),
                        "clip_id": int(publication["clip_id"]),
                        "youtube_video_id": video_id,
                        "date_range": {"start": start_date, "end": end_date},
                        "metrics": {key: value for key, value in metrics.items() if key != "raw"},
                        "snapshot_id": snapshot_id,
                    }
                )
        finally:
            if owns_client:
                client.close()

        calibration = self.recompute_scoring_adjustment(now=run_now)
        status = "synced" if snapshots_created else "no_analytics_rows_yet"
        message = (
            f"Fetched real YouTube Analytics for {snapshots_created} of "
            f"{len(publications)} published video(s); scoring calibration: "
            f"{'applied' if calibration.get('created') else calibration.get('reason')}."
        )
        return {
            "status": status,
            "message": message,
            "published_video_count": len(publications),
            "snapshots_created": snapshots_created,
            "videos_without_data": len(videos_without_data),
            "videos_without_data_ids": videos_without_data,
            "reports": reports,
            "scoring_adjustment": calibration,
            "oauth_refreshed": lease.refreshed,
            "captured_at": captured_at,
        }

    # Read helpers --------------------------------------------------------

    def list_snapshots(
        self, *, publication_id: int | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if publication_id is not None:
            clauses.append("publication_id = ?")
            params.append(publication_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.database.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM analytics_snapshots {where} ORDER BY id DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "publication_id": int(row["publication_id"]),
                "captured_at": row["captured_at"],
                "source": row["source"],
                "views": int(row["views"]),
                "likes": int(row["likes"]),
                "comments": int(row["comments"]),
                "shares": int(row["shares"]),
                "subscribers_gained": int(row["subscribers_gained"]),
                "watch_time_minutes": row["watch_time_minutes"],
                "average_view_duration_seconds": row["average_view_duration_seconds"],
                "average_view_percentage": row["average_view_percentage"],
                "impressions": row["impressions"],
                "click_through_rate": row["click_through_rate"],
            }
            for row in rows
        ]

    def list_insights(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self.database.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM analytics_insights ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "period_start": row["period_start"],
                "period_end": row["period_end"],
                "insight_type": row["insight_type"],
                "summary": row["summary"],
                "recommendations": json.loads(row["recommendations_json"] or "[]"),
                "metrics": _load_json_object(row["metrics_json"]),
                "model": row["model"],
                "prompt_version": row["prompt_version"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def current_adjustment(self) -> dict[str, Any] | None:
        with self.database.connection() as conn:
            row = conn.execute(
                "SELECT * FROM scoring_weight_adjustments "
                "WHERE is_active = 1 ORDER BY id DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        return {
            "id": int(row["id"]),
            "created_at": row["created_at"],
            "insight_id": int(row["insight_id"]) if row["insight_id"] is not None else None,
            "period_start": row["period_start"],
            "period_end": row["period_end"],
            "base_weights": _load_json_object(row["base_weights_json"]),
            "adjusted_weights": _load_json_object(row["adjusted_weights_json"]),
            "sample_size": int(row["sample_size"]),
            "method": row["method"],
            "rationale": row["rationale"],
            "metrics": _load_json_object(row["metrics_json"]),
        }

    def summary(self) -> dict[str, Any]:
        with self.database.connection() as conn:
            publication_counts = {
                str(row["status"]): int(row["count"])
                for row in conn.execute(
                    "SELECT status, COUNT(*) AS count FROM publications GROUP BY status"
                )
            }
            published = int(
                conn.execute(
                    "SELECT COUNT(*) FROM publications WHERE youtube_video_id IS NOT NULL "
                    "AND youtube_video_id <> ''"
                ).fetchone()[0]
            )
            snapshot_count = int(
                conn.execute("SELECT COUNT(*) FROM analytics_snapshots").fetchone()[0]
            )
            insight_count = int(
                conn.execute("SELECT COUNT(*) FROM analytics_insights").fetchone()[0]
            )
        adjustment = self.current_adjustment()
        return {
            "published_video_count": published,
            "snapshot_count": snapshot_count,
            "insight_count": insight_count,
            "publication_status_counts": publication_counts,
            "active_weight_adjustment": adjustment,
            "real_data_available": bool(published and snapshot_count),
        }
