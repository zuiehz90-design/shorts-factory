from __future__ import annotations

import json

import pytest

from shorts_factory.clipping import (
    RUBRIC_VERSION,
    SCORING_MODEL,
    CandidateWindow,
    ClipDetectionService,
    ScoredCandidate,
    TranscriptWord,
    clip_dedupe_hash,
    score_candidate,
    select_non_overlapping,
)
from shorts_factory.config import Settings
from shorts_factory.database import Database
from shorts_factory.quality import QualityGateService
from shorts_factory.rendering import build_caption_plan


def _words_for_passage(
    *,
    sentences: list[str],
    start_ms: int,
    total_duration_ms: int,
    words_per_sentence: int = 8,
) -> tuple[list[TranscriptWord], int]:
    """Build synthetic word timestamps spread evenly through the duration."""
    tokens: list[tuple[str, int]] = []
    for sentence_index, sentence in enumerate(sentences):
        words = sentence.split()
        if len(words) > words_per_sentence:
            # Keep the sentence's punctuation on the final word.
            head = words[: words_per_sentence - 1]
            tail = " ".join(words[words_per_sentence - 1 :])
            words = [*head, tail]
        for index, word in enumerate(words):
            is_last = sentence_index == len(sentences) - 1 and index == len(words) - 1
            text = word if is_last or index < len(words) - 1 else word
            if index == len(words) - 1 and sentence.strip().endswith((".", "?", "!")):
                punctuation = sentence.strip()[-1]
                text = text.rstrip(".,!?") + punctuation
            tokens.append((text, sentence_index))
    step = total_duration_ms // max(1, len(tokens))
    words: list[TranscriptWord] = []
    cursor = start_ms
    for position, (text, sentence_index) in enumerate(tokens):
        words.append(
            TranscriptWord(
                position=position,
                segment_index=sentence_index,
                word_index=position,
                start_ms=cursor,
                end_ms=cursor + max(100, step - 40),
                text=text,
                probability=0.94,
            )
        )
        cursor += step
    return words, cursor


def _make_window(text: str, sentences: list[str], *, start_ms: int = 0) -> CandidateWindow:
    words, end_ms = _words_for_passage(
        sentences=sentences,
        start_ms=start_ms,
        total_duration_ms=30_000,
    )
    duration = end_ms - start_ms
    return CandidateWindow(
        start_word_position=0,
        end_word_position=len(words) - 1,
        start_ms=start_ms,
        end_ms=end_ms,
        duration_ms=duration,
        text=text,
        sentence_texts=tuple(sentences),
        words=tuple(words),
        sentence_starts=(0,),
    )


def _insert_transcript_fixture(database: Database) -> tuple[int, int]:
    """Insert a podcast with three separated strong passages."""
    with database.connection() as conn:
        source_id = conn.execute(
            """
            INSERT INTO sources (name, platform, url, language, rights_status, active)
            VALUES ('Synthetic Show', 'rss', 'https://example.com/feed.xml', 'en', 'verified', 1)
            """
        ).lastrowid
        podcast_id = conn.execute(
            """
            INSERT INTO podcasts (
                source_id, external_id, title, webpage_url, media_url, language, status
            )
            VALUES (?, 'ep-1', 'Synthetic Episode', 'https://example.com/ep',
                    'https://example.com/audio.mp3', 'en', 'transcribed')
            """,
            (source_id,),
        ).lastrowid
        transcript_id = conn.execute(
            """
            INSERT INTO transcripts (
                podcast_id, status, model, language, duration_ms, segment_count, word_count
            )
            VALUES (?, 'completed', 'test-model', 'en', 100000, 0, 0)
            """,
            (podcast_id,),
        ).lastrowid
        assert podcast_id is not None and transcript_id is not None

        passages = [
            (
                0,
                "What is the biggest secret behind the funding gap at this national park? "
                "It risks millions of dollars because visitors love the park deeply every year.",
            ),
            (
                70_000,
                "The park receives only a fraction of the budget it actually needs. "
                "Local families love the trails deeply and volunteers care for them.",
            ),
            (
                140_000,
                "Hurricane damage destroyed sixty percent of the forest canopy across the "
                "mountains. The team rebuilt trails and raised millions of dollars for the "
                "repairs.",
            ),
        ]
        position = 0
        segment_index = 0
        for base_start, passage in passages:
            sentences = passage.split(". ")
            sentences = [
                sentence if sentence.endswith((".", "?", "!")) else sentence + "."
                for sentence in sentences
            ]
            words, _ = _words_for_passage(
                sentences=sentences,
                start_ms=base_start,
                total_duration_ms=25_000,
                words_per_sentence=24,
            )
            segment_id = conn.execute(
                """
                INSERT INTO transcript_segments (
                    transcript_id, segment_index, start_ms, end_ms, text
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    transcript_id,
                    segment_index,
                    words[0].start_ms,
                    words[-1].end_ms,
                    " ".join(word.text for word in words),
                ),
            ).lastrowid
            assert segment_id is not None
            for word in words:
                conn.execute(
                    """
                    INSERT INTO transcript_words (
                        segment_id, word_index, start_ms, end_ms, word, probability
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        segment_id,
                        word.word_index,
                        word.start_ms,
                        word.end_ms,
                        word.text,
                        word.probability,
                    ),
                )
                position += 1
            segment_index += 1
        conn.execute(
            "UPDATE transcripts SET segment_count = ?, word_count = ? WHERE id = ?",
            (segment_index, position, transcript_id),
        )
    return int(podcast_id), int(transcript_id)


