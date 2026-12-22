"""Provision Faster-Whisper CTranslate2 models without huggingface_hub.

On this Windows/CPython 3.12 machine huggingface_hub's ``httpx2`` transport
fails with an OpenSSL ``access violation writing ...`` error, while ``httpx``
0.29 works. This module downloads the official Systran model files directly
from Hugging Face with ``httpx`` into ``data/models/faster-whisper-<name>``,
resuming partial files when possible, and verifies the files are present before
Faster-Whisper loads the local directory.

No model weights are fabricated or bundled; every byte comes from the public
Hugging Face repository identified by Faster-Whisper's own model mapping.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

HF_API_URL = "https://huggingface.co/api/models"
HF_RESOLVE_URL = "https://huggingface.co/{repo_id}/resolve/main/{filename}"
_ALLOWED_EXACT = {
    "config.json",
    "preprocessor_config.json",
    "model.bin",
    "tokenizer.json",
}
_REQUIRED_FILES = ("config.json", "model.bin", "tokenizer.json")


class ModelProvisionError(RuntimeError):
    """Raised when a Faster-Whisper model directory cannot be provisioned."""


@dataclass(frozen=True, slots=True)
class ModelFiles:
    path: Path
    downloaded_files: tuple[str, ...] = field(default_factory=tuple)
    downloaded_bytes: int = 0


def _allowed_model_file(name: str) -> bool:
    return name in _ALLOWED_EXACT or name.startswith("vocabulary.")


def model_files_complete(directory: Path) -> bool:
    """Return True when a local directory has the files Faster-Whisper needs."""
    if not directory.is_dir():
        return False
    for name in _REQUIRED_FILES:
        path = directory / name
        if not path.is_file() or path.stat().st_size <= 0:
            return False
    vocabulary = [
        path
        for path in directory.iterdir()
        if path.is_file() and path.name.startswith("vocabulary.") and path.stat().st_size > 0
    ]
    if not vocabulary:
        return False
    try:
        config = json.loads((directory / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(config, dict) or not config:
        return False
    return (directory / "model.bin").stat().st_size > 100_000


def resolve_repo_id(model_name_or_path: str) -> str:
    """Map a Faster-Whisper model name or repo id to its Hugging Face repo."""
    try:
        from faster_whisper.utils import _MODELS  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001 - keep the failure readable
        raise ModelProvisionError(f"faster-whisper is not importable: {exc}") from exc
    if "/" in model_name_or_path and not os.path.isdir(model_name_or_path):
        return model_name_or_path
    repo_id = _MODELS.get(model_name_or_path)
    if not repo_id:
        raise ModelProvisionError(
            f"Unknown Faster-Whisper model {model_name_or_path!r}; expected one of "
            f"{', '.join(sorted(_MODELS))} or a Hugging Face repo id."
        )
    return str(repo_id)


def _safe_directory_name(model_name: str) -> str:
    return model_name.replace("/", "--").replace("\\", "--")


def _download_file(
    client: httpx.Client,
    url: str,
    destination: Path,
    *,
    timeout: float,
    max_attempts: int = 3,
) -> int:
    part_path = destination.with_name(destination.name + ".part")
    destination.parent.mkdir(parents=True, exist_ok=True)
    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        existing = part_path.stat().st_size if part_path.is_file() else 0
        headers = {"Accept-Encoding": "identity"}
        if existing > 0:
            headers["Range"] = f"bytes={existing}-"
        try:
            with client.stream("GET", url, headers=headers, timeout=timeout) as response:
                if response.status_code == 416 and existing > 0:
                    # Server considers the partial file complete or stale; restart cleanly.
                    part_path.unlink(missing_ok=True)
                    continue
                if response.status_code >= 400:
                    raise ModelProvisionError(
                        f"HTTP {response.status_code} downloading model file {url}"
                    )
                if response.status_code == 206 and existing > 0:
                    mode = "ab"
                    offset = existing
                else:
                    mode = "wb"
                    offset = 0
                content_length = response.headers.get("content-length")
                expected_total: int | None = None
                if content_length and content_length.isdigit():
                    expected_total = offset + int(content_length)
                written = offset
                with part_path.open(mode) as handle:
                    for chunk in response.iter_bytes(chunk_size=1024 * 256):
                        if not chunk:
                            continue
                        handle.write(chunk)
                        written += len(chunk)
                    handle.flush()
                    os.fsync(handle.fileno())
            if expected_total is not None and written != expected_total:
                raise ModelProvisionError(
                    f"Incomplete download for {destination.name}: {written}/{expected_total} bytes"
                )
            if not part_path.is_file() or part_path.stat().st_size <= 0:
                raise ModelProvisionError(f"Downloaded file {destination.name} is empty.")
            os.replace(part_path, destination)
            return written
        except (httpx.HTTPError, OSError, ModelProvisionError) as exc:
            last_error = exc
            if attempt < max_attempts:
                time.sleep(min(5.0, 1.0 * attempt))
                continue
    raise ModelProvisionError(
        f"Could not download {url}: {type(last_error).__name__}: {last_error}"
    ) from last_error


def ensure_faster_whisper_model(
    model_name: str,
    *,
    models_dir: Path,
    timeout: float = 120.0,
    user_agent: str = "ShortsFactory/0.1",
) -> ModelFiles:
    """Return a complete local model directory, downloading official files if needed."""
    if os.path.isdir(model_name):
        directory = Path(model_name)
        if model_files_complete(directory):
            return ModelFiles(path=directory)
        raise ModelProvisionError(
            f"Local model directory {directory} is incomplete (need config.json, model.bin, "
            "tokenizer.json and a vocabulary file)."
        )

    directory = models_dir / f"faster-whisper-{_safe_directory_name(model_name)}"
    if model_files_complete(directory):
        return ModelFiles(path=directory)

    repo_id = resolve_repo_id(model_name)
    directory.mkdir(parents=True, exist_ok=True)
    downloaded_files: list[str] = []
    downloaded_bytes = 0
    try:
        with httpx.Client(
            follow_redirects=True,
            timeout=httpx.Timeout(timeout, connect=20.0),
            headers={"User-Agent": user_agent},
            trust_env=False,
        ) as client:
            try:
                info_response = client.get(f"{HF_API_URL}/{repo_id}")
                info_response.raise_for_status()
                payload = info_response.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise ModelProvisionError(
                    f"Could not list files for {repo_id} on Hugging Face: {exc}"
                ) from exc
            siblings = payload.get("siblings", []) if isinstance(payload, dict) else []
            filenames = [
                str(entry.get("rfilename"))
                for entry in siblings
                if isinstance(entry, dict) and entry.get("rfilename")
            ]
            allowed = [name for name in filenames if _allowed_model_file(name)]
            missing_required = [
                name
                for name in _REQUIRED_FILES
                if name not in allowed
            ]
            if missing_required:
                raise ModelProvisionError(
                    f"Repository {repo_id} is missing required model files: {missing_required}"
                )
            for filename in allowed:
                destination = directory / filename
                if destination.is_file() and destination.stat().st_size > 0:
                    continue
                url = HF_RESOLVE_URL.format(repo_id=repo_id, filename=filename)
                logger.info("Downloading Faster-Whisper model file %s from %s", filename, repo_id)
                size = _download_file(client, url, destination, timeout=timeout)
                downloaded_files.append(filename)
                downloaded_bytes += size
    except ModelProvisionError:
        raise
    except Exception as exc:  # noqa: BLE001 - surface unexpected transport errors clearly
        raise ModelProvisionError(
            f"Failed to provision model {model_name!r}: {type(exc).__name__}: {exc}"
        ) from exc

    if not model_files_complete(directory):
        raise ModelProvisionError(
            f"Model directory {directory} is incomplete after download."
        )
    return ModelFiles(
        path=directory,
        downloaded_files=tuple(downloaded_files),
        downloaded_bytes=downloaded_bytes,
    )
