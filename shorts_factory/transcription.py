"""Real Faster-Whisper transcription with word timestamps and SQLite storage.

The service is synchronous and CPU-bound; callers run it in a worker thread so
the API event loop stays responsive. It never fabricates output: if the model
cannot load or audio cannot be decoded, the transcript row is marked failed
with the real error and no segments are stored.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Literal

import psutil
from pydantic import BaseModel, ConfigDict

from shorts_factory.agents.base import AgentError, PermanentAgentError
from shorts_factory.clock import to_iso, utc_now
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.ingestion import resolve_stored_path
from shorts_factory.model_store import (
    ModelProvisionError,
    ensure_faster_whisper_model,
)

_MB = 1024 * 1024


class TranscriptionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transcript_id: int
    podcast_id: int
    status: Literal["completed", "already_completed"]
    model: str
    language: str
    language_probability: float | None
    duration_ms: int
    segment_count: int
    word_count: int
    metrics: dict[str, Any]
    audio_path: str


def _clamp_probability(value: float | None) -> float | None:
    if value is None:
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(1.0, numeric))


def _ms(seconds: float | None) -> int:
    if seconds is None:
        return 0
    try:
        return max(0, int(round(float(seconds) * 1000)))
    except (TypeError, ValueError):
        return 0


class TranscriptionService:
    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings

    def _load_podcast(self, podcast_id: int) -> dict[str, Any]:
        with self.database.connection() as conn:
            row = conn.execute(
                """
                SELECT p.*, s.name AS source_name, s.rights_status AS source_rights_status
                FROM podcasts p
                JOIN sources s ON s.id = p.source_id
                WHERE p.id = ?
                """,
                (podcast_id,),
            ).fetchone()
        if row is None:
            raise PermanentAgentError(f"Podcast {podcast_id} was not found.")
        return dict(row)

    def _existing_completed(self, podcast_id: int) -> TranscriptionResult | None:
        with self.database.connection() as conn:
            row = conn.execute(
                "SELECT * FROM transcripts WHERE podcast_id = ? AND status = 'completed'",
                (podcast_id,),
            ).fetchone()
        if row is None:
            return None
        metrics = self._load_metrics(row["metrics_json"])
        return TranscriptionResult(
            transcript_id=int(row["id"]),
            podcast_id=podcast_id,
            status="already_completed",
            model=row["model"],
            language=row["language"],
            language_probability=row["language_probability"],
            duration_ms=int(row["duration_ms"] or 0),
            segment_count=int(row["segment_count"]),
            word_count=int(row["word_count"]),
            metrics=metrics,
            audio_path=str(row["local_audio_path"])
            if "local_audio_path" in row.keys() and row["local_audio_path"]
            else (metrics.get("audio_path") or ""),
        )

    @staticmethod
    def _load_metrics(raw: str | None) -> dict[str, Any]:
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _begin_transcript(self, podcast_id: int, model: str, language: str) -> int:
        now_iso = to_iso(utc_now())
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT id FROM transcripts WHERE podcast_id = ?", (podcast_id,)
                ).fetchone()
                if existing is not None:
                    transcript_id = int(existing["id"])
                    conn.execute(
                        "DELETE FROM transcript_segments WHERE transcript_id = ?",
                        (transcript_id,),
                    )
                    conn.execute(
                        """
                        UPDATE transcripts
                        SET status = 'processing',
                            model = ?,
                            language = ?,
                            language_probability = NULL,
                            duration_ms = NULL,
                            segment_count = 0,
                            word_count = 0,
                            error = NULL,
                            started_at = ?,
                            completed_at = NULL,
                            metrics_json = '{}',
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (model, language, now_iso, now_iso, transcript_id),
                    )
                else:
                    cursor = conn.execute(
                        """
                        INSERT INTO transcripts (
                            podcast_id, status, model, language, started_at,
                            created_at, updated_at
                        )
                        VALUES (?, 'processing', ?, ?, ?, ?, ?)
                        """,
                        (podcast_id, model, language, now_iso, now_iso, now_iso),
                    )
                    assert cursor.lastrowid is not None
                    transcript_id = int(cursor.lastrowid)
                conn.execute(
                    """
                    UPDATE podcasts
                    SET status = 'processing', updated_at = ?
                    WHERE id = ? AND status NOT IN ('rejected')
                    """,
                    (now_iso, podcast_id),
                )
                conn.execute("COMMIT")
                return transcript_id
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def _mark_failed(
        self,
        transcript_id: int,
        podcast_id: int,
        *,
        model: str,
        error: str,
        metrics: dict[str, Any],
    ) -> None:
        now_iso = to_iso(utc_now())
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE transcripts
                    SET status = 'failed',
                        error = ?,
                        completed_at = ?,
                        metrics_json = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        error[:1000],
                        now_iso,
                        json.dumps(metrics, sort_keys=True, separators=(",", ":")),
                        now_iso,
                        transcript_id,
                    ),
                )
                conn.execute(
                    """
                    UPDATE podcasts
                    SET status = 'failed', updated_at = ?
                    WHERE id = ? AND status = 'processing'
                    """,
                    (now_iso, podcast_id),
                )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def transcribe(self, podcast_id: int) -> TranscriptionResult:
        podcast = self._load_podcast(podcast_id)
        existing = self._existing_completed(podcast_id)
        if existing is not None:
            existing.audio_path = str(podcast.get("local_audio_path") or existing.audio_path)
            return existing

        stored_audio = podcast.get("local_audio_path")
        if not stored_audio:
            raise PermanentAgentError(
                f"Podcast {podcast_id} has no local audio file; ingest it before transcribing."
            )
        audio_path = resolve_stored_path(self.settings, stored_audio)
        if not audio_path.is_file() or audio_path.stat().st_size <= 0:
            raise PermanentAgentError(
                f"Local audio file for podcast {podcast_id} is missing or empty: "
                f"{self.settings.display_path(audio_path)}"
            )

        model_name = self.settings.whisper_model
        configured_language = self.settings.whisper_language or "en"
        transcript_id = self._begin_transcript(podcast_id, model_name, configured_language)

        process = psutil.Process()
        rss_before = process.memory_info().rss
        peak_rss = rss_before
        stop_sampling = threading.Event()

        def sample_rss() -> None:
            nonlocal peak_rss
            while not stop_sampling.is_set():
                try:
                    current = process.memory_info().rss
                except psutil.Error:
                    break
                if current > peak_rss:
                    peak_rss = current
                stop_sampling.wait(0.1)

        sampler = threading.Thread(target=sample_rss, name="sf-rss-sampler", daemon=True)
        sampler.start()
        started = time.monotonic()
        model_loaded_at: float | None = None
        rss_after_model_load = rss_before
        metrics: dict[str, Any] = {
            "model": model_name,
            "device": self.settings.whisper_device,
            "compute_type": self.settings.whisper_compute_type,
            "cpu_threads": self.settings.whisper_cpu_threads,
            "beam_size": self.settings.whisper_beam_size,
            "vad_filter": self.settings.whisper_vad_filter,
            "audio_path": str(stored_audio),
        }

        try:
            total_memory_mb = round(psutil.virtual_memory().total / _MB)
            available_before_mb = round(psutil.virtual_memory().available / _MB)
            metrics["system_memory_total_mb"] = total_memory_mb
            metrics["system_memory_available_before_mb"] = available_before_mb
            metrics["rss_before_mb"] = round(rss_before / _MB, 1)

            try:
                from faster_whisper import WhisperModel
            except Exception as exc:  # noqa: BLE001 - import failures are reported verbatim
                raise PermanentAgentError(
                    f"Faster-Whisper is not importable: {type(exc).__name__}: {exc}"
                ) from exc

            try:
                explicit_dir = self.settings.resolved_whisper_model_dir
                if explicit_dir is not None:
                    model_path = str(explicit_dir)
                    if not explicit_dir.is_dir():
                        raise ModelProvisionError(
                            f"Configured whisper_model_dir does not exist: {explicit_dir}"
                        )
                    metrics["model_source"] = "configured_dir"
                else:
                    provisioned = ensure_faster_whisper_model(
                        model_name,
                        models_dir=self.settings.models_dir,
                        timeout=max(60.0, self.settings.download_timeout_seconds * 4),
                        user_agent=self.settings.discovery_user_agent,
                    )
                    model_path = str(provisioned.path)
                    metrics["model_source"] = "local_models_dir"
                    metrics["model_files_downloaded"] = len(provisioned.downloaded_files)
                    metrics["model_bytes_downloaded"] = provisioned.downloaded_bytes
                metrics["model_path"] = model_path
            except ModelProvisionError as exc:
                raise AgentError(
                    f"Could not provision Faster-Whisper model {model_name!r}: {exc}",
                    retryable=True,
                ) from exc

            try:
                model = WhisperModel(
                    model_path,
                    device=self.settings.whisper_device,
                    compute_type=self.settings.whisper_compute_type,
                    cpu_threads=self.settings.whisper_cpu_threads,
                    num_workers=1,
                )
            except Exception as exc:  # noqa: BLE001 - model load failures are retryable
                raise AgentError(
                    f"Could not load Faster-Whisper model {model_name!r} from {model_path}: "
                    f"{type(exc).__name__}: {exc}",
                    retryable=True,
                ) from exc

            model_loaded_at = time.monotonic()
            rss_after_model_load = process.memory_info().rss
            metrics["rss_after_model_load_mb"] = round(rss_after_model_load / _MB, 1)
            metrics["model_load_seconds"] = round(model_loaded_at - started, 2)

            segments_iter, info = model.transcribe(
                str(audio_path),
                language=configured_language or None,
                beam_size=self.settings.whisper_beam_size,
                word_timestamps=True,
                vad_filter=self.settings.whisper_vad_filter,
                condition_on_previous_text=True,
            )
            if info is not None and getattr(info, "language", None):
                detected_language = str(info.language)
            else:
                detected_language = configured_language
            language_probability = _clamp_probability(
                getattr(info, "language_probability", None) if info is not None else None
            )

            collected_segments: list[dict[str, Any]] = []
            word_total = 0
            for segment in segments_iter:
                segment_text = (getattr(segment, "text", "") or "").strip()
                words: list[tuple[int, int, str, float | None]] = []
                raw_words = getattr(segment, "words", None) or []
                for word in raw_words:
                    word_text = (getattr(word, "word", "") or "").strip()
                    if not word_text:
                        continue
                    word_start = _ms(getattr(word, "start", None))
                    word_end = max(word_start, _ms(getattr(word, "end", None)))
                    probability = _clamp_probability(getattr(word, "probability", None))
                    words.append((word_start, word_end, word_text, probability))
                if not segment_text and not words:
                    continue
                if not segment_text and words:
                    segment_text = " ".join(item[2] for item in words)
                start_ms = _ms(getattr(segment, "start", None))
                end_ms = max(start_ms, _ms(getattr(segment, "end", None)))
                # Words come straight from faster-whisper; nothing is synthesized.
                word_total += len(words)
                collected_segments.append(
                    {
                        "start_ms": start_ms,
                        "end_ms": end_ms,
                        "text": segment_text,
                        "avg_logprob": getattr(segment, "avg_logprob", None),
                        "no_speech_prob": _clamp_probability(
                            getattr(segment, "no_speech_prob", None)
                        ),
                        "words": words,
                    }
                )

            transcribe_finished = time.monotonic()
            elapsed = transcribe_finished - started
            transcribe_seconds = transcribe_finished - (model_loaded_at or started)
            stop_sampling.set()
            sampler.join(timeout=2.0)
            rss_after = process.memory_info().rss
            peak_rss = max(peak_rss, rss_after, rss_after_model_load)
            available_after_mb = round(psutil.virtual_memory().available / _MB)

            info_duration = None
            if info is not None:
                try:
                    info_duration = float(info.duration)
                except (TypeError, ValueError):
                    info_duration = None
            if not info_duration or info_duration <= 0:
                if podcast.get("duration_ms"):
                    info_duration = float(podcast["duration_ms"]) / 1000.0
                elif collected_segments:
                    info_duration = max(seg["end_ms"] for seg in collected_segments) / 1000.0
            duration_ms = max(1, int(round((info_duration or 0.0) * 1000)))
            real_time_factor = (
                round(transcribe_seconds / info_duration, 3)
                if info_duration and info_duration > 0
                else None
            )
            metrics.update(
                {
                    "language": detected_language,
                    "language_probability": language_probability,
                    "audio_duration_seconds": round(info_duration or 0.0, 3),
                    "elapsed_seconds": round(elapsed, 2),
                    "transcribe_seconds": round(transcribe_seconds, 2),
                    "real_time_factor": real_time_factor,
                    "rss_peak_mb": round(peak_rss / _MB, 1),
                    "rss_delta_peak_mb": round((peak_rss - rss_before) / _MB, 1),
                    "rss_after_mb": round(rss_after / _MB, 1),
                    "system_memory_available_after_mb": available_after_mb,
                    "segment_count": len(collected_segments),
                    "word_count": word_total,
                }
            )

            now_iso = to_iso(utc_now())
            with self.database.connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        "DELETE FROM transcript_segments WHERE transcript_id = ?",
                        (transcript_id,),
                    )
                    for segment_index, segment_data in enumerate(collected_segments):
                        cursor = conn.execute(
                            """
                            INSERT INTO transcript_segments (
                                transcript_id, segment_index, start_ms, end_ms, text,
                                avg_logprob, no_speech_prob
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                transcript_id,
                                segment_index,
                                segment_data["start_ms"],
                                segment_data["end_ms"],
                                segment_data["text"],
                                segment_data["avg_logprob"],
                                segment_data["no_speech_prob"],
                            ),
                        )
                        assert cursor.lastrowid is not None
                        segment_id = int(cursor.lastrowid)
                        for word_index, (word_start, word_end, word_text, probability) in enumerate(
                            segment_data["words"]
                        ):
                            conn.execute(
                                """
                                INSERT INTO transcript_words (
                                    segment_id, word_index, start_ms, end_ms, word, probability
                                )
                                VALUES (?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    segment_id,
                                    word_index,
                                    word_start,
                                    word_end,
                                    word_text,
                                    probability,
                                ),
                            )
                    conn.execute(
                        """
                        UPDATE transcripts
                        SET status = 'completed',
                            language = ?,
                            language_probability = ?,
                            duration_ms = ?,
                            segment_count = ?,
                            word_count = ?,
                            error = NULL,
                            completed_at = ?,
                            metrics_json = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            detected_language,
                            language_probability,
                            duration_ms,
                            len(collected_segments),
                            word_total,
                            now_iso,
                            json.dumps(metrics, sort_keys=True, separators=(",", ":")),
                            now_iso,
                            transcript_id,
                        ),
                    )
                    conn.execute(
                        """
                        UPDATE podcasts
                        SET status = 'transcribed', updated_at = ?
                        WHERE id = ? AND status NOT IN ('rejected')
                        """,
                        (now_iso, podcast_id),
                    )
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
            return TranscriptionResult(
                transcript_id=transcript_id,
                podcast_id=podcast_id,
                status="completed",
                model=model_name,
                language=detected_language,
                language_probability=language_probability,
                duration_ms=duration_ms,
                segment_count=len(collected_segments),
                word_count=word_total,
                metrics=metrics,
                audio_path=str(stored_audio),
            )
        except Exception as exc:
            stop_sampling.set()
            sampler.join(timeout=2.0)
            if model_loaded_at is None:
                metrics["model_load_seconds"] = round(time.monotonic() - started, 2)
            metrics["elapsed_seconds"] = round(time.monotonic() - started, 2)
            metrics["rss_peak_mb"] = round(max(peak_rss, rss_before) / _MB, 1)
            error_message = str(exc) or type(exc).__name__
            self._mark_failed(
                transcript_id,
                podcast_id,
                model=model_name,
                error=f"{type(exc).__name__}: {error_message}",
                metrics=metrics,
            )
            if isinstance(exc, PermanentAgentError):
                raise
            if isinstance(exc, AgentError):
                raise
            raise AgentError(
                f"Transcription failed: {type(exc).__name__}: {error_message}",
                retryable=True,
            ) from exc
        finally:
            stop_sampling.set()
            if sampler.is_alive():
                sampler.join(timeout=1.0)