def test_rubric_is_deterministic_bounded_and_has_weighted_reasoning() -> None:
    strong = _make_window(
        "What is the biggest secret behind the funding gap?",
        [
            "What is the biggest secret behind the funding gap?",
            "It risks millions of dollars because visitors love the park.",
        ],
    )
    weak = _make_window(
        "Yeah, so and then like I mean you know the thing.",
        [
            "Yeah, so and then like I mean you know the thing.",
            "And it is sort of there and stuff.",
        ],
    )
    first = score_candidate(strong)
    second = score_candidate(strong)
    assert first == second
    assert RUBRIC_VERSION == "viral-rubric-v1"
    assert SCORING_MODEL == "deterministic-rubric-v1"
    for value in (
        first.hook,
        first.self_contained,
        first.emotional_payoff,
        first.quotable_density,
        first.length_fit,
        first.total,
    ):
        assert 0.0 <= value <= 100.0
    expected_total = round(
        0.25 * first.hook
        + 0.20 * first.self_contained
        + 0.20 * first.emotional_payoff
        + 0.20 * first.quotable_density
        + 0.15 * first.length_fit,
        2,
    )
    assert first.total == expected_total
    assert "viral-rubric-v1" in first.rationale
    assert "Total" in first.rationale
    assert first.features["weights"] == {
        "hook": 0.25,
        "self_contained": 0.20,
        "emotional_payoff": 0.20,
        "quotable_density": 0.20,
        "length_fit": 0.15,
    }
    assert first.features["reasoning"]["hook"]
    weak_score = score_candidate(weak)
    assert first.total > weak_score.total
    assert first.hook > weak_score.hook


def test_clip_dedupe_hash_normalizes_text_and_selection_rejects_overlaps() -> None:
    assert clip_dedupe_hash("The Park, it's AMAZING!") == clip_dedupe_hash(
        "the park it's amazing"
    )
    assert clip_dedupe_hash("one thing") != clip_dedupe_hash("another thing")

    window_a = _make_window("Hook A", ["Hook A."], start_ms=0)
    window_b = _make_window("Hook B", ["Hook B."], start_ms=10_000)
    window_c = _make_window("Hook C", ["Hook C."], start_ms=50_000)
    scored = [
        ScoredCandidate(window_a, score_candidate(window_a), clip_dedupe_hash("a")),
        ScoredCandidate(window_b, score_candidate(window_b), clip_dedupe_hash("b")),
        ScoredCandidate(window_c, score_candidate(window_c), clip_dedupe_hash("c")),
    ]
    selected, rejected, duplicates = select_non_overlapping(scored, max_clips=5)
    assert len(selected) == 2
    assert rejected == 1
    assert duplicates == []
    assert selected[0].window.start_ms != selected[1].window.start_ms
    assert (
        selected[0].window.end_ms <= selected[1].window.start_ms
        or selected[1].window.end_ms <= selected[0].window.start_ms
    )

    duplicate_window = _make_window("Hook A again", ["Hook A again."], start_ms=100_000)
    duplicate_scored = ScoredCandidate(
        duplicate_window,
        score_candidate(duplicate_window),
        selected[0].dedupe_hash,
    )
    selected_dup, _, duplicates = select_non_overlapping(
        [*selected, duplicate_scored], max_clips=5
    )
    assert duplicate_scored not in selected_dup
    assert duplicates and duplicates[0] is duplicate_scored


