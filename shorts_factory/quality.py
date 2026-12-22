"""Measured quality gate for rendered vertical Shorts.

Every check is based on the produced file or its generated ASS subtitle file,
not on flags from the editor. A failed check updates the render and clip rows
with honest status and reasons; the complete measurements are stored in
``renders.qc_report_json``.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from shorts_factory.agents.base import PermanentAgentError
from shorts_factory.clipping import load_transcript_words
from shorts_factory.clock import to_iso, utc_now
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.ingestion import resolve_stored_path

_ASS_TIME_RE = re.compile(r"^(\d+):(\d{2}):(\d{2})\.(\d{2})$")
_SUBTITLE_COLOR_RE = re.compile(r"\\c&H[0-9A-Fa-f]{6}&")


@dataclass(frozen=True, slots=True)
class QualityCheck:
    name: str
    passed: bool
    detail: str
    measured: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "detail": self.detail,
            "measured": self.measured,
        }


@dataclass(frozen=True, slots=True)
class QualityReport:
    render_id: int
    clip_id: int
    passed: bool
    checks: dict[str, dict[str, Any]]
    reasons: list[dict[str, str]]
    measured: dict[str, Any]
    qc_status: str
    render_status: str
    clip_status: str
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
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _parse_ass_time(value: str) -> int | None:
    match = _ASS_TIME_RE.match(value.strip())
    if not match:
        return None
    hours, minutes, seconds, centiseconds = (int(part) for part in match.groups())
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + centiseconds * 10


def _parse_fraction_fps(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        fraction = Fraction(raw)
        if fraction.denominator == 0:
            return None
        value = float(fraction)
        return value if value > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def _parse_loudnorm_json(stderr: str) -> dict[str, Any] | None:
    for candidate in reversed(re.findall(r"\{[^{}]*\}", stderr)):
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict) and "input_i" in parsed:
            return parsed
    return None


def _float_or_none(value: Any) -> float | None:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric):
        return None
    return numeric


class QualityGateService:
    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings

    def _load_render(self, render_id: int) -> dict[str, Any]:
        with self.database.connection() as conn:
            row = conn.execute(
                """
                SELECT r.*, c.podcast_id, c.transcript_id, c.start_ms AS clip_start_ms,
                       c.end_ms AS clip_end_ms, c.duration_ms AS clip_duration_ms,
                       c.status AS clip_status, c.title AS clip_title,
                       p.title AS podcast_title, p.source_id
                FROM renders r
                JOIN clips c ON c.id = r.clip_id
                JOIN podcasts p ON p.id = c.podcast_id
                WHERE r.id = ?
                """,
                (render_id,),
            ).fetchone()
        if row is None:
            raise PermanentAgentError(f"Render {render_id} was not found.")
        return dict(row)

    def _ffprobe_file(self, path: Path) -> tuple[dict[str, Any] | None, str]:
        command = [
            self.settings.ffprobe_path,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return None, f"ffprobe execution failed: {exc}"
        if completed.returncode != 0:
            return None, f"ffprobe failed: {completed.stderr.strip()[:500]}"
        try:
            payload = json.loads(completed.stdout)
        except ValueError as exc:
            return None, f"ffprobe returned invalid JSON: {exc}"
        if not isinstance(payload, dict):
            return None, "ffprobe returned a non-object payload."
        return payload, ""

    def _measure_loudness(self, path: Path) -> tuple[dict[str, Any] | None, str]:
        target_i = self.settings.loudnorm_integrated_lufs
        target_tp = self.settings.loudnorm_true_peak_db
        target_lra = self.settings.loudnorm_lra
        filter_spec = (
            f"loudnorm=I={target_i}:TP={target_tp}:LRA={target_lra}:print_format=json"
        )
        command = [
            self.settings.ffmpeg_path,
            "-hide_banner",
            "-nostats",
            "-i",
            str(path),
            "-af",
            filter_spec,
            "-f",
            "null",
            "-",
        ]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return None, f"loudness measurement failed: {exc}"
        if completed.returncode != 0:
            return None, f"loudnorm analysis failed: {completed.stderr.strip()[-500:]}"
        parsed = _parse_loudnorm_json(completed.stderr)
        if parsed is None:
            return None, "loudnorm analysis produced no JSON measurement."
        return parsed, ""

    def _inspect_subtitles(
        self,
        render: dict[str, Any],
        edit_plan: dict[str, Any],
    ) -> tuple[QualityCheck, dict[str, Any]]:
        captions = edit_plan.get("captions") if isinstance(edit_plan.get("captions"), dict) else {}
        ass_value = captions.get("ass_path") if isinstance(captions, dict) else None
        measured: dict[str, Any] = {"ass_path": ass_value}
        if not isinstance(ass_value, str) or not ass_value.strip():
            return (
                QualityCheck(
                    "subtitles",
                    False,
                    "edit_plan_json has no generated ASS subtitle path.",
                    measured,
                ),
                measured,
            )
        ass_path = resolve_stored_path(self.settings, ass_value)
        measured["ass_exists"] = ass_path.is_file()
        if not ass_path.is_file() or ass_path.stat().st_size <= 0:
            return (
                QualityCheck(
                    "subtitles",
                    False,
                    f"Generated ASS subtitle file is missing or empty: {ass_value}",
                    measured,
                ),
                measured,
            )
        try:
            content = ass_path.read_text(encoding="utf-8")
        except OSError as exc:
            return (
                QualityCheck(
                    "subtitles",
                    False,
                    f"Could not read ASS subtitle file: {exc}",
                    measured,
                ),
                measured,
            )
        style_line = next(
            (line for line in content.splitlines() if line.startswith("Style: Hormozi,")),
            None,
        )
        style_fields = style_line.split(",") if style_line else []
        style_font = style_fields[1] if len(style_fields) > 1 else None
        style_bold = style_fields[7] if len(style_fields) > 7 else None
        measured["style_font"] = style_font
        measured["style_bold"] = style_bold
        measured["style_valid"] = bool(
            style_line and style_font == "Arial Black" and style_bold == "-1"
        )

        events: list[dict[str, Any]] = []
        for line in content.splitlines():
            if not line.startswith("Dialogue:"):
                continue
            parts = line.split(",", 9)
            if len(parts) < 10:
                continue
            start_ms = _parse_ass_time(parts[1])
            end_ms = _parse_ass_time(parts[2])
            if start_ms is None or end_ms is None:
                continue
            events.append(
                {
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "text": parts[9],
                    "colored": bool(_SUBTITLE_COLOR_RE.search(parts[9])),
                }
            )
        measured["event_count"] = len(events)
        measured["colored_event_count"] = sum(1 for event in events if event["colored"])
        if not events:
            return (
                QualityCheck(
                    "subtitles",
                    False,
                    "ASS subtitle file contains no parseable Dialogue events.",
                    measured,
                ),
                measured,
            )

        transcript_id = int(render["transcript_id"])
        clip_start_ms = int(render["clip_start_ms"])
        clip_end_ms = int(render["clip_end_ms"])
        clip_duration_ms = int(render["clip_duration_ms"])
        expected_word_starts: list[int] = []
        for word in load_transcript_words(self.database, transcript_id):
            if word.end_ms <= clip_start_ms or word.start_ms >= clip_end_ms:
                continue
            relative = max(0, word.start_ms - clip_start_ms)
            if relative < clip_duration_ms:
                expected_word_starts.append(relative)
        tolerance_ms = self.settings.qc_subtitle_alignment_tolerance_ms
        event_starts = [int(event["start_ms"]) for event in events]
        matched_event_starts = 0
        max_error_ms = 0
        for event in events:
            if not expected_word_starts:
                break
            nearest_error = min(
                abs(int(event["start_ms"]) - value) for value in expected_word_starts
            )
            if nearest_error <= tolerance_ms:
                matched_event_starts += 1
            max_error_ms = max(max_error_ms, nearest_error)
        matched_expected = 0
        for expected in expected_word_starts:
            nearest_error = min(abs(event_start - expected) for event_start in event_starts)
            if nearest_error <= tolerance_ms:
                matched_expected += 1
        coverage = matched_expected / max(1, len(expected_word_starts))
        measurable = [event for event in events if event["end_ms"] > event["start_ms"]]
        bounds_ok = all(
            0 <= event["start_ms"] < event["end_ms"] <= clip_duration_ms + tolerance_ms
            for event in measurable
        )
        non_decreasing = all(
            left["start_ms"] <= right["start_ms"]
            for left, right in zip(events, events[1:], strict=False)
        )
        measured.update(
            {
                "expected_word_count": len(expected_word_starts),
                "matched_word_count": matched_expected,
                "matched_event_count": matched_event_starts,
                "alignment_coverage": round(coverage, 4),
                "max_alignment_error_ms": max_error_ms,
                "tolerance_ms": tolerance_ms,
                "bounds_ok": bounds_ok,
                "non_decreasing": non_decreasing,
            }
        )
        reasons: list[str] = []
        if not measured["style_valid"]:
            reasons.append(
                f"missing/wrong Hormozi style (font={style_font!r}, bold={style_bold!r})"
            )
        if measured["colored_event_count"] <= 0:
            reasons.append("no important words coloured in subtitle events")
        if matched_event_starts != len(events):
            reasons.append(
                f"{len(events) - matched_event_starts} subtitle event start(s) are not "
                f"aligned to word timestamps within {tolerance_ms} ms"
            )
        if coverage < 0.95:
            reasons.append(f"subtitle word alignment coverage is {coverage:.1%} (<95%)")
        if not bounds_ok:
            reasons.append("subtitle events fall outside the clip duration")
        if not non_decreasing:
            reasons.append("subtitle event starts are not monotonic")
        if reasons:
            return (
                QualityCheck("subtitles", False, "; ".join(reasons), measured),
                measured,
            )
        detail = (
            f"{len(events)} ASS events aligned to {len(expected_word_starts)} words "
            f"(coverage {coverage:.1%}, max error {max_error_ms} ms, tolerance "
            f"{tolerance_ms} ms), {measured['colored_event_count']} events with coloured "
            "important words, bold Arial Black Hormozi style."
        )
        return QualityCheck("subtitles", True, detail, measured), measured

    def evaluate_render(self, render_id: int) -> QualityReport:
        render = self._load_render(render_id)
        clip_id = int(render["clip_id"])
        settings = self.settings
        expected_duration_ms = int(render["clip_duration_ms"])
        expected_duration_s = expected_duration_ms / 1000.0
        tolerance_ms = settings.qc_duration_tolerance_ms
        checks: list[QualityCheck] = []
        measured: dict[str, Any] = {
            "expected_duration_ms": expected_duration_ms,
            "expected_width": settings.render_width,
            "expected_height": settings.render_height,
            "expected_fps": settings.render_fps,
        }

        stored_output = render.get("output_path")
        output_path: Path | None = None
        file_exists = False
        file_size = 0
        if isinstance(stored_output, str) and stored_output.strip():
            output_path = resolve_stored_path(settings, stored_output)
            file_exists = output_path.is_file()
            if file_exists:
                file_size = output_path.stat().st_size
        measured["output_path"] = stored_output
        measured["file_exists"] = file_exists
        measured["file_size_bytes"] = file_size
        size_ok = file_exists and 0 < file_size and file_size >= settings.qc_min_file_size_bytes
        checks.append(
            QualityCheck(
                "file_integrity",
                size_ok,
                (
                    f"Output exists with {file_size} bytes "
                    f"(minimum {settings.qc_min_file_size_bytes} bytes)."
                    if size_ok
                    else (
                        "Render output path is missing."
                        if not stored_output
                        else (
                            f"Render output file is missing: {stored_output}"
                            if not file_exists
                            else (
                                f"Render output is too small/empty: {file_size} bytes "
                                f"(minimum {settings.qc_min_file_size_bytes})."
                            )
                        )
                    )
                ),
                {"file_exists": file_exists, "file_size_bytes": file_size},
            )
        )

        probe: dict[str, Any] | None = None
        probe_error = ""
        if output_path is not None and file_exists:
            probe, probe_error = self._ffprobe_file(output_path)
        else:
            probe_error = "ffprobe skipped because output file is missing."
        measured["ffprobe_error"] = probe_error or None
        streams = probe.get("streams", []) if isinstance(probe, dict) else []
        format_info = probe.get("format", {}) if isinstance(probe, dict) else {}
        video_stream = next(
            (
                stream
                for stream in streams
                if isinstance(stream, dict) and stream.get("codec_type") == "video"
            ),
            None,
        )
        audio_stream = next(
            (
                stream
                for stream in streams
                if isinstance(stream, dict) and stream.get("codec_type") == "audio"
            ),
            None,
        )
        checks.append(
            QualityCheck(
                "ffprobe_parse",
                bool(probe is not None and not probe_error and video_stream is not None),
                (
                    "ffprobe parsed the MP4 container successfully."
                    if probe is not None and not probe_error
                    else (probe_error or "ffprobe did not return a video stream.")
                ),
                {
                    "format_name": format_info.get("format_name"),
                    "stream_count": len(streams),
                    "video_stream_present": video_stream is not None,
                },
            )
        )

        width = (
            int(video_stream.get("width"))
            if video_stream and video_stream.get("width")
            else None
        )
        height = (
            int(video_stream.get("height")) if video_stream and video_stream.get("height") else None
        )
        resolution_ok = (
            width == settings.render_width
            and height == settings.render_height
            and width * 16 == height * 9
        )
        checks.append(
            QualityCheck(
                "resolution",
                resolution_ok,
                (
                    f"Video is {width}x{height} (9:16, expected "
                    f"{settings.render_width}x{settings.render_height})."
                    if resolution_ok
                    else (
                        f"Expected {settings.render_width}x{settings.render_height} "
                        f"(9:16), measured {width}x{height}."
                    )
                ),
                {"width": width, "height": height},
            )
        )

        video_codec = video_stream.get("codec_name") if video_stream else None
        pix_fmt = video_stream.get("pix_fmt") if video_stream else None
        video_codec_ok = video_codec in ("h264",) and pix_fmt == "yuv420p"
        checks.append(
            QualityCheck(
                "video_codec",
                video_codec_ok,
                (
                    f"Video codec is {video_codec} ({pix_fmt})."
                    if video_codec_ok
                    else f"Expected H.264 yuv420p, measured codec={video_codec}, pix_fmt={pix_fmt}."
                ),
                {"codec_name": video_codec, "pix_fmt": pix_fmt},
            )
        )

        fps_candidates = []
        if video_stream:
            for key in ("avg_frame_rate", "r_frame_rate"):
                parsed_fps = _parse_fraction_fps(video_stream.get(key))
                if parsed_fps is not None:
                    fps_candidates.append((key, parsed_fps))
        measured["fps_candidates"] = dict(fps_candidates)
        measured_fps = fps_candidates[0][1] if fps_candidates else None
        fps_ok = measured_fps is not None and abs(measured_fps - settings.render_fps) <= 0.02
        checks.append(
            QualityCheck(
                "fps",
                fps_ok,
                (
                    f"Frame rate is {measured_fps:.3f} fps "
                    f"(expected {settings.render_fps})."
                    if fps_ok and measured_fps is not None
                    else f"Expected {settings.render_fps} fps, measured {measured_fps}."
                ),
                {"fps": measured_fps, "candidates": dict(fps_candidates)},
            )
        )

        format_duration_s = _float_or_none(format_info.get("duration"))
        video_duration_s = _float_or_none(video_stream.get("duration")) if video_stream else None
        audio_duration_s = _float_or_none(audio_stream.get("duration")) if audio_stream else None
        measured["format_duration_s"] = format_duration_s
        measured["video_duration_s"] = video_duration_s
        measured["audio_duration_s"] = audio_duration_s
        tolerance_s = tolerance_ms / 1000.0
        duration_errors = []
        if format_duration_s is None:
            duration_errors.append("container duration missing")
        elif abs(format_duration_s - expected_duration_s) > tolerance_s:
            duration_errors.append(
                f"container {format_duration_s:.3f}s vs expected {expected_duration_s:.3f}s"
            )
        if (
            video_duration_s is not None
            and abs(video_duration_s - expected_duration_s) > tolerance_s
        ):
            duration_errors.append(
                f"video {video_duration_s:.3f}s vs expected {expected_duration_s:.3f}s"
            )
        if (
            audio_duration_s is not None
            and abs(audio_duration_s - expected_duration_s) > tolerance_s
        ):
            duration_errors.append(
                f"audio {audio_duration_s:.3f}s vs expected {expected_duration_s:.3f}s"
            )
        min_ms = settings.min_clip_seconds * 1000
        max_ms = settings.max_clip_seconds * 1000
        if not (min_ms <= expected_duration_ms <= max_ms):
            duration_errors.append(
                f"expected clip duration {expected_duration_ms} ms outside 20-60 s"
            )
        duration_ok = not duration_errors
        checks.append(
            QualityCheck(
                "duration",
                duration_ok,
                (
                    f"Container/video/audio durations match {expected_duration_s:.2f}s "
                    f"within ±{tolerance_ms} ms."
                    if duration_ok
                    else "; ".join(duration_errors)
                ),
                {
                    "expected_s": expected_duration_s,
                    "format_s": format_duration_s,
                    "video_s": video_duration_s,
                    "audio_s": audio_duration_s,
                    "tolerance_ms": tolerance_ms,
                },
            )
        )

        audio_codec = audio_stream.get("codec_name") if audio_stream else None
        audio_channels = audio_stream.get("channels") if audio_stream else None
        audio_sample_rate = audio_stream.get("sample_rate") if audio_stream else None
        audio_ok = bool(
            audio_stream is not None
            and audio_codec == "aac"
            and isinstance(audio_channels, int)
            and audio_channels >= 1
            and isinstance(audio_sample_rate, str)
            and audio_sample_rate.isdigit()
            and int(audio_sample_rate) > 0
        )
        checks.append(
            QualityCheck(
                "audio_stream",
                audio_ok,
                (
                    f"Audio stream present: {audio_codec}, {audio_channels} channel(s), "
                    f"{audio_sample_rate} Hz."
                    if audio_ok
                    else f"No valid AAC audio stream found (codec={audio_codec}, "
                    f"channels={audio_channels}, sample_rate={audio_sample_rate})."
                ),
                {
                    "codec_name": audio_codec,
                    "channels": audio_channels,
                    "sample_rate": audio_sample_rate,
                },
            )
        )

        loudness_payload: dict[str, Any] | None = None
        loudness_error = ""
        if output_path is not None and file_exists:
            loudness_payload, loudness_error = self._measure_loudness(output_path)
        else:
            loudness_error = "loudness measurement skipped because output file is missing."
        integrated = _float_or_none(loudness_payload.get("input_i")) if loudness_payload else None
        true_peak = _float_or_none(loudness_payload.get("input_tp")) if loudness_payload else None
        lra = _float_or_none(loudness_payload.get("input_lra")) if loudness_payload else None
        measured["loudness"] = {
            "integrated_lufs": integrated,
            "true_peak_db": true_peak,
            "lra_lu": lra,
            "raw": loudness_payload,
            "error": loudness_error or None,
        }
        loudness_reasons: list[str] = []
        if loudness_error or loudness_payload is None or integrated is None:
            loudness_reasons.append(loudness_error or "loudnorm returned no integrated loudness")
        else:
            if not (
                settings.qc_loudness_min_lufs <= integrated <= settings.qc_loudness_max_lufs
            ):
                loudness_reasons.append(
                    f"integrated loudness {integrated:.2f} LUFS outside "
                    f"{settings.qc_loudness_min_lufs}..{settings.qc_loudness_max_lufs} LUFS"
                )
            if true_peak is None or true_peak > settings.qc_max_true_peak_db:
                loudness_reasons.append(
                    f"true peak {true_peak} dBTP above {settings.qc_max_true_peak_db} dBTP"
                )
        checks.append(
            QualityCheck(
                "loudness",
                not loudness_reasons,
                (
                    f"Integrated loudness {integrated:.2f} LUFS, true peak "
                    f"{true_peak:.2f} dBTP (range "
                    f"{settings.qc_loudness_min_lufs}..{settings.qc_loudness_max_lufs} LUFS, "
                    f"peak <= {settings.qc_max_true_peak_db} dBTP)."
                    if not loudness_reasons and integrated is not None and true_peak is not None
                    else "; ".join(loudness_reasons)
                ),
                {
                    "integrated_lufs": integrated,
                    "true_peak_db": true_peak,
                    "lra_lu": lra,
                    "allowed_lufs": [
                        settings.qc_loudness_min_lufs,
                        settings.qc_loudness_max_lufs,
                    ],
                    "allowed_true_peak_db": settings.qc_max_true_peak_db,
                },
            )
        )

        edit_plan = _load_json_object(render.get("edit_plan_json"))
        subtitle_check, _ = self._inspect_subtitles(render, edit_plan)
        checks.append(subtitle_check)

        check_map = {check.name: check.to_dict() for check in checks}
        reasons = [
            {"code": check.name, "message": check.detail}
            for check in checks
            if not check.passed
        ]
        passed = not reasons
        now_iso = to_iso(utc_now())
        qc_status = "passed" if passed else "failed"
        render_status = "completed" if passed else "rejected"
        clip_status = "qc_passed" if passed else "failed"
        report = {
            "render_id": render_id,
            "clip_id": clip_id,
            "passed": passed,
            "qc_status": qc_status,
            "checked_at": now_iso,
            "expected_duration_ms": expected_duration_ms,
            "checks": check_map,
            "reasons": reasons,
            "measured": measured,
            "loudness": measured.get("loudness"),
        }
        error_message = None
        if not passed:
            error_message = "Quality gate failed: " + "; ".join(
                f"{item['code']}: {item['message']}" for item in reasons
            )
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE renders
                    SET status = ?, qc_status = ?, qc_report_json = ?, error = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        render_status,
                        qc_status,
                        _json_dumps(report),
                        error_message[:1000] if error_message else None,
                        now_iso,
                        render_id,
                    ),
                )
                if passed:
                    conn.execute(
                        """
                        UPDATE clips
                        SET status = 'qc_passed', updated_at = ?
                        WHERE id = ? AND status IN ('rendered', 'editing', 'selected', 'candidate')
                        """,
                        (now_iso, clip_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE clips
                        SET status = 'failed', updated_at = ?
                        WHERE id = ? AND status <> 'published'
                        """,
                        (now_iso, clip_id),
                    )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return QualityReport(
            render_id=render_id,
            clip_id=clip_id,
            passed=passed,
            checks=check_map,
            reasons=reasons,
            measured=measured,
            qc_status=qc_status,
            render_status=render_status,
            clip_status=clip_status,
            checked_at=now_iso,
        )
