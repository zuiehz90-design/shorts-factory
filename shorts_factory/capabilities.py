"""Live capability checks for the local runtime.

These probes report what is actually available on this machine right now.
They never download models, start services or claim that an absent dependency
is usable. All checks are read-only.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.metadata
import platform
import re
from functools import cache

import httpx
import psutil
from pydantic import BaseModel, ConfigDict

from shorts_factory.config import Settings
from shorts_factory.youtube_auth import build_preflight

_VERSION_RE = re.compile(r"version\s+(\S+)")


class ToolStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    available: bool
    version: str | None = None
    error: str | None = None


class OllamaStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    available: bool
    base_url: str
    configured_model: str
    version: str | None = None
    model_installed: bool = False
    error: str | None = None


class YouTubeStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_secrets_file: str
    client_secrets_present: bool
    token_file: str
    token_present: bool
    oauth_ready: bool = False
    client_type: str | None = None
    token_scopes: list[str] = []
    missing_scopes: list[str] = []
    has_refresh_token: bool = False
    required_scopes: list[str] = []
    blockers: list[str] = []
    next_step: str | None = None


class SystemSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform: str
    python_version: str
    cpu_logical: int | None
    memory_total_mb: int
    memory_available_mb: int


class CapabilitiesReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ready: bool
    blockers: list[str]
    ffmpeg: ToolStatus
    ffprobe: ToolStatus
    ollama: OllamaStatus
    faster_whisper: ToolStatus
    opencv: ToolStatus
    yt_dlp: ToolStatus
    google_api_client: ToolStatus
    youtube: YouTubeStatus


async def _probe_binary(command: str, *, timeout: float) -> ToolStatus:
    try:
        process = await asyncio.create_subprocess_exec(
            command,
            "-version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        return ToolStatus(available=False, error=f"Executable not found: {command}")
    except OSError as exc:
        return ToolStatus(available=False, error=f"Could not start {command}: {exc}")

    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError:
        process.kill()
        await process.communicate()
        return ToolStatus(available=False, error="Version probe timed out.")

    text = (stdout or stderr).decode("utf-8", errors="replace")
    if process.returncode != 0:
        return ToolStatus(
            available=False,
            error=f"Version probe exited with status {process.returncode}.",
        )
    first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    match = _VERSION_RE.search(first_line)
    version = match.group(1) if match else (first_line[:80] or None)
    return ToolStatus(available=True, version=version)


@cache
def _import_python_package(
    module_name: str, distribution: str
) -> tuple[bool, str | None, str | None]:
    """Import a package once and read its installed version from metadata."""
    try:
        importlib.import_module(module_name)
    except Exception as exc:  # noqa: BLE001 - import failures are reported verbatim
        return False, None, f"Import failed: {type(exc).__name__}: {exc}"[:300]
    try:
        version = importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        version = None
    return True, version, None


async def _probe_python_package(
    module_name: str, distribution: str, *, timeout: float = 30.0
) -> ToolStatus:
    try:
        available, version, error = await asyncio.wait_for(
            asyncio.to_thread(_import_python_package, module_name, distribution), timeout=timeout
        )
    except TimeoutError:
        return ToolStatus(available=False, error="Package import timed out.")
    return ToolStatus(available=available, version=version, error=error)


def _model_present(installed_models: list[str], configured_model: str) -> bool:
    wanted = configured_model.strip()
    if not wanted:
        return False
    for name in installed_models:
        if name == wanted:
            return True
        # Ollama adds ":latest" when no tag is given; accept a bare base name.
        if ":" not in wanted and name.split(":", 1)[0] == wanted:
            return True
    return False


async def _probe_ollama(settings: Settings) -> OllamaStatus:
    base_url = settings.ollama_base_url.rstrip("/")
    base = OllamaStatus(
        available=False,
        base_url=base_url,
        configured_model=settings.ollama_model,
    )
    timeout = httpx.Timeout(settings.ollama_timeout_seconds)
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=timeout, trust_env=False) as client:
            try:
                version_response = await client.get("/api/version")
                version_response.raise_for_status()
                payload = version_response.json()
                raw_version = payload.get("version") if isinstance(payload, dict) else None
                version = str(raw_version) if raw_version else None
            except httpx.TimeoutException:
                return base.model_copy(update={"error": "Ollama request timed out."})
            except httpx.HTTPError:
                return base.model_copy(update={"error": "Ollama is not reachable."})
            except ValueError:
                return base.model_copy(
                    update={"error": "Ollama returned an invalid version response."}
                )

            reachable = base.model_copy(
                update={"available": True, "version": version}
            )
            try:
                tags_response = await client.get("/api/tags")
                tags_response.raise_for_status()
                tags_payload = tags_response.json()
                raw_models = (
                    tags_payload.get("models", [])
                    if isinstance(tags_payload, dict)
                    else []
                )
                installed = [
                    str(entry.get("name"))
                    for entry in raw_models
                    if isinstance(entry, dict) and entry.get("name")
                ]
            except (httpx.HTTPError, ValueError):
                return reachable.model_copy(
                    update={"error": "Ollama is reachable, but listing models failed."}
                )
            return reachable.model_copy(
                update={
                    "model_installed": _model_present(installed, settings.ollama_model)
                }
            )
    except Exception as exc:  # noqa: BLE001 - e.g. malformed URL in settings
        return base.model_copy(
            update={"error": f"Ollama probe failed: {type(exc).__name__}: {exc}"[:200]}
        )


def _youtube_status(settings: Settings) -> YouTubeStatus:
    preflight = build_preflight(settings)
    return YouTubeStatus(
        client_secrets_file=preflight.client_secrets_file,
        client_secrets_present=preflight.client_secrets_present,
        token_file=preflight.token_file,
        token_present=preflight.token_present,
        oauth_ready=preflight.ready,
        client_type=preflight.client_type,
        token_scopes=preflight.token_scopes,
        missing_scopes=preflight.missing_scopes,
        has_refresh_token=preflight.has_refresh_token,
        required_scopes=preflight.required_scopes,
        blockers=preflight.blockers,
        next_step=preflight.next_step,
    )


def probe_system() -> SystemSnapshot:
    memory = psutil.virtual_memory()
    return SystemSnapshot(
        platform=platform.platform(),
        python_version=platform.python_version(),
        cpu_logical=psutil.cpu_count(logical=True),
        memory_total_mb=round(memory.total / (1024 * 1024)),
        memory_available_mb=round(memory.available / (1024 * 1024)),
    )


async def run_capability_probe(settings: Settings) -> CapabilitiesReport:
    ffmpeg, ffprobe, ollama, faster_whisper, opencv, yt_dlp, google_api = await asyncio.gather(
        _probe_binary(settings.ffmpeg_path, timeout=settings.tool_probe_timeout_seconds),
        _probe_binary(settings.ffprobe_path, timeout=settings.tool_probe_timeout_seconds),
        _probe_ollama(settings),
        _probe_python_package("faster_whisper", "faster-whisper"),
        _probe_python_package("cv2", "opencv-python-headless"),
        _probe_python_package("yt_dlp", "yt-dlp"),
        _probe_python_package("googleapiclient", "google-api-python-client"),
    )
    youtube = _youtube_status(settings)

    blockers: list[str] = []
    if not ffmpeg.available:
        blockers.append(f"FFmpeg is not available ({ffmpeg.error or settings.ffmpeg_path}).")
    if not ffprobe.available:
        blockers.append(f"FFprobe is not available ({ffprobe.error or settings.ffprobe_path}).")
    if not ollama.available:
        blockers.append(
            f"Ollama is not reachable at {ollama.base_url} ({ollama.error or 'unavailable'})."
        )
    elif not ollama.model_installed:
        blockers.append(
            f"Ollama model '{ollama.configured_model}' is not installed."
        )
    if not faster_whisper.available:
        blockers.append("Python package 'faster-whisper' is not importable.")
    if not opencv.available:
        blockers.append("Python package 'opencv-python-headless' is not importable.")
    if not yt_dlp.available:
        blockers.append("Python package 'yt-dlp' is not importable.")
    if not google_api.available:
        blockers.append("Python package 'google-api-python-client' is not importable.")
    for blocker in youtube.blockers:
        if blocker not in blockers:
            blockers.append(blocker)

    return CapabilitiesReport(
        ready=not blockers,
        blockers=blockers,
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
        ollama=ollama,
        faster_whisper=faster_whisper,
        opencv=opencv,
        yt_dlp=yt_dlp,
        google_api_client=google_api,
        youtube=youtube,
    )