def test_clip_detector_persists_distinct_clips_and_is_idempotent(
    database: Database, settings: Settings
) -> None:
    podcast_id, transcript_id = _insert_transcript_fixture(database)
    service = ClipDetectionService(database, settings)

    first = service.detect_and_persist(podcast_id, max_clips=3, render_top_n=1)
    clips = first["clips"]
    assert len(clips) == 3
    assert first["qualitative_pass"] == "not_used_deterministic_only"
    assert first["rubric_version"] == "viral-rubric-v1"
    assert first["candidates_scored"] > 0
    assert first["candidates_rejected_overlap"] >= 0

    first_ids = [clip.clip_id for clip in clips]
    assert len(set(first_ids)) == 3
    for clip in clips:
        assert 20_000 <= clip.duration_ms <= 60_000
        assert clip.status == "selected"
        assert clip.reasoning.startswith("viral-rubric-v1")
        assert clip.dedupe_hash
    ordered = sorted(clips, key=lambda clip: clip.start_ms)
    for left, right in zip(ordered, ordered[1:], strict=False):
        assert left.end_ms <= right.start_ms

    with database.connection() as conn:
        rows = conn.execute("SELECT * FROM clips ORDER BY id").fetchall()
        score_rows = conn.execute(
            "SELECT * FROM clip_scores WHERE is_current = 1 ORDER BY clip_id"
        ).fetchall()
    assert [int(row["id"]) for row in rows] == sorted(first_ids)
    assert len(rows) == 3
    assert len(score_rows) == 3
    for row, score_row in zip(rows, score_rows, strict=False):
        assert row["podcast_id"] == podcast_id
        assert row["transcript_id"] == transcript_id
        assert row["duration_ms"] == row["end_ms"] - row["start_ms"]
        assert score_row["model"] == SCORING_MODEL
        assert score_row["prompt_version"] == RUBRIC_VERSION
        assert score_row["rationale"] == row["text"] or "viral-rubric-v1" in score_row["rationale"]
        features = json.loads(score_row["features_json"])
        assert features["scores"]["total"] == pytest.approx(float(score_row["total_score"]))
        assert features["weights"]["hook"] == 0.25
        assert score_row["hook_score"] == pytest.approx(features["scores"]["hook"])
        assert score_row["emotion_score"] == pytest.approx(
            features["scores"]["emotional_payoff"]
        )
        assert score_row["clarity_score"] == pytest.approx(
            features["scores"]["self_contained"]
        )
        assert score_row["novelty_score"] == pytest.approx(
            features["scores"]["quotable_density"]
        )
        assert score_row["retention_score"] == pytest.approx(features["scores"]["length_fit"])

    # Re-running the detector must not create duplicate clips or duplicate scores.
    second = service.detect_and_persist(podcast_id, max_clips=3, render_top_n=1)
    second_ids = [clip.clip_id for clip in second["clips"]]
    assert second_ids == first_ids
    assert all(clip.created is False for clip in second["clips"])
    assert all(clip.score_updated is False for clip in second["clips"])
    with database.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM clips").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM clip_scores").fetchone()[0] == 3
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM clip_scores WHERE is_current = 1"
            ).fetchone()[0]
            == 3
        )


