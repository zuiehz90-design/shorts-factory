"""Installed-app OAuth 2.0 for YouTube Data and Analytics APIs.

The flow is real and testable without credentials:

* ``build_preflight`` reports the exact files/scopes a user must fix.
* Authorization URLs use PKCE (S256), single-use ``state`` and offline access.
* State/verifier rows live in SQLite (``oauth_states``).
* Token exchange and refresh call Google's real token endpoint through an
  injectable ``httpx`` client; tokens are stored atomically in the configured
  JSON token file (never in SQLite or source control).

No credential is fabricated. Missing files or scopes are returned as explicit
blockers instead of attempting an upload.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import time
import webbrowser
from dataclasses import dataclass
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from pydantic import BaseModel, ConfigDict

from shorts_factory.clock import to_iso, utc_now
from shorts_factory.config import Settings
from shorts_factory.database import Database

YOUTUBE_UPLOAD_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
YOUTUBE_READONLY_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"
YOUTUBE_ANALYTICS_SCOPE = "https://www.googleapis.com/auth/yt-analytics.readonly"
DEFAULT_GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
DEFAULT_GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
OAUTH_STATE_TTL_SECONDS = 600
TOKEN_EXPIRY_LEEWAY_SECONDS = 60

CLIENT_SECRETS_INSTRUCTIONS = (
    "Create an OAuth client ID of type 'Desktop app' in Google Cloud Console "
    "(APIs & Services -> Credentials), enable YouTube Data API v3 and YouTube "
    "Analytics API, download the JSON and save it as the client secrets file."
)
TOKEN_INSTRUCTIONS = (
    "After saving the Desktop-app client secrets, authorize the YouTube scopes "
    "with GET /api/youtube/oauth/start (API callback) or `python -m shorts_factory auth`."
)


class OAuthError(RuntimeError):
    """Base error for OAuth/configuration failures."""


class OAuthBlockedError(OAuthError):
    """OAuth cannot proceed until the user resolves the listed blockers."""

    def __init__(self, blockers: list[str], *, code: str = "oauth_blocked") -> None:
        self.blockers = list(blockers)
        self.code = code
        super().__init__("; ".join(self.blockers))


class OAuthTokenError(OAuthError):
    """The token endpoint or authorization callback returned an error."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "oauth_token_error",
        retryable: bool = False,
        status_code: int | None = None,
    ) -> None:
        self.code = code
        self.retryable = retryable
        self.status_code = status_code
        super().__init__(message)


