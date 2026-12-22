"""Shared YouTube Data/Analytics API error parsing."""

from __future__ import annotations

from typing import Any

import httpx

_QUOTA_REASONS = frozenset(
    {
        "quotaExceeded",
        "dailyLimitExceeded",
        "rateLimitExceeded",
        "userRateLimitExceeded",
        "uploadLimitExceeded",
    }
)
_RETRYABLE_REASONS = frozenset(
    {
        "rateLimitExceeded",
        "userRateLimitExceeded",
        "backendError",
        "internalError",
        "transientError",
    }
)


class YouTubeApiError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        reason: str | None = None,
        retryable: bool = False,
        quota_exceeded: bool = False,
        action: str = "YouTube API request",
    ) -> None:
        self.status_code = status_code
        self.reason = reason
        self.retryable = retryable
        self.quota_exceeded = quota_exceeded
        self.action = action
        super().__init__(message)


def _extract_error_payload(response: httpx.Response) -> tuple[str | None, str | None]:
    try:
        payload = response.json()
    except ValueError:
        return None, None
    if not isinstance(payload, dict):
        return None, None
    error = payload.get("error")
    if isinstance(error, dict):
        reason: str | None = None
        errors = error.get("errors")
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            raw_reason = errors[0].get("reason")
            if isinstance(raw_reason, str):
                reason = raw_reason
        if reason is None and isinstance(error.get("status"), str):
            reason = error["status"]
        message = error.get("message")
        return reason, str(message) if message is not None else None
    if isinstance(error, str):
        description = payload.get("error_description")
        return error, str(description) if description is not None else None
    return None, None


def parse_youtube_error(response: httpx.Response, *, action: str) -> YouTubeApiError:
    """Convert an HTTP error response into an explicit, quota-aware error."""
    status = response.status_code
    reason, api_message = _extract_error_payload(response)
    reason_text = reason or ""
    quota = reason_text in _QUOTA_REASONS or "quota" in (api_message or "").lower() or (
        status == 403 and "quota" in (api_message or "").lower()
    )
    retryable = status >= 500 or status == 429 or reason_text in _RETRYABLE_REASONS
    if quota:
        retryable = status == 429 and reason_text not in {
            "quotaExceeded",
            "dailyLimitExceeded",
            "uploadLimitExceeded",
        }
    parts = [f"{action} failed with HTTP {status}"]
    if reason_text:
        parts.append(f"reason={reason_text}")
    if api_message:
        parts.append(api_message[:400])
    message = ": ".join(parts)
    if quota:
        message += (
            " — YouTube API quota exhausted. The default Data API quota allows "
            "about 100 video uploads per day; wait for the quota reset or request "
            "a quota extension in Google Cloud Console. This was not retried."
        )
    return YouTubeApiError(
        message,
        status_code=status,
        reason=reason_text or None,
        retryable=retryable and not quota,
        quota_exceeded=quota,
        action=action,
    )


def parse_upload_complete_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise YouTubeApiError("YouTube upload response was not a JSON object.")
    video_id = payload.get("id")
    if not isinstance(video_id, str) or not video_id.strip():
        raise YouTubeApiError("YouTube upload response did not contain a video id.")
    return payload
