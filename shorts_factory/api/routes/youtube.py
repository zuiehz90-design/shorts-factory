"""YouTube OAuth endpoints (installed-app flow, preflight blockers, status)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi import status as http_status

from shorts_factory.api.schemas import (
    YouTubeOAuthCallbackResponse,
    YouTubeStatusResponse,
)
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.youtube_auth import (
    OAuthBlockedError,
    OAuthStart,
    OAuthStateStore,
    OAuthTokenError,
    build_preflight,
    exchange_code,
    token_summary,
)

router = APIRouter(tags=["youtube"])


@router.get(
    "/youtube/status",
    response_model=YouTubeStatusResponse,
    summary="YouTube OAuth preflight: exact blockers, scopes and token state",
)
def youtube_status(request: Request) -> YouTubeStatusResponse:
    settings: Settings = request.app.state.settings
    preflight = build_preflight(settings)
    return YouTubeStatusResponse(preflight=preflight, token=token_summary(settings))


@router.post(
    "/youtube/oauth/start",
    response_model=OAuthStart,
    summary="Start installed-app OAuth with PKCE, single-use state and offline access",
)
def youtube_oauth_start(
    request: Request,
    redirect_uri: str | None = Query(default=None, max_length=500),
) -> OAuthStart:
    settings: Settings = request.app.state.settings
    database: Database = request.app.state.database
    use_redirect = redirect_uri or settings.youtube_oauth_redirect_uri
    try:
        start, _ = OAuthStateStore(database).create(
            settings, redirect_uri=use_redirect
        )
    except OAuthBlockedError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail={
                "error": "youtube_oauth_blocked",
                "message": str(exc),
                "blockers": exc.blockers,
                "preflight": build_preflight(settings).model_dump(mode="json"),
            },
        ) from exc
    return start


@router.get(
    "/youtube/oauth/callback",
    response_model=YouTubeOAuthCallbackResponse,
    summary="Handle Google OAuth redirect, exchange code and persist tokens",
)
def youtube_oauth_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> YouTubeOAuthCallbackResponse:
    settings: Settings = request.app.state.settings
    database: Database = request.app.state.database
    if error:
        message = f"Google OAuth denied the authorization request: {error}"
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail={
                "error": "youtube_oauth_denied",
                "message": message,
                "blockers": [message],
            },
        )
    if not code or not state:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail={
                "error": "youtube_oauth_missing_parameters",
                "message": "OAuth callback requires both 'code' and 'state' query parameters.",
                "blockers": ["Start a new OAuth flow via POST /api/youtube/oauth/start."],
            },
        )
    try:
        exchange_code(settings, database, code=code, state=state)
    except OAuthBlockedError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail={
                "error": "youtube_oauth_blocked",
                "message": str(exc),
                "blockers": exc.blockers,
            },
        ) from exc
    except OAuthTokenError as exc:
        status_code = (
            http_status.HTTP_502_BAD_GATEWAY
            if exc.code in {"token_exchange_failed", "oauth_token_error"}
            else http_status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(
            status_code=status_code,
            detail={
                "error": exc.code,
                "message": str(exc),
                "blockers": [str(exc)],
                "retryable": exc.retryable,
            },
        ) from exc
    preflight = build_preflight(settings)
    return YouTubeOAuthCallbackResponse(
        connected=True,
        token=token_summary(settings),
        preflight=preflight,
    )