class YouTubePreflight(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ready: bool
    blockers: list[str]
    client_secrets_file: str
    client_secrets_present: bool
    client_secrets_error: str | None = None
    client_type: str | None = None
    token_file: str
    token_present: bool
    token_error: str | None = None
    token_expired: bool = False
    token_expires_at: str | None = None
    token_scopes: list[str] = []
    missing_scopes: list[str] = []
    has_refresh_token: bool = False
    required_scopes: list[str]
    next_step: str | None = None


class OAuthStart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    authorization_url: str
    state: str
    redirect_uri: str
    scopes: list[str]
    expires_at: str
    code_challenge_method: str = "S256"


class OAuthStateData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: str
    code_verifier: str
    redirect_uri: str
    scopes: list[str]
    created_at: str
    expires_at: str


class OAuthTokenSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token_file: str
    token_present: bool
    token_expires_at: str | None = None
    token_scopes: list[str] = []
    has_refresh_token: bool = False
    refreshed: bool = False


@dataclass(frozen=True, slots=True)
class ClientConfig:
    client_type: str
    client_id: str
    client_secret: str
    auth_uri: str
    token_uri: str
    redirect_uris: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TokenLease:
    access_token: str
    token_uri: str
    expires_at: str | None
    scopes: list[str]
    refreshed: bool
    token_data: dict[str, Any]


def _load_json_object(path: Path) -> dict[str, Any] | None:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _client_config(
    settings: Settings,
) -> tuple[ClientConfig | None, str | None]:
    path = settings.resolved_youtube_client_secrets_file
    if not path.is_file():
        return None, None
    payload = _load_json_object(path)
    if payload is None:
        return None, "Client secrets file is not valid JSON object."
    section_name = "installed" if isinstance(payload.get("installed"), dict) else (
        "web" if isinstance(payload.get("web"), dict) else None
    )
    if section_name is None:
        return None, "Client secrets JSON must contain an 'installed' (Desktop app) section."
    section = payload[section_name]
    assert isinstance(section, dict)
    client_id = section.get("client_id")
    client_secret = section.get("client_secret") or ""
    if not isinstance(client_id, str) or not client_id.strip():
        return None, "Client secrets JSON is missing client_id."
    if not isinstance(client_secret, str):
        return None, "Client secrets JSON client_secret must be a string."
    auth_uri = section.get("auth_uri")
    token_uri = section.get("token_uri")
    if not isinstance(auth_uri, str) or not auth_uri.startswith("https://"):
        auth_uri = DEFAULT_GOOGLE_AUTH_URI
    if not isinstance(token_uri, str) or not token_uri.startswith("https://"):
        token_uri = DEFAULT_GOOGLE_TOKEN_URI
    raw_redirects = section.get("redirect_uris")
    redirect_uris = (
        tuple(str(item) for item in raw_redirects if isinstance(item, str))
        if isinstance(raw_redirects, list)
        else ()
    )
    return (
        ClientConfig(
            client_type=section_name,
            client_id=client_id.strip(),
            client_secret=client_secret,
            auth_uri=auth_uri,
            token_uri=token_uri,
            redirect_uris=redirect_uris,
        ),
        None,
    )


def load_client_config(settings: Settings) -> ClientConfig:
    config, error = _client_config(settings)
    if config is not None:
        return config
    path = settings.display_path(settings.resolved_youtube_client_secrets_file)
    if error:
        raise OAuthBlockedError([f"YouTube OAuth client secrets file is invalid: {path} ({error})"])
    raise OAuthBlockedError(
        [
            f"YouTube OAuth client secrets file is missing: {path}. "
            f"{CLIENT_SECRETS_INSTRUCTIONS}"
        ]
    )


def _parse_token_file(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, None
    payload = _load_json_object(path)
    if payload is None:
        return None, "Token file is not a valid JSON object."
    if not isinstance(payload.get("access_token"), str) and not isinstance(
        payload.get("refresh_token"), str
    ):
        return None, "Token file has neither access_token nor refresh_token."
    return payload, None


def _token_scopes(token: dict[str, Any]) -> list[str]:
    raw = token.get("scopes")
    if isinstance(raw, list):
        return [str(item) for item in raw if isinstance(item, str) and item.strip()]
    scope_text = token.get("scope")
    if isinstance(scope_text, str):
        return [item for item in scope_text.split() if item]
    return []


def build_preflight(settings: Settings, *, now_iso: str | None = None) -> YouTubePreflight:
    """Inspect files only; never makes a network call or fakes readiness."""
    now = utc_now()
    secrets_path = settings.resolved_youtube_client_secrets_file
    token_path = settings.resolved_youtube_token_file
    required_scopes = list(settings.youtube_oauth_scopes)
    blockers: list[str] = []

    config, config_error = _client_config(settings)
    secrets_present = secrets_path.is_file()
    if not secrets_present:
        blockers.append(
            f"YouTube OAuth client secrets file is missing: "
            f"{settings.display_path(secrets_path)}. {CLIENT_SECRETS_INSTRUCTIONS}"
        )
    elif config is None:
        blockers.append(
            f"YouTube OAuth client secrets file is invalid: "
            f"{settings.display_path(secrets_path)} ({config_error}). "
            "Replace it with the downloaded Desktop-app client JSON."
        )

    token_present = token_path.is_file()
    token, token_error = _parse_token_file(token_path)
    token_scopes: list[str] = []
    missing_scopes: list[str] = []
    has_refresh = False
    token_expired = False
    token_expires_at: str | None = None
    if not token_present:
        blockers.append(
            f"YouTube OAuth token is missing: {settings.display_path(token_path)}. "
            f"{TOKEN_INSTRUCTIONS}"
        )
    elif token is None:
        blockers.append(
            f"YouTube OAuth token file is invalid: {settings.display_path(token_path)} "
            f"({token_error or 'unreadable'}). Re-run the OAuth flow."
        )
    else:
        token_scopes = _token_scopes(token)
        missing_scopes = [scope for scope in required_scopes if scope not in token_scopes]
        raw_refresh = token.get("refresh_token")
        has_refresh = isinstance(raw_refresh, str) and bool(raw_refresh.strip())
        raw_expiry = token.get("expires_at")
        if isinstance(raw_expiry, str) and raw_expiry.strip():
            token_expires_at = raw_expiry
            try:
                from shorts_factory.clock import parse_iso

                token_expired = parse_iso(raw_expiry) <= now
            except ValueError:
                token_expired = False
        if missing_scopes:
            blockers.append(
                "YouTube OAuth token is missing required scope(s): "
                + ", ".join(missing_scopes)
                + ". Re-run the OAuth flow to grant upload and read-only analytics scopes."
            )
        if not has_refresh:
            blockers.append(
                "YouTube OAuth token has no refresh_token. Re-run the OAuth flow with "
                "offline access / consent so uploads and analytics can refresh tokens."
            )

    ready = not blockers
    return YouTubePreflight(
        ready=ready,
        blockers=blockers,
        client_secrets_file=settings.display_path(secrets_path),
        client_secrets_present=secrets_present,
        client_secrets_error=config_error,
        client_type=config.client_type if config is not None else None,
        token_file=settings.display_path(token_path),
        token_present=token_present,
        token_error=token_error,
        token_expired=token_expired,
        token_expires_at=token_expires_at,
        token_scopes=token_scopes,
        missing_scopes=missing_scopes,
        has_refresh_token=has_refresh,
        required_scopes=required_scopes,
        next_step=blockers[0] if blockers else None,
    )


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_authorization_url(
    config: ClientConfig,
    *,
    scopes: list[str],
    state: str,
    code_verifier: str,
    redirect_uri: str,
) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    query = urlencode(
        {
            "client_id": config.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(scopes),
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{config.auth_uri}?{query}"


class OAuthStateStore:
    def __init__(self, database: Database) -> None:
        self.database = database

    def create(
        self,
        settings: Settings,
        *,
        redirect_uri: str,
        scopes: list[str] | None = None,
        ttl_seconds: int = OAUTH_STATE_TTL_SECONDS,
    ) -> tuple[OAuthStart, OAuthStateData]:
        config = load_client_config(settings)
        use_scopes = list(scopes or settings.youtube_oauth_scopes)
        state = secrets.token_urlsafe(32)
        verifier, _ = _pkce_pair()
        now = utc_now()
        created_at = to_iso(now)
        expires_at = to_iso(now + timedelta(seconds=ttl_seconds))
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "DELETE FROM oauth_states WHERE expires_at < ? OR "
                    "(consumed_at IS NOT NULL AND consumed_at < ?)",
                    (created_at, created_at),
                )
                conn.execute(
                    """
                    INSERT INTO oauth_states (
                        state, code_verifier, redirect_uri, scopes_json,
                        created_at, expires_at, consumed_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        state,
                        verifier,
                        redirect_uri,
                        json.dumps(use_scopes, separators=(",", ":")),
                        created_at,
                        expires_at,
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        url = build_authorization_url(
            config,
            scopes=use_scopes,
            state=state,
            code_verifier=verifier,
            redirect_uri=redirect_uri,
        )
        start = OAuthStart(
            authorization_url=url,
            state=state,
            redirect_uri=redirect_uri,
            scopes=use_scopes,
            expires_at=expires_at,
        )
        data = OAuthStateData(
            state=state,
            code_verifier=verifier,
            redirect_uri=redirect_uri,
            scopes=use_scopes,
            created_at=created_at,
            expires_at=expires_at,
        )
        return start, data

    def consume(self, state: str) -> OAuthStateData:
        now = utc_now()
        now_iso = to_iso(now)
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT * FROM oauth_states WHERE state = ?", (state,)
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    raise OAuthTokenError(
                        "OAuth state was not found. Start a new authorization flow.",
                        code="invalid_state",
                    )
                if row["consumed_at"] is not None:
                    conn.execute("ROLLBACK")
                    raise OAuthTokenError(
                        "OAuth state was already used. Start a new authorization flow.",
                        code="state_already_used",
                    )
                from shorts_factory.clock import parse_iso

                if parse_iso(row["expires_at"]) < now:
                    conn.execute("ROLLBACK")
                    raise OAuthTokenError(
                        "OAuth state expired. Start a new authorization flow.",
                        code="state_expired",
                    )
                conn.execute(
                    "UPDATE oauth_states SET consumed_at = ? "
                    "WHERE state = ? AND consumed_at IS NULL",
                    (now_iso, state),
                )
                conn.execute("COMMIT")
            except OAuthTokenError:
                raise
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        try:
            scopes = json.loads(row["scopes_json"])
        except ValueError:
            scopes = []
        return OAuthStateData(
            state=str(row["state"]),
            code_verifier=str(row["code_verifier"]),
            redirect_uri=str(row["redirect_uri"]),
            scopes=[str(item) for item in scopes] if isinstance(scopes, list) else [],
            created_at=str(row["created_at"]),
            expires_at=str(row["expires_at"]),
        )


def _write_token_file(settings: Settings, token: dict[str, Any]) -> Path:
    path = settings.resolved_youtube_token_file
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(token, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    temp = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        temp.write_text(payload, encoding="utf-8")
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink(missing_ok=True)
    return path


def _parse_oauth_error(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return f"HTTP {response.status_code}: {response.text[:300]}"
    if isinstance(payload, dict):
        error = payload.get("error")
        description = payload.get("error_description")
        if error and description:
            return f"{error}: {description}"
        if error:
            return str(error)
    return f"HTTP {response.status_code}: {response.text[:300]}"


def exchange_code(
    settings: Settings,
    database: Database,
    *,
    code: str,
    state: str,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    config = load_client_config(settings)
    state_data = OAuthStateStore(database).consume(state)
    if not code.strip():
        raise OAuthTokenError(
            "OAuth callback had an empty authorization code.", code="missing_code"
        )
    data: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": config.client_id,
        "redirect_uri": state_data.redirect_uri,
        "code_verifier": state_data.code_verifier,
    }
    if config.client_secret:
        data["client_secret"] = config.client_secret
    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=30.0, trust_env=False)
    try:
        response = client.post(
            config.token_uri,
            data=data,
            headers={"Accept": "application/json"},
        )
    except httpx.HTTPError as exc:
        raise OAuthTokenError(
            f"OAuth token exchange network error: {exc}", retryable=True
        ) from exc
    finally:
        if owns_client:
            client.close()
    if response.status_code >= 400:
        message = _parse_oauth_error(response)
        raise OAuthTokenError(
            f"OAuth token exchange failed: {message}",
            code="token_exchange_failed",
            retryable=response.status_code >= 500,
            status_code=response.status_code,
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise OAuthTokenError("OAuth token endpoint returned invalid JSON.") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("access_token"), str):
        raise OAuthTokenError("OAuth token endpoint returned no access_token.")
    now = utc_now()
    expires_in_raw = payload.get("expires_in", 3600)
    try:
        expires_in = int(expires_in_raw)
    except (TypeError, ValueError):
        expires_in = 3600
    scope_text = payload.get("scope")
    scopes = (
        [item for item in scope_text.split() if item]
        if isinstance(scope_text, str)
        else list(state_data.scopes)
    )
    refresh_token = payload.get("refresh_token")
    token: dict[str, Any] = {
        "access_token": str(payload["access_token"]),
        "refresh_token": str(refresh_token) if isinstance(refresh_token, str) else "",
        "token_type": str(payload.get("token_type", "Bearer")),
        "scope": " ".join(scopes),
        "scopes": scopes,
        "expires_in": expires_in,
        "expires_at": to_iso(now + timedelta(seconds=expires_in)),
        "obtained_at": to_iso(now),
        "token_uri": config.token_uri,
        "client_id": config.client_id,
        "client_secret": config.client_secret,
        "client_type": config.client_type,
    }
    _write_token_file(settings, token)
    return token


def _refresh_token(
    settings: Settings,
    config: ClientConfig,
    token: dict[str, Any],
    *,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    refresh_token = token.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token.strip():
        raise OAuthBlockedError(
            [
                "YouTube OAuth token has no refresh_token. Re-run the OAuth flow "
                "with offline access / consent."
            ],
            code="missing_refresh_token",
        )
    data: dict[str, str] = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": config.client_id,
    }
    if config.client_secret:
        data["client_secret"] = config.client_secret
    token_uri = str(token.get("token_uri") or config.token_uri)
    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=30.0, trust_env=False)
    try:
        response = client.post(
            token_uri,
            data=data,
            headers={"Accept": "application/json"},
        )
    except httpx.HTTPError as exc:
        raise OAuthTokenError(
            f"YouTube OAuth token refresh network error: {exc}", retryable=True
        ) from exc
    finally:
        if owns_client:
            client.close()
    if response.status_code >= 400:
        message = _parse_oauth_error(response)
        raise OAuthTokenError(
            f"YouTube OAuth token refresh failed: {message}. Re-run the OAuth flow.",
            code="refresh_failed",
            retryable=response.status_code >= 500,
            status_code=response.status_code,
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise OAuthTokenError("YouTube OAuth refresh returned invalid JSON.") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("access_token"), str):
        raise OAuthTokenError("YouTube OAuth refresh returned no access_token.")
    now = utc_now()
    try:
        expires_in = int(payload.get("expires_in", 3600))
    except (TypeError, ValueError):
        expires_in = 3600
    updated = dict(token)
    updated["access_token"] = str(payload["access_token"])
    if isinstance(payload.get("refresh_token"), str) and payload["refresh_token"]:
        updated["refresh_token"] = str(payload["refresh_token"])
    updated["token_type"] = str(payload.get("token_type", updated.get("token_type", "Bearer")))
    scope_text = payload.get("scope")
    if isinstance(scope_text, str) and scope_text.strip():
        scopes = [item for item in scope_text.split() if item]
        updated["scopes"] = scopes
        updated["scope"] = " ".join(scopes)
    updated["expires_in"] = expires_in
    updated["expires_at"] = to_iso(now + timedelta(seconds=expires_in))
    updated["obtained_at"] = to_iso(now)
    updated["token_uri"] = token_uri
    _write_token_file(settings, updated)
    return updated


def get_valid_token(
    settings: Settings,
    *,
    http_client: httpx.Client | None = None,
    now_iso: str | None = None,
) -> TokenLease:
    from shorts_factory.clock import parse_iso

    config = load_client_config(settings)
    token_path = settings.resolved_youtube_token_file
    token, error = _parse_token_file(token_path)
    if token is None:
        blockers = []
        if not token_path.is_file():
            blockers.append(
                f"YouTube OAuth token is missing: {settings.display_path(token_path)}. "
                f"{TOKEN_INSTRUCTIONS}"
            )
        else:
            blockers.append(
                f"YouTube OAuth token file is invalid: {settings.display_path(token_path)} "
                f"({error or 'unreadable'}). Re-run the OAuth flow."
            )
        raise OAuthBlockedError(blockers, code="token_missing_or_invalid")
    now = utc_now()
    expires_raw = token.get("expires_at")
    access_token = token.get("access_token")
    needs_refresh = not (isinstance(access_token, str) and access_token.strip())
    if not needs_refresh and isinstance(expires_raw, str) and expires_raw.strip():
        try:
            expires_at = parse_iso(expires_raw)
            needs_refresh = expires_at <= now + timedelta(seconds=TOKEN_EXPIRY_LEEWAY_SECONDS)
        except ValueError:
            needs_refresh = True
    refreshed = False
    if needs_refresh:
        token = _refresh_token(settings, config, token, http_client=http_client)
        refreshed = True
    access_token = token.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        raise OAuthBlockedError(
            ["YouTube OAuth token has no usable access_token after refresh."],
            code="access_token_missing",
        )
    return TokenLease(
        access_token=access_token,
        token_uri=str(token.get("token_uri") or config.token_uri),
        expires_at=token.get("expires_at") if isinstance(token.get("expires_at"), str) else None,
        scopes=_token_scopes(token),
        refreshed=refreshed,
        token_data=token,
    )


def token_summary(settings: Settings, *, refreshed: bool = False) -> OAuthTokenSummary:
    token, _ = _parse_token_file(settings.resolved_youtube_token_file)
    if token is None:
        return OAuthTokenSummary(
            token_file=settings.display_path(settings.resolved_youtube_token_file),
            token_present=False,
            refreshed=refreshed,
        )
    expires_at = token.get("expires_at")
    raw_refresh = token.get("refresh_token")
    return OAuthTokenSummary(
        token_file=settings.display_path(settings.resolved_youtube_token_file),
        token_present=True,
        token_expires_at=expires_at if isinstance(expires_at, str) else None,
        token_scopes=_token_scopes(token),
        has_refresh_token=isinstance(raw_refresh, str) and bool(raw_refresh.strip()),
        refreshed=refreshed,
    )


def complete_oauth_via_local_server(
    settings: Settings,
    database: Database,
    *,
    timeout_seconds: int = 300,
    open_browser: bool = True,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Run the real installed-app loopback callback flow from the CLI."""
    load_client_config(settings)
    captured: dict[str, str | None] = {"code": None, "state": None, "error": None}
    done = threading.Event()

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib handler naming
            parsed = urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            query = parse_qs(parsed.query)
            captured["code"] = query.get("code", [None])[0]
            captured["state"] = query.get("state", [None])[0]
            captured["error"] = query.get("error", [None])[0]
            body = (
                "<html><body><h1>Shorts Factory OAuth</h1>"
                + (
                    "<p>Authorization received. You can close this window.</p>"
                    if not captured["error"]
                    else f"<p>Authorization failed: {captured['error']}</p>"
                )
                + "</body></html>"
            ).encode("utf-8")
            self.send_response(200 if not captured["error"] else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            done.set()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), CallbackHandler)
    port = int(server.server_address[1])
    redirect_uri = f"http://127.0.0.1:{port}/callback"
    start, _ = OAuthStateStore(database).create(
        settings,
        redirect_uri=redirect_uri,
        ttl_seconds=min(OAUTH_STATE_TTL_SECONDS, max(60, timeout_seconds)),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        print("Open this URL in a browser to authorize Shorts Factory:")  # noqa: T201
        print(start.authorization_url)  # noqa: T201
        if open_browser:
            try:
                webbrowser.open(start.authorization_url)
            except Exception:  # noqa: BLE001 - browser launch is best effort
                pass
        deadline = time.monotonic() + timeout_seconds
        while not done.is_set() and time.monotonic() < deadline:
            done.wait(timeout=0.5)
        if captured["error"]:
            raise OAuthTokenError(
                f"Google OAuth denied the request: {captured['error']}",
                code="access_denied",
            )
        if not captured["code"] or not captured["state"]:
            raise OAuthTokenError(
                "Timed out waiting for the OAuth callback.", code="callback_timeout", retryable=True
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)
    return exchange_code(
        settings,
        database,
        code=str(captured["code"]),
        state=str(captured["state"]),
        http_client=http_client,
    )