def test_clip_detector_rejects_duplicate_existing_content_hash(
    database: Database, settings: Settings
) -> None:
    podcast_id, transcript_id = _insert_transcript_fixture(database)
    service = ClipDetectionService(database, settings)
    first = service.detect_and_persist(podcast_id, max_clips=1, render_top_n=1)
    clip = first["clips"][0]

    # Insert a second synthetic episode whose top sentence has identical text.
    with database.connection() as conn:
        source_id = conn.execute(
            "SELECT source_id FROM podcasts WHERE id = ?", (podcast_id,)
        ).fetchone()["source_id"]
        other_podcast_id = conn.execute(
            """
            INSERT INTO podcasts (
                source_id, external_id, title, webpage_url, media_url, language, status
            )
            VALUES (?, 'ep-2', 'Other Episode', 'https://example.com/ep2',
                    'https://example.com/audio2.mp3', 'en', 'transcribed')
            """,
            (source_id,),
        ).lastrowid
        other_transcript_id = conn.execute(
            """
            INSERT INTO transcripts (
                podcast_id, status, model, language, duration_ms, segment_count, word_count
            )
            VALUES (?, 'completed', 'test-model', 'en', 60000, 0, 0)
            """,
            (other_podcast_id,),
        ).lastrowid
        assert other_podcast_id is not None and other_transcript_id is not None
        words, _ = _words_for_passage(
            sentences=[clip.text],
            start_ms=0,
            total_duration_ms=25_000,
            words_per_sentence=40,
        )
        segment_id = conn.execute(
            """
            INSERT INTO transcript_segments (transcript_id, segment_index, start_ms, end_ms, text)
            VALUES (?, 0, ?, ?, ?)
            """,
            (other_transcript_id, words[0].start_ms, words[-1].end_ms, clip.text),
        ).lastrowid
        assert segment_id is not None
        for word in words:
            conn.execute(
                """
                INSERT INTO transcript_words (
                    segment_id, word_index, start_ms, end_ms, word, probability
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (segment_id, word.word_index, word.start_ms, word.end_ms, word.text, 0.9),
            )
        conn.execute(
            "UPDATE transcripts SET segment_count = 1, word_count = ? WHERE id = ?",
            (len(words), other_transcript_id),
        )

    duplicate = service.detect_and_persist(int(other_podcast_id), max_clips=1, render_top_n=1)
    assert duplicate["clips"] == []
    assert any(
        entry.get("existing_clip_id") == clip.clip_id
        for entry in duplicate["duplicate_content_skipped"]
    )
    with database.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM clips").fetchone()[0] == 1
    assert transcript_id != other_transcript_id


def test_word_synced_caption_plan_colors_important_words() -> None:
    words, end_ms = _words_for_passage(
        sentences=[
            "Do you rely on donations? The license plate program brings considerable "
            "funding for the Blue Ridge Parkway.",
        ],
        start_ms=0,
        total_duration_ms=30_000,
        words_per_sentence=40,
    )
    plan = build_caption_plan(words, clip_start_ms=0, clip_end_ms=end_ms)
    assert plan.events
    word_starts = [word.start_ms for word in words]
    for event in plan.events:
        assert min(abs(event.start_ms - start) for start in word_starts) == 0
        assert event.end_ms > event.start_ms
        assert event.start_ms < end_ms
    assert any(r"\c&H00D4FF&" in event.text for event in plan.events)
    assert plan.important_words
    assert "Style: Hormozi,Arial Black,88," in plan.ass_text
    assert "Dialogue:" in plan.ass_text


def test_quality_gate_rejects_missing_render_and_persists_reason(
    database: Database, settings: Settings
) -> None:
    podcast_id, _ = _insert_transcript_fixture(database)
    detection = ClipDetectionService(database, settings).detect_and_persist(
        podcast_id, max_clips=1, render_top_n=1
    )
    clip = detection["clips"][0]
    with database.connection() as conn:
        conn.execute(
            "UPDATE clips SET status = 'rendered' WHERE id = ?", (clip.clip_id,)
        )
        render_id = conn.execute(
            """
            INSERT INTO renders (
                clip_id, version, status, output_path, width, height, fps,
                duration_ms, subtitle_style, edit_plan_json, qc_status
            )
            VALUES (?, 1, 'completed', 'data/renders/missing-render.mp4',
                    1080, 1920, 30, ?, 'hormozi-word-sync-v1', '{}', 'pending')
            """,
            (clip.clip_id, clip.duration_ms),
        ).lastrowid
        assert render_id is not None

    report = QualityGateService(database, settings).evaluate_render(int(render_id))
    assert report.passed is False
    assert report.qc_status == "failed"
    assert report.render_status == "rejected"
    assert report.clip_status == "failed"
    for name in ("file_integrity", "ffprobe_parse", "audio_stream", "loudness", "subtitles"):
        assert report.checks[name]["passed"] is False
    failed_codes = {reason["code"] for reason in report.reasons}
    assert "file_integrity" in failed_codes

    with database.connection() as conn:
        render_row = conn.execute(
            "SELECT * FROM renders WHERE id = ?", (int(render_id),)
        ).fetchone()
        clip_row = conn.execute(
            "SELECT status FROM clips WHERE id = ?", (clip.clip_id,)
        ).fetchone()
    assert render_row["status"] == "rejected"
    assert render_row["qc_status"] == "failed"
    assert render_row["error"].startswith("Quality gate failed")
    assert json.loads(render_row["qc_report_json"])["passed"] is False
    assert clip_row["status"] == "failed"
