"""Vertical Short rendering: word-synced captions, motion zoom and loudnorm.

The renderer is intentionally local and honest:

* The episode here is audio-only, so the visual source is the episode's own
  cover artwork downloaded from ``podcasts.thumbnail_url`` (cached under
  ``data/thumbnails``) and reframed/cropped to 9:16. If a podcast has no
  artwork URL, a plain colour background is used and that fallback is recorded
  in ``edit_plan_json``.
* Captions are generated as ASS events whose start times are the clip-relative
  word start timestamps, with one main content word coloured yellow in every
  event (``hormozi-word-sync-v1``).
* Video zoom has a gentle breathing baseline and deterministic pulses around
  the highest-importance spoken words.
* Audio is trimmed to the clip and normalised with FFmpeg ``loudnorm``
  (I=-14 LUFS, TP=-1.5 dB, LRA=11).
* FFmpeg wall time and peak RSS are measured with psutil and persisted in
  ``renders.metrics_json``. No render is fabricated or faked.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import psutil

from shorts_factory.agents.base import AgentError, PermanentAgentError
from shorts_factory.clipping import TranscriptWord, load_transcript_words, word_importance
from shorts_factory.clock import to_iso, utc_now
from shorts_factory.config import PROJECT_ROOT, Settings
from shorts_factory.database import Database
from shorts_factory.ingestion import resolve_stored_path

_MB = 1024 * 1024
_ALLOWED_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}


@dataclass(frozen=True, slots=True)
class CaptionWord:
    position: int
    text: str
    start_ms: int
    end_ms: int
    probability: float | None


@dataclass(frozen=True, slots=True)
class CaptionEvent:
    start_ms: int
    end_ms: int
    text: str
    word_position: int
    word_text: str


@dataclass(frozen=True, slots=True)
class CaptionPlan:
    events: tuple[CaptionEvent, ...]
    important_words: tuple[dict[str, Any], ...]
    ass_text: str
    group_count: int


@dataclass(frozen=True, slots=True)
class RenderOutcome:
    render_id: int
    clip_id: int
    version: int
    status: str
    output_path: str | None
    thumbnail_path: str | None
    width: int
    height: int
    fps: int
    duration_ms: int
    file_size_bytes: int | None
    video_codec: str | None
    audio_codec: str | None
    qc_status: str
    edit_plan: dict[str, Any]
    metrics: dict[str, Any]
    already_rendered: bool
    ass_path: str | None = None
    caption_event_count: int = 0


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


def _ass_time(ms: int) -> str:
    total_cs = max(0, int(round(ms / 10.0)))
    hours, remainder = divmod(total_cs, 360_000)
    minutes, remainder = divmod(remainder, 6000)
    seconds, centiseconds = divmod(remainder, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{centiseconds:02d}"


def _ass_escape(text: str) -> str:
    cleaned = re.sub(r"[\r\n]+", " ", text)
    cleaned = cleaned.replace("{", "(").replace("}", ")")
    cleaned = cleaned.replace("\\", "/")
    return " ".join(cleaned.split()).upper()


def clip_caption_words(
    words: list[TranscriptWord], *, clip_start_ms: int, clip_end_ms: int
) -> list[CaptionWord]:
    clip_duration_ms = clip_end_ms - clip_start_ms
    result: list[CaptionWord] = []
    for word in words:
        if word.end_ms <= clip_start_ms or word.start_ms >= clip_end_ms:
            continue
        relative_start = max(0, word.start_ms - clip_start_ms)
        relative_end = min(clip_duration_ms, max(relative_start + 1, word.end_ms - clip_start_ms))
        if not word.text.strip():
            continue
        result.append(
            CaptionWord(
                position=word.position,
                text=word.text.strip(),
                start_ms=relative_start,
                end_ms=relative_end,
                probability=word.probability,
            )
        )
    result.sort(key=lambda item: (item.start_ms, item.position))
    return result


def _group_caption_words(
    words: list[CaptionWord],
    *,
    max_words: int = 4,
    max_chars: int = 18,
    max_gap_ms: int = 550,
    max_group_duration_ms: int = 1800,
) -> list[list[CaptionWord]]:
    groups: list[list[CaptionWord]] = []
    current: list[CaptionWord] = []
    for word in words:
        if current and word.start_ms - current[-1].end_ms > max_gap_ms:
            groups.append(current)
            current = []
        if current:
            candidate_text = " ".join([*(item.text for item in current), word.text])
            if (
                len(current) >= max_words
                or len(candidate_text) > max_chars
                or word.start_ms - current[0].start_ms > max_group_duration_ms
            ):
                groups.append(current)
                current = []
        current.append(word)
        if re.search(r"[.!?][\"'”’)\]]?$", word.text):
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    return groups


def _pick_important_word_indexes(
    group: list[CaptionWord],
) -> dict[int, float]:
    scored: list[tuple[float, int, CaptionWord]] = []
    for index, word in enumerate(group):
        importance = word_importance(word.text)
        if importance > 0:
            scored.append((importance, -index, word))
    if not scored:
        return {}
    scored.sort(key=lambda item: (-item[0], -item[1]))
    best_importance, minus_index, _ = scored[0]
    if best_importance < 1.0:
        return {}
    chosen = {-minus_index: best_importance}
    if len(group) >= 4 and len(scored) >= 2:
        second_importance, minus_second, _ = scored[1]
        if second_importance >= 2.5:
            chosen[-minus_second] = second_importance
    return chosen


def _progressive_text(
    group: list[CaptionWord], visible_count: int, important_indexes: dict[int, float]
) -> str:
    pieces: list[str] = []
    for index in range(visible_count):
        token = _ass_escape(group[index].text)
        if index in important_indexes:
            token = r"{\c&H00D4FF&}" + token + r"{\c&H00FFFFFF&}"
        pieces.append(token)
    return " ".join(pieces)


def build_caption_plan(
    words: list[TranscriptWord],
    *,
    clip_start_ms: int,
    clip_end_ms: int,
    font_name: str = "Arial Black",
    font_size: int = 88,
) -> CaptionPlan:
    clip_duration_ms = clip_end_ms - clip_start_ms
    caption_words = clip_caption_words(
        words, clip_start_ms=clip_start_ms, clip_end_ms=clip_end_ms
    )
    if not caption_words:
        raise PermanentAgentError(
            f"No transcript words fall inside clip {clip_start_ms}-{clip_end_ms} ms; "
            "cannot generate word-synced captions."
        )
    groups = _group_caption_words(caption_words)
    important_metadata: list[dict[str, Any]] = []
    events: list[CaptionEvent] = []
    for group_index, group in enumerate(groups):
        important = _pick_important_word_indexes(group)
        for index, importance in sorted(important.items()):
            important_metadata.append(
                {
                    "word": group[index].text,
                    "text_upper": _ass_escape(group[index].text),
                    "group_index": group_index,
                    "word_position": group[index].position,
                    "start_ms": group[index].start_ms,
                    "importance": round(importance, 3),
                }
            )
        next_group_start = (
            groups[group_index + 1][0].start_ms if group_index + 1 < len(groups) else None
        )
        for index, word in enumerate(group):
            start_ms = word.start_ms
            if index + 1 < len(group):
                end_ms = max(group[index + 1].start_ms, start_ms + 30)
            else:
                end_ms = max(word.end_ms, start_ms + 80) + 180
                if next_group_start is not None:
                    end_ms = min(end_ms, next_group_start)
                end_ms = min(end_ms, clip_duration_ms)
            if end_ms <= start_ms:
                end_ms = min(clip_duration_ms, start_ms + 60)
            if end_ms <= start_ms:
                continue
            events.append(
                CaptionEvent(
                    start_ms=start_ms,
                    end_ms=end_ms,
                    text=_progressive_text(group, index + 1, important),
                    word_position=word.position,
                    word_text=word.text,
                )
            )
    if not events:
        raise PermanentAgentError("Caption generation produced no ASS events.")
    header = "\n".join(
        [
            "[Script Info]",
            "ScriptType: v4.00+",
            "PlayResX: 1080",
            "PlayResY: 1920",
            "WrapStyle: 2",
            "ScaledBorderAndShadow: yes",
            "YCbCr Matrix: TV.709",
            "",
            "[V4+ Styles]",
            (
                "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
                "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
                "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
                "Alignment, MarginL, MarginR, MarginV, Encoding"
            ),
            (
                f"Style: Hormozi,{font_name},{font_size},&H00FFFFFF,&H0000D4FF,"
                "&H00000000,&H99000000,-1,0,0,0,100,100,0,0,1,8,4,5,0,0,0,1"
            ),
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]
    )
    dialogue_lines = [
        (
            f"Dialogue: 0,{_ass_time(event.start_ms)},{_ass_time(event.end_ms)},"
            f"Hormozi,,0,0,0,,{{\\an5\\pos(540,1180)}}{event.text}"
        )
        for event in events
    ]
    ass_text = header + "\n" + "\n".join(dialogue_lines) + "\n"
    return CaptionPlan(
        events=tuple(events),
        important_words=tuple(important_metadata),
        ass_text=ass_text,
        group_count=len(groups),
    )


def detect_zoom_moments(caption_words: list[CaptionWord]) -> list[dict[str, Any]]:
    candidates: list[tuple[float, CaptionWord]] = []
    for word in caption_words:
        importance = word_importance(word.text)
        if importance >= 1.75:
            candidates.append((importance, word))
    candidates.sort(key=lambda item: (-item[0], item[1].start_ms, item[1].position))
    moments: list[dict[str, Any]] = []
    for importance, word in candidates:
        if len(moments) >= 2:
            break
        moment_start = max(0, word.start_ms - 250)
        moment_end = max(word.end_ms + 1100, moment_start + 900)
        if any(
            moment_start < existing["end_ms"] and existing["start_ms"] < moment_end
            for existing in moments
        ):
            continue
        moments.append(
            {
                "start_ms": int(moment_start),
                "end_ms": int(moment_end),
                "word": word.text,
                "importance": round(importance, 3),
            }
        )
    moments.sort(key=lambda item: item["start_ms"])
    return moments


def _build_zoom_expression(duration_s: float, moments: list[dict[str, Any]]) -> str:
    safe_duration = max(duration_s, 1.0)
    expression = f"1.06+0.02*sin(2*PI*in_time/{safe_duration:.3f})"
    for moment in moments:
        start = moment["start_ms"] / 1000.0
        end = moment["end_ms"] / 1000.0
        ramp = min(0.5, max(0.1, (end - start) / 2.0))
        pulse = (
            f"min(max((in_time-{start:.3f})/{ramp:.3f},0),1)*"
            f"min(max(({end:.3f}-in_time)/{ramp:.3f},0),1)"
        )
        expression += f"+0.10*{pulse}"
    return expression


def _resolve_artwork(
    settings: Settings, thumbnail_url: str | None
) -> tuple[Path | None, dict[str, Any]]:
    if not thumbnail_url:
        return None, {
            "source": "lavfi_color_fallback",
            "reason": "episode has no thumbnail_url",
            "color": "0x17263b",
        }
    parsed = urlsplit(thumbnail_url)
    if parsed.scheme not in ("http", "https"):
        raise PermanentAgentError(f"Unsupported episode thumbnail URL: {thumbnail_url!r}")
    suffix = Path(parsed.path).suffix.lower()
    if suffix not in _ALLOWED_IMAGE_SUFFIXES:
        suffix = ".img"
    digest = hashlib.sha256(thumbnail_url.encode("utf-8")).hexdigest()[:24]
    settings.thumbnails_dir.mkdir(parents=True, exist_ok=True)
    cached = settings.thumbnails_dir / f"artwork-{digest}{suffix}"
    if cached.is_file() and cached.stat().st_size > 0:
        info = {
            "source": "cached_episode_artwork",
            "artwork_url": thumbnail_url,
            "artwork_path": settings.display_path(cached),
            "artwork_bytes": cached.stat().st_size,
        }
        return cached, info
    part_path = cached.with_name(cached.name + ".part")
    timeout = httpx.Timeout(settings.artwork_download_timeout_seconds, connect=15.0)
    total = 0
    content_type = ""
    final_url = thumbnail_url
    try:
        with httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            trust_env=False,
            headers={"User-Agent": settings.discovery_user_agent},
        ) as client:
            with client.stream("GET", thumbnail_url) as response:
                if response.status_code >= 400:
                    retryable = (
                        response.status_code in (408, 425, 429)
                        or response.status_code >= 500
                    )
                    raise AgentError(
                        f"HTTP {response.status_code} downloading episode artwork "
                        f"{thumbnail_url}",
                        retryable=retryable,
                    )
                content_type = response.headers.get("content-type", "")
                if content_type and not content_type.lower().startswith("image/"):
                    raise PermanentAgentError(
                        f"Episode artwork URL returned non-image content-type {content_type!r}."
                    )
                final_url = str(response.url)
                with part_path.open("wb") as handle:
                    for chunk in response.iter_bytes(chunk_size=262_144):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > settings.artwork_max_bytes:
                            raise PermanentAgentError(
                                f"Episode artwork exceeded {settings.artwork_max_bytes} bytes."
                            )
                        handle.write(chunk)
                    handle.flush()
                    os.fsync(handle.fileno())
    except httpx.HTTPError as exc:
        part_path.unlink(missing_ok=True)
        raise AgentError(
            f"Network error downloading episode artwork {thumbnail_url}: {exc}",
            retryable=True,
        ) from exc
    except AgentError:
        part_path.unlink(missing_ok=True)
        raise
    if total <= 0 or not part_path.is_file():
        part_path.unlink(missing_ok=True)
        raise AgentError("Downloaded episode artwork is empty.", retryable=True)
    os.replace(part_path, cached)
    info = {
        "source": "downloaded_episode_artwork",
        "artwork_url": thumbnail_url,
        "artwork_final_url": final_url,
        "artwork_path": settings.display_path(cached),
        "artwork_bytes": total,
        "content_type": content_type,
    }
    return cached, info


def _probe_image_dimensions(ffprobe_path: str, path: Path) -> tuple[int, int]:
    try:
        completed = subprocess.run(
            [
                ffprobe_path,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AgentError(f"Could not probe episode artwork: {exc}", retryable=True) from exc
    if completed.returncode != 0:
        raise AgentError(
            f"Episode artwork is not a readable image: {completed.stderr.strip()[:300]}",
            retryable=True,
        )
    try:
        payload = json.loads(completed.stdout)
        stream = payload["streams"][0]
        return int(stream["width"]), int(stream["height"])
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise AgentError("Could not determine episode artwork dimensions.", retryable=True) from exc


def _sample_process_peak(pid: int, stop: threading.Event, result: dict[str, int]) -> None:
    try:
        process = psutil.Process(pid)
    except psutil.Error:
        return
    while not stop.is_set():
        try:
            rss = int(process.memory_info().rss)
        except psutil.Error:
            break
        if rss > result.get("peak_rss_bytes", 0):
            result["peak_rss_bytes"] = rss
        stop.wait(0.1)


def _run_measured_command(
    command: list[str], *, timeout_seconds: float
) -> dict[str, Any]:
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            command,
            cwd=str(PROJECT_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        raise AgentError(f"Could not start FFmpeg: {exc}", retryable=True) from exc
    usage: dict[str, int] = {"peak_rss_bytes": 0}
    stop_sampler = threading.Event()
    sampler = threading.Thread(
        target=_sample_process_peak,
        args=(process.pid, stop_sampler, usage),
        name="sf-ffmpeg-rss-sampler",
        daemon=True,
    )
    sampler.start()
    timed_out = False
    try:
        stdout, stderr = process.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        process.kill()
        stdout, stderr = process.communicate()
    finally:
        stop_sampler.set()
        sampler.join(timeout=2.0)
    elapsed = time.monotonic() - started
    peak_rss_bytes = usage.get("peak_rss_bytes", 0)
    if peak_rss_bytes == 0:
        try:
            peak_rss_bytes = int(psutil.Process(process.pid).memory_info().rss)
        except psutil.Error:
            peak_rss_bytes = 0
    return {
        "returncode": process.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "elapsed_seconds": round(elapsed, 2),
        "peak_rss_bytes": peak_rss_bytes,
        "peak_rss_mb": round(peak_rss_bytes / _MB, 1),
        "timed_out": timed_out,
    }


class RenderingService:
    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings

    def _load_clip(self, clip_id: int) -> dict[str, Any]:
        with self.database.connection() as conn:
            row = conn.execute(
                """
                SELECT c.*, p.title AS podcast_title, p.local_audio_path,
                       p.thumbnail_url, p.source_id, p.status AS podcast_status,
                       p.duration_ms AS podcast_duration_ms
                FROM clips c
                JOIN podcasts p ON p.id = c.podcast_id
                WHERE c.id = ?
                """,
                (clip_id,),
            ).fetchone()
        if row is None:
            raise PermanentAgentError(f"Clip {clip_id} was not found.")
        return dict(row)

    def _existing_completed_render(
        self, clip_id: int
    ) -> RenderOutcome | None:
        with self.database.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM renders
                WHERE clip_id = ? AND status = 'completed'
                ORDER BY version DESC LIMIT 1
                """,
                (clip_id,),
            ).fetchone()
        if row is None or not row["output_path"]:
            return None
        output_path = resolve_stored_path(self.settings, row["output_path"])
        if not output_path.is_file() or output_path.stat().st_size <= 0:
            return None
        edit_plan = _load_json_object(row["edit_plan_json"])
        metrics = _load_json_object(row["metrics_json"])
        captions = edit_plan.get("captions") if isinstance(edit_plan.get("captions"), dict) else {}
        return RenderOutcome(
            render_id=int(row["id"]),
            clip_id=clip_id,
            version=int(row["version"]),
            status="already_rendered",
            output_path=row["output_path"],
            thumbnail_path=row["thumbnail_path"],
            width=int(row["width"]),
            height=int(row["height"]),
            fps=int(row["fps"]),
            duration_ms=int(row["duration_ms"] or 0),
            file_size_bytes=row["file_size_bytes"],
            video_codec=row["video_codec"],
            audio_codec=row["audio_codec"],
            qc_status=row["qc_status"],
            edit_plan=edit_plan,
            metrics=metrics,
            already_rendered=True,
            ass_path=captions.get("ass_path") if isinstance(captions, dict) else None,
            caption_event_count=int(captions.get("event_count", 0)) if captions else 0,
        )

    def _begin_render(
        self, clip_id: int, duration_ms: int, now_iso: str
    ) -> int:
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) + 1 AS next_version "
                    "FROM renders WHERE clip_id = ?",
                    (clip_id,),
                ).fetchone()
                version = int(row["next_version"])
                cursor = conn.execute(
                    """
                    INSERT INTO renders (
                        clip_id, version, status, width, height, fps, duration_ms,
                        subtitle_style, edit_plan_json, qc_status, started_at,
                        created_at, updated_at
                    )
                    VALUES (?, ?, 'rendering', ?, ?, ?, ?, 'hormozi-word-sync-v1',
                            '{}', 'pending', ?, ?, ?)
                    """,
                    (
                        clip_id,
                        version,
                        self.settings.render_width,
                        self.settings.render_height,
                        self.settings.render_fps,
                        duration_ms,
                        now_iso,
                        now_iso,
                        now_iso,
                    ),
                )
                assert cursor.lastrowid is not None
                render_id = int(cursor.lastrowid)
                conn.execute(
                    """
                    UPDATE clips
                    SET status = 'editing', updated_at = ?
                    WHERE id = ? AND status <> 'published'
                    """,
                    (now_iso, clip_id),
                )
                conn.execute("COMMIT")
                return render_id
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def _fail_render(
        self,
        render_id: int,
        clip_id: int,
        *,
        error: str,
        edit_plan: dict[str, Any],
        metrics: dict[str, Any],
    ) -> None:
        now_iso = to_iso(utc_now())
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE renders
                    SET status = 'failed',
                        error = ?,
                        edit_plan_json = ?,
                        metrics_json = ?,
                        completed_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        error[:1000],
                        _json_dumps(edit_plan),
                        _json_dumps(metrics),
                        now_iso,
                        now_iso,
                        render_id,
                    ),
                )
                conn.execute(
                    """
                    UPDATE clips
                    SET status = 'failed', updated_at = ?
                    WHERE id = ? AND status IN ('editing', 'rendered')
                    """,
                    (now_iso, clip_id),
                )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def _complete_render(
        self,
        render_id: int,
        clip_id: int,
        *,
        output_rel: str,
        thumbnail_rel: str | None,
        file_size_bytes: int,
        edit_plan: dict[str, Any],
        metrics: dict[str, Any],
    ) -> None:
        now_iso = to_iso(utc_now())
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE renders
                    SET status = 'completed',
                        output_path = ?,
                        thumbnail_path = ?,
                        duration_ms = ?,
                        video_codec = ?,
                        audio_codec = ?,
                        file_size_bytes = ?,
                        edit_plan_json = ?,
                        metrics_json = ?,
                        qc_status = 'pending',
                        error = NULL,
                        completed_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        output_rel,
                        thumbnail_rel,
                        int(metrics.get("clip_duration_ms", 0)),
                        self.settings.video_encoder,
                        "aac",
                        file_size_bytes,
                        _json_dumps(edit_plan),
                        _json_dumps(metrics),
                        now_iso,
                        now_iso,
                        render_id,
                    ),
                )
                conn.execute(
                    """
                    UPDATE clips
                    SET status = 'rendered', updated_at = ?
                    WHERE id = ? AND status IN ('selected', 'candidate', 'editing', 'failed')
                    """,
                    (now_iso, clip_id),
                )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def render_clip(self, clip_id: int) -> RenderOutcome:
        clip = self._load_clip(clip_id)
        existing = self._existing_completed_render(clip_id)
        if existing is not None:
            return existing

        stored_audio = clip.get("local_audio_path")
        if not stored_audio:
            raise PermanentAgentError(f"Podcast {clip['podcast_id']} has no local audio file.")
        audio_path = resolve_stored_path(self.settings, stored_audio)
        if not audio_path.is_file() or audio_path.stat().st_size <= 0:
            raise PermanentAgentError(
                f"Local audio file for podcast {clip['podcast_id']} is missing or empty."
            )
        self.settings.ensure_directories()

        transcript_row = None
        with self.database.connection() as conn:
            transcript_row = conn.execute(
                "SELECT id FROM transcripts WHERE podcast_id = ? AND status = 'completed'",
                (clip["podcast_id"],),
            ).fetchone()
        if transcript_row is None:
            raise PermanentAgentError(
                f"Podcast {clip['podcast_id']} has no completed transcript."
            )
        transcript_id = int(transcript_row["id"])
        words = load_transcript_words(self.database, transcript_id)
        clip_start_ms = int(clip["start_ms"])
        clip_end_ms = int(clip["end_ms"])
        duration_ms = clip_end_ms - clip_start_ms
        duration_s = duration_ms / 1000.0
        caption_words = clip_caption_words(
            words, clip_start_ms=clip_start_ms, clip_end_ms=clip_end_ms
        )

        now_iso = to_iso(utc_now())
        render_id = self._begin_render(clip_id, duration_ms, now_iso)
        version_row = None
        with self.database.connection() as conn:
            version_row = conn.execute(
                "SELECT version FROM renders WHERE id = ?", (render_id,)
            ).fetchone()
        version = int(version_row["version"])
        output_path = self.settings.renders_dir / f"clip-{clip_id}-v{version}.mp4"
        temp_output_path = self.settings.renders_dir / f"clip-{clip_id}-v{version}.part.mp4"
        ass_path = self.settings.renders_dir / f"clip-{clip_id}-v{version}.ass"
        thumbnail_path = self.settings.thumbnails_dir / f"clip-{clip_id}-v{version}.jpg"

        edit_plan: dict[str, Any] = {
            "clip_id": clip_id,
            "render_version": version,
            "podcast_id": int(clip["podcast_id"]),
            "clip_start_ms": clip_start_ms,
            "clip_end_ms": clip_end_ms,
            "clip_duration_ms": duration_ms,
            "render_engine": "ffmpeg",
            "visual": {},
            "audio": {
                "source": str(stored_audio),
                "clip_start_ms": clip_start_ms,
                "clip_end_ms": clip_end_ms,
                "loudnorm": {
                    "integrated_lufs": self.settings.loudnorm_integrated_lufs,
                    "true_peak_db": self.settings.loudnorm_true_peak_db,
                    "lra": self.settings.loudnorm_lra,
                },
            },
            "captions": {
                "style": "hormozi-word-sync-v1",
                "font": "Arial Black",
                "font_size": 88,
                "outline": 8,
                "shadow": 4,
                "ass_path": self.settings.display_path(ass_path),
                "event_count": 0,
                "important_word_count": 0,
            },
        }
        metrics: dict[str, Any] = {
            "clip_duration_ms": duration_ms,
            "width": self.settings.render_width,
            "height": self.settings.render_height,
            "fps": self.settings.render_fps,
            "render_threads": self.settings.render_threads,
            "render_preset": self.settings.render_preset,
            "render_crf": self.settings.render_crf,
            "ram_budget_mb": self.settings.render_max_peak_ram_mb,
        }
        try:
            caption_plan = build_caption_plan(
                words,
                clip_start_ms=clip_start_ms,
                clip_end_ms=clip_end_ms,
                font_name="Arial Black",
                font_size=88,
            )
            ass_path.write_text(caption_plan.ass_text, encoding="utf-8")
            edit_plan["captions"].update(
                {
                    "event_count": len(caption_plan.events),
                    "group_count": caption_plan.group_count,
                    "important_word_count": len(caption_plan.important_words),
                    "important_words": list(caption_plan.important_words),
                }
            )
            metrics["caption_event_count"] = len(caption_plan.events)
            metrics["caption_group_count"] = caption_plan.group_count

            artwork_path, artwork_info = _resolve_artwork(
                self.settings, clip.get("thumbnail_url")
            )
            edit_plan["visual"] = artwork_info
            if artwork_path is not None:
                artwork_width, artwork_height = _probe_image_dimensions(
                    self.settings.ffprobe_path, artwork_path
                )
                artwork_info["artwork_width"] = artwork_width
                artwork_info["artwork_height"] = artwork_height
            zoom_moments = detect_zoom_moments(caption_words)
            edit_plan["visual"].update(
                {
                    "crop": "portrait_center_9x16" if artwork_path else "colour_fallback",
                    "crop_scale": "1620x2880_pre_zoom_to_1080x1920",
                    "zoom": {
                        "base": 1.06,
                        "breathing_amplitude": 0.02,
                        "key_moment_pulse": 0.10,
                        "key_moments": zoom_moments,
                    },
                }
            )
            zoom_expression = _build_zoom_expression(duration_s, zoom_moments)
            if artwork_path is not None:
                video_input_args = [
                    "-loop",
                    "1",
                    "-framerate",
                    str(self.settings.render_fps),
                    "-i",
                    str(artwork_path),
                ]
            else:
                video_input_args = [
                    "-f",
                    "lavfi",
                    "-i",
                    f"color=c=0x17263b:s=1620x2880:r={self.settings.render_fps}:d={duration_s:.3f}",
                ]
            period = max(4.0, min(duration_s, 12.0))
            x_expression = (
                f"iw/2-(iw/zoom/2)+24*sin(2*PI*in_time/{period:.3f})"
                if artwork_path is not None
                else "iw/2-(iw/zoom/2)"
            )
            y_expression = (
                f"ih/2-(ih/zoom/2)+12*sin(2*PI*in_time/{period:.3f}+0.8)"
                if artwork_path is not None
                else "ih/2-(ih/zoom/2)"
            )
            ass_rel = self.settings.display_path(ass_path).replace("\\", "/")
            filter_complex = (
                "[0:v]scale=1620:2880:force_original_aspect_ratio=increase,"
                "crop=1620:2880,"
                f"zoompan=z='{zoom_expression}':x='{x_expression}':y='{y_expression}':"
                f"d=1:s={self.settings.render_width}x{self.settings.render_height}:"
                f"fps={self.settings.render_fps},"
                f"ass=filename='{ass_rel}',format=yuv420p[vout];"
                f"[1:a]atrim=start={clip_start_ms / 1000.0:.6f}:"
                f"end={clip_end_ms / 1000.0:.6f},asetpts=PTS-STARTPTS,"
                "aresample=48000,"
                f"loudnorm=I={self.settings.loudnorm_integrated_lufs}:"
                f"TP={self.settings.loudnorm_true_peak_db}:"
                f"LRA={self.settings.loudnorm_lra},"
                "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[aout]"
            )
            command = [
                self.settings.ffmpeg_path,
                "-y",
                "-hide_banner",
                "-nostats",
                "-loglevel",
                "error",
                *video_input_args,
                "-i",
                str(audio_path),
                "-filter_complex",
                filter_complex,
                "-map",
                "[vout]",
                "-map",
                "[aout]",
                "-t",
                f"{duration_s:.3f}",
                "-r",
                str(self.settings.render_fps),
                "-c:v",
                self.settings.video_encoder,
                "-preset",
                self.settings.render_preset,
                "-crf",
                str(self.settings.render_crf),
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "48000",
                "-threads",
                str(self.settings.render_threads),
                "-movflags",
                "+faststart",
                str(temp_output_path),
            ]
            edit_plan["ffmpeg_filter_complex"] = filter_complex
            run = _run_measured_command(
                command, timeout_seconds=self.settings.render_timeout_seconds
            )
            metrics.update(
                {
                    "ffmpeg_elapsed_seconds": run["elapsed_seconds"],
                    "ffmpeg_peak_rss_mb": run["peak_rss_mb"],
                    "ffmpeg_returncode": run["returncode"],
                    "ffmpeg_timed_out": bool(run["timed_out"]),
                }
            )
            metrics["within_ram_budget"] = bool(
                run["peak_rss_mb"] <= self.settings.render_max_peak_ram_mb
            )
            if run["timed_out"]:
                raise AgentError(
                    f"FFmpeg timed out after {self.settings.render_timeout_seconds}s.",
                    retryable=True,
                )
            if run["returncode"] != 0:
                raise AgentError(
                    f"FFmpeg failed with exit code {run['returncode']}: "
                    f"{run['stderr'].strip()[-800:]}",
                    retryable=True,
                )
            if not temp_output_path.is_file() or temp_output_path.stat().st_size <= 0:
                raise AgentError("FFmpeg produced no output file.", retryable=True)
            os.replace(temp_output_path, output_path)
            file_size = output_path.stat().st_size
            metrics["output_bytes"] = file_size
            metrics["output_path"] = self.settings.display_path(output_path)

            thumbnail_rel: str | None = None
            try:
                thumb_command = [
                    self.settings.ffmpeg_path,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-ss",
                    f"{min(1.5, duration_s / 2.0):.3f}",
                    "-i",
                    str(output_path),
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale=360:640",
                    "-q:v",
                    "3",
                    str(thumbnail_path),
                ]
                thumb = _run_measured_command(thumb_command, timeout_seconds=30.0)
                if (
                    thumb["returncode"] == 0
                    and thumbnail_path.is_file()
                    and thumbnail_path.stat().st_size > 0
                ):
                    thumbnail_rel = self.settings.display_path(thumbnail_path)
                    edit_plan["thumbnail"] = {
                        "path": thumbnail_rel,
                        "source": "extracted_from_render",
                    }
            except AgentError:
                thumbnail_rel = None

            self._complete_render(
                render_id,
                clip_id,
                output_rel=self.settings.display_path(output_path),
                thumbnail_rel=thumbnail_rel,
                file_size_bytes=file_size,
                edit_plan=edit_plan,
                metrics=metrics,
            )
            return RenderOutcome(
                render_id=render_id,
                clip_id=clip_id,
                version=version,
                status="rendered",
                output_path=self.settings.display_path(output_path),
                thumbnail_path=thumbnail_rel,
                width=self.settings.render_width,
                height=self.settings.render_height,
                fps=self.settings.render_fps,
                duration_ms=duration_ms,
                file_size_bytes=file_size,
                video_codec=self.settings.video_encoder,
                audio_codec="aac",
                qc_status="pending",
                edit_plan=edit_plan,
                metrics=metrics,
                already_rendered=False,
                ass_path=self.settings.display_path(ass_path),
                caption_event_count=len(caption_plan.events),
            )
        except Exception as exc:
            temp_output_path.unlink(missing_ok=True)
            error_message = str(exc) or type(exc).__name__
            self._fail_render(
                render_id,
                clip_id,
                error=f"{type(exc).__name__}: {error_message}"[:1000],
                edit_plan=edit_plan,
                metrics=metrics,
            )
            if isinstance(exc, PermanentAgentError):
                raise
            if isinstance(exc, AgentError):
                raise
            raise AgentError(
                f"Rendering failed for clip {clip_id}: {type(exc).__name__}: {error_message}",
                retryable=True,
            ) from exc

