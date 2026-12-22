"""Deterministic clip detection and Viral Score rubric.

Rubric (``viral-rubric-v1``)
----------------------------
Every candidate is a contiguous run of complete sentences (and therefore whole
words) between 20 and 60 seconds. Each candidate receives five 0-100 subscores,
weighted into a 0-100 Viral Score:

* ``hook_score`` (25%) -- hook strength in the opening sentence / first 12 s:
  question opening, interrogative start, explicit hook phrases, early
  superlatives/numbers, with a penalty for filler openings.
* ``clarity_score`` (20%) -- self-containedness: whether the passage opens and
  closes cleanly, has a workable sentence count, does not begin on a dangling
  pronoun/conjunction and names at least one concrete entity.
* ``emotion_score`` (20%) -- emotional/payoff arc: emotion vocabulary, payoff
  and contrast markers, question-then-payoff structure and concrete amounts.
* ``novelty_score`` (20%) -- quotable density: content-word ratio, lexical
  diversity, numbers, ASR confidence and filler penalties.
* ``retention_score`` (15%) -- length fit: 100 inside 30-45 s, tapering to 70
  at the 20 s and 60 s schema bounds.

The engine is deterministic and local; there is no LLM call and no fabricated
qualitative pass. The numbers and human-readable reasoning are persisted in
``clip_scores`` (with ``features_json`` evidence and ``rationale``).
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from shorts_factory.clock import to_iso, utc_now
from shorts_factory.config import Settings
from shorts_factory.database import Database

RUBRIC_VERSION = "viral-rubric-v1"
SCORING_MODEL = "deterministic-rubric-v1"

RUBRIC_WEIGHTS: dict[str, float] = {
    "hook": 0.25,
    "self_contained": 0.20,
    "emotional_payoff": 0.20,
    "quotable_density": 0.20,
    "length_fit": 0.15,
}
WEIGHT_KEYS = tuple(RUBRIC_WEIGHTS)

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:'[a-z]+)?", re.IGNORECASE)
_NUMBER_RE = re.compile(
    r"\$?\d+(?:[.,]\d+)*(?:\s?(?:%|percent|million|billion|thousand|dollars))?",
    re.IGNORECASE,
)
_SUPERLATIVE_RE = re.compile(
    r"\b(?:most|best|worst|biggest|largest|smallest|highest|lowest|fastest|"
    r"only|first|single|never|always|every|more|less)\b",
    re.IGNORECASE,
)

_ABBREVIATIONS = frozenset(
    {
        "dr",
        "mr",
        "mrs",
        "ms",
        "prof",
        "sr",
        "jr",
        "st",
        "vs",
        "etc",
        "inc",
        "ltd",
        "co",
        "u.s",
        "a.m",
        "p.m",
        "no",
    }
)

_STOPWORDS = frozenset(
    """
    a about above after again against all am an and any are aren't as at be because been
    before being below between both but by can can't cannot could couldn't did didn't do
    does doesn't doing don't down during each few for from further had hadn't has hasn't
    have haven't having he he'd he'll he's her here here's hers herself him himself his how
    how's i i'd i'll i'm i've if in into is isn't it it's its itself let's me more most
    mustn't my myself no nor not of off on once only or other ought our ours ourselves out
    over own same shan't she she'd she'll she's should shouldn't so some such than that
    that's the their theirs them themselves then there there's these they they'd they'll
    they're they've this those through to too under until up very was wasn't we we'd we'll
    we're we've were weren't what what's when when's where where's which while who who's
    whom why why's with won't would wouldn't you you'd you'll you're you've your yours
    yourself yourselves yeah yes okay ok uh um well like just really actually basically
    literally
    """.split()
)

_FILLER_PHRASES = (
    "you know",
    "i mean",
    "kind of",
    "sort of",
    "like i said",
    "you see",
    "to be honest",
    "at the end of the day",
    "and stuff",
    "or whatever",
)

_HOOK_PHRASES = (
    "the secret",
    "here's why",
    "here is why",
    "what if",
    "the truth",
    "the biggest",
    "one of the",
    "most people",
    "nobody",
    "everybody",
    "imagine",
    "the reason",
    "turns out",
    "the problem",
    "the real",
    "what makes",
    "shocking",
    "surprising",
    "unbelievable",
    "fraction of",
    "combined",
    "you won't believe",
    "never",
    "actually",
    "mistake",
    "wrong",
)

_QUESTION_WORDS = frozenset(
    {
        "what",
        "why",
        "how",
        "when",
        "where",
        "who",
        "which",
        "did",
        "do",
        "does",
        "have",
        "has",
        "can",
        "could",
        "would",
        "should",
        "is",
        "are",
        "was",
        "were",
    }
)

_WEAK_OPENING_WORDS = frozenset(
    {
        "this",
        "that",
        "these",
        "those",
        "it",
        "its",
        "he",
        "him",
        "his",
        "she",
        "her",
        "hers",
        "they",
        "them",
        "their",
        "theirs",
        "we",
        "us",
        "our",
        "and",
        "but",
        "so",
        "because",
        "which",
        "who",
        "then",
        "also",
        "like",
        "yeah",
        "yes",
        "well",
        "um",
        "uh",
        "actually",
        "basically",
        "anyway",
        "or",
        "nor",
        "yet",
    }
)

_WEAK_ENDING_WORDS = frozenset(
    {
        "and",
        "but",
        "or",
        "nor",
        "so",
        "because",
        "to",
        "of",
        "in",
        "on",
        "with",
        "for",
        "that",
        "which",
        "who",
        "the",
        "a",
        "an",
        "as",
        "at",
        "by",
        "from",
        "into",
        "like",
    }
)

_EMOTION_WORDS = frozenset(
    """
    love loved loving amazing incredible beautiful great best favorite favourite joy proud
    thankful grateful excited exciting hope hopeful inspiring inspired special magical
    powerful success successful win winning happy happiness delight passion passionate care
    cares cared deeply heartwarming devastating devastated tragic tragedy terrible horrible
    worst hate hated afraid scared fear crisis disaster loss lost died death killed destroyed
    destroy damage damaged problem problems struggle struggled suffering pain painful angry
    anger sad heartbreaking catastrophic emergency threat danger dangerous failed failure
    broken broke shock shocked surprising stunned hard difficult challenge challenged
    resilient resilience overcome overcame fight fighting survive survived miracle
    """.split()
)

_PAYOFF_PHRASES = (
    "because",
    "so",
    "that's why",
    "that is why",
    "as a result",
    "results in",
    "turned out",
    "ended up",
    "the result",
    "the point",
    "what happened",
    "which means",
    "means that",
    "led to",
    "for example",
    "found that",
    "discovered",
    "realized",
    "learned",
    "built",
    "created",
    "started",
    "founded",
    "launched",
    "which is",
    "how we",
    "we've",
    "we have",
    "there are",
    "there's",
)

_CONTRAST_PHRASES = (
    "but",
    "yet",
    "however",
    "instead",
    "despite",
    "although",
    "even though",
    "without",
    "on the other hand",
    "in contrast",
    "the difference",
    "more than",
    "less than",
)

_EMPHASIS_WORDS = frozenset(
    """
    secret truth biggest massive huge shocking surprising unbelievable incredible devastating
    catastrophic million billion percent dollars money budget funding gap impact difference
    problem solution mistake wrong right never always every only first best worst
    """.split()
)

_SENTENCE_END_RE = re.compile(r"[.!?]+[\"'”’)\]]*$")
_TERMINAL_PUNCT_RE = re.compile(r"[.!?][\"'”’)\]]*$")
_NON_SPACE_START_RE = re.compile(r"^[,.;:!?%\)\]]")


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _normalized_tokens(text: str) -> list[str]:
    return [match.group(0).lower() for match in _TOKEN_RE.finditer(text)]


def _phrase_hits(text_lower: str, phrases: tuple[str, ...]) -> list[str]:
    padded = f" {' '.join(text_lower.split())} "
    hits = [phrase for phrase in phrases if f" {phrase} " in padded]
    return sorted(set(hits))


def _score_word_importance(text: str) -> float:
    """Deterministic importance weight used to colour caption keywords."""
    token = "".join(ch for ch in text.lower() if ch.isalnum() or ch in "'-")
    if not token or token in _STOPWORDS:
        return 0.0
    score = 0.0
    if any(ch.isdigit() for ch in token):
        score += 3.0
    if token in _EMPHASIS_WORDS or token in _EMOTION_WORDS:
        score += 3.0
    if token in _PAYOFF_PHRASES:
        score += 2.0
    length = len(token)
    if length >= 8:
        score += 1.75
    elif length >= 6:
        score += 1.25
    elif length >= 4:
        score += 0.5
    if text.strip()[:1].isupper():
        score += 0.25
    return round(score, 3)


def word_importance(text: str) -> float:
    """Public deterministic keyword-importance weight used by captions."""
    return _score_word_importance(text)


def is_important_word(text: str) -> bool:
    return _score_word_importance(text) >= 2.0


@dataclass(frozen=True, slots=True)
class TranscriptWord:
    position: int
    segment_index: int
    word_index: int
    start_ms: int
    end_ms: int
    text: str
    probability: float | None = None


@dataclass(frozen=True, slots=True)
class Sentence:
    word_start: int
    word_end: int
    start_ms: int
    end_ms: int
    text: str


@dataclass(frozen=True, slots=True)
class CandidateWindow:
    start_word_position: int
    end_word_position: int
    start_ms: int
    end_ms: int
    duration_ms: int
    text: str
    sentence_texts: tuple[str, ...]
    words: tuple[TranscriptWord, ...]
    sentence_starts: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class RubricScore:
    hook: float
    self_contained: float
    emotional_payoff: float
    quotable_density: float
    length_fit: float
    total: float
    rationale: str
    features: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ScoredCandidate:
    window: CandidateWindow
    score: RubricScore
    dedupe_hash: str


@dataclass(frozen=True, slots=True)
class StoredClip:
    clip_id: int
    start_ms: int
    end_ms: int
    duration_ms: int
    text: str
    hook: str | None
    title: str | None
    status: str
    total_score: float
    dedupe_hash: str
    created: bool
    score_updated: bool
    reasoning: str


@dataclass(slots=True)
class ClipSelection:
    podcast_id: int
    transcript_id: int
    candidates_scored: int
    candidates_rejected_overlap: int
    clips: list[StoredClip] = field(default_factory=list)
    duplicate_content_skipped: list[dict[str, Any]] = field(default_factory=list)
    rubric_version: str = RUBRIC_VERSION
    scoring_model: str = SCORING_MODEL


def load_transcript_words(database: Database, transcript_id: int) -> list[TranscriptWord]:
    with database.connection() as conn:
        rows = conn.execute(
            """
            SELECT ts.segment_index, tw.word_index, tw.start_ms, tw.end_ms,
                   tw.word, tw.probability
            FROM transcript_words tw
            JOIN transcript_segments ts ON ts.id = tw.segment_id
            WHERE ts.transcript_id = ?
            ORDER BY ts.segment_index ASC, tw.word_index ASC
            """,
            (transcript_id,),
        ).fetchall()
    return [
        TranscriptWord(
            position=position,
            segment_index=int(row["segment_index"]),
            word_index=int(row["word_index"]),
            start_ms=int(row["start_ms"]),
            end_ms=int(row["end_ms"]),
            text=str(row["word"]),
            probability=(float(row["probability"]) if row["probability"] is not None else None),
        )
        for position, row in enumerate(rows)
    ]


def _join_words(words: tuple[TranscriptWord, ...] | list[TranscriptWord]) -> str:
    parts: list[str] = []
    for word in words:
        text = word.text.strip()
        if not text:
            continue
        if not parts:
            parts.append(text)
        elif _NON_SPACE_START_RE.match(text):
            parts[-1] += text
        else:
            parts.append(" " + text)
    return "".join(parts).strip()


def _ends_sentence(raw_text: str) -> bool:
    stripped = raw_text.strip()
    if not stripped or not _SENTENCE_END_RE.search(stripped):
        return False
    if stripped.endswith(("!", "?")):
        return True
    if not stripped.endswith("."):
        return False
    core = stripped.rstrip(".").strip().lower()
    if core in _ABBREVIATIONS:
        return False
    if len(core) == 1 and core.isalpha():
        return False
    return True


def _make_sentence(words: list[TranscriptWord], start: int, end: int) -> Sentence:
    selected = words[start : end + 1]
    return Sentence(
        word_start=start,
        word_end=end,
        start_ms=selected[0].start_ms,
        end_ms=max(selected[-1].end_ms, selected[0].start_ms),
        text=_join_words(selected),
    )


def build_sentences(words: list[TranscriptWord]) -> list[Sentence]:
    """Split word tokens into sentence-boundary ranges snapped to word times."""
    sentences: list[Sentence] = []
    current: list[TranscriptWord] = []
    current_start = 0
    for word in words:
        if (
            current
            and word.start_ms - current[-1].end_ms > 2000
            and len(current) >= 4
        ):
            sentences.append(_make_sentence(words, current_start, word.position - 1))
            current = []
            current_start = word.position
        if not current:
            current_start = word.position
        current.append(word)
        if _ends_sentence(word.text) and len(current) >= 2:
            sentences.append(_make_sentence(words, current_start, word.position))
            current = []
    if current:
        sentences.append(_make_sentence(words, current_start, current[-1].position))
    return sentences


def generate_candidate_windows(
    words: list[TranscriptWord],
    *,
    min_duration_ms: int,
    max_duration_ms: int,
    min_words: int = 20,
) -> tuple[list[CandidateWindow], list[Sentence]]:
    """Generate all sentence-aligned candidate windows inside the duration bounds."""
    sentences = build_sentences(words)
    windows: list[CandidateWindow] = []
    seen_ranges: set[tuple[int, int]] = set()
    for start_index, start_sentence in enumerate(sentences):
        for end_index in range(start_index, len(sentences)):
            end_sentence = sentences[end_index]
            duration_ms = end_sentence.end_ms - start_sentence.start_ms
            if duration_ms > max_duration_ms:
                break
            if duration_ms < min_duration_ms:
                continue
            span = (start_sentence.word_start, end_sentence.word_end)
            if span in seen_ranges:
                continue
            selected_words = words[span[0] : span[1] + 1]
            if len(selected_words) < min_words:
                continue
            seen_ranges.add(span)
            sentence_slice = sentences[start_index : end_index + 1]
            windows.append(
                CandidateWindow(
                    start_word_position=span[0],
                    end_word_position=span[1],
                    start_ms=start_sentence.start_ms,
                    end_ms=end_sentence.end_ms,
                    duration_ms=duration_ms,
                    text=_join_words(selected_words),
                    sentence_texts=tuple(sentence.text for sentence in sentence_slice),
                    words=tuple(selected_words),
                    sentence_starts=tuple(sentence.word_start for sentence in sentence_slice),
                )
            )
    return windows, sentences


def clip_dedupe_hash(text: str) -> str:
    """Content identity for a clip: normalized alphanumeric token stream."""
    tokens = _normalized_tokens(text)
    canonical = " ".join(tokens)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _unique_ordered(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _validated_weights(weights: dict[str, float] | None) -> dict[str, float]:
    raw = weights if weights is not None else RUBRIC_WEIGHTS
    values: dict[str, float] = {}
    for key in WEIGHT_KEYS:
        value = raw.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"Rubric weight {key!r} is missing or not numeric.")
        numeric = float(value)
        if numeric <= 0 or numeric != numeric:
            raise ValueError(f"Rubric weight {key!r} must be positive.")
        values[key] = numeric
    total = sum(values.values())
    if total <= 0:
        raise ValueError("Rubric weights must have a positive sum.")
    return {key: values[key] / total for key in WEIGHT_KEYS}


def _percent_label(weight: float) -> str:
    value = weight * 100
    return f"{value:.0f}%" if abs(value - round(value)) < 0.05 else f"{value:.1f}%"


def load_active_rubric_weights(
    database: Database,
) -> tuple[dict[str, float], int | None, str]:
    """Load the active analytics-calibrated weights, if any."""
    with database.connection() as conn:
        row = conn.execute(
            "SELECT id, adjusted_weights_json FROM scoring_weight_adjustments "
            "WHERE is_active = 1 ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if row is None:
        return dict(RUBRIC_WEIGHTS), None, "base_rubric"
    parsed = _load_json_object(row["adjusted_weights_json"])
    try:
        weights = _validated_weights(parsed)
    except ValueError:
        return dict(RUBRIC_WEIGHTS), None, "base_rubric_invalid_adjustment"
    return weights, int(row["id"]), "analytics_calibration"


def score_candidate(
    window: CandidateWindow,
    *,
    weights: dict[str, float] | None = None,
    weight_adjustment_id: int | None = None,
) -> RubricScore:
    """Score one candidate with the explicit five-dimension rubric."""
    effective_weights = _validated_weights(weights)
    weights_source = (
        "analytics_calibration" if weight_adjustment_id is not None else "base_rubric"
    )
    text = window.text
    lower = " ".join(text.lower().split())
    tokens = _normalized_tokens(text)
    content_tokens = [token for token in tokens if token not in _STOPWORDS]
    word_count = len(window.words)
    sentence_count = len(window.sentence_texts)
    duration_seconds = window.duration_ms / 1000.0

    first_sentence_lower = " ".join(window.sentence_texts[0].lower().split())
    first_tokens = _normalized_tokens(window.sentence_texts[0])
    first_word = first_tokens[0] if first_tokens else ""
    opening_trimmed = window.text.strip()
    question_open = first_sentence_lower.rstrip().endswith("?") or first_word in _QUESTION_WORDS
    starts_interrogative = first_word in _QUESTION_WORDS
    filler_opening = _phrase_hits(first_sentence_lower, _FILLER_PHRASES)
    if first_word in {"yeah", "yes", "well", "um", "uh", "okay", "ok"}:
        filler_opening = _unique_ordered([first_word, *filler_opening])

    early_text = _join_words(
        [
            word
            for word in window.words
            if word.start_ms - window.start_ms <= 12000
        ]
    )
    early_lower = " ".join(early_text.lower().split())
    early_hook_phrases = _phrase_hits(
        " ".join([first_sentence_lower, early_lower]), _HOOK_PHRASES
    )
    early_numbers = _NUMBER_RE.findall(early_text)
    early_superlatives = [match.group(0).lower() for match in _SUPERLATIVE_RE.finditer(early_text)]

    weak_opening_word = first_word if first_word in _WEAK_OPENING_WORDS else None
    terminal_punctuation = bool(_TERMINAL_PUNCT_RE.search(opening_trimmed))
    last_tokens = _normalized_tokens(window.sentence_texts[-1])
    last_word = last_tokens[-1] if last_tokens else ""
    weak_ending_word = last_word if last_word in _WEAK_ENDING_WORDS else None

    emotion_words = sorted({token for token in tokens if token in _EMOTION_WORDS})
    payoff_hits = _phrase_hits(lower, _PAYOFF_PHRASES)
    contrast_hits = _phrase_hits(lower, _CONTRAST_PHRASES)
    number_matches = _NUMBER_RE.findall(text)
    filler_hits = _phrase_hits(lower, _FILLER_PHRASES)
    question_then_payoff = question_open and bool(payoff_hits)

    sentence_start_set = set(window.sentence_starts)
    named_entity = any(
        word.text.strip()[:1].isupper()
        and word.position not in sentence_start_set
        and word.text.strip()[1:2].islower()
        for word in window.words
    )
    first_content = [
        token for token in first_tokens[:8] if token not in _STOPWORDS
    ]
    pronoun_open = bool(
        first_content
        and first_content[0]
        in {"it", "its", "he", "him", "his", "she", "her", "they", "them", "their", "this", "that"}
        and not named_entity
    )

    content_ratio = len(content_tokens) / max(1, len(tokens))
    unique_content_ratio = len(set(content_tokens)) / max(1, len(content_tokens))
    probabilities = [word.probability for word in window.words if word.probability is not None]
    avg_word_probability = (
        round(sum(probabilities) / len(probabilities), 4) if probabilities else None
    )

    # 1. Hook strength (25 points of the total)
    hook = 35.0
    hook_reasons: list[str] = []
    if question_open:
        hook += 20.0
        hook_reasons.append("question opening")
    if starts_interrogative:
        hook += 8.0
        hook_reasons.append(f"interrogative opening '{first_word}'")
    if early_hook_phrases:
        hook += min(24.0, 8.0 * len(early_hook_phrases))
        hook_reasons.append("hook phrases: " + ", ".join(early_hook_phrases[:4]))
    if early_superlatives:
        hook += min(12.0, 4.0 * len(early_superlatives))
        hook_reasons.append("early superlatives: " + ", ".join(sorted(set(early_superlatives))[:4]))
    if early_numbers:
        hook += min(12.0, 4.0 * len(early_numbers))
        hook_reasons.append("early numbers: " + ", ".join(early_numbers[:3]))
    if filler_opening:
        hook -= 12.0
        hook_reasons.append("filler opening penalty: " + ", ".join(filler_opening[:3]))
    if not hook_reasons:
        hook_reasons.append("no strong hook cue detected")
    hook = _clamp(hook)

    # 2. Self-containedness (20 points of the total)
    self_contained = 60.0
    clarity_reasons: list[str] = []
    if weak_opening_word:
        self_contained -= 15.0
        clarity_reasons.append(f"dangling opening '{weak_opening_word}'")
    else:
        self_contained += 12.0
        clarity_reasons.append("clean sentence opening")
    if terminal_punctuation:
        self_contained += 10.0
    else:
        self_contained -= 8.0
        clarity_reasons.append("missing terminal punctuation")
    if weak_ending_word:
        self_contained -= 10.0
        clarity_reasons.append(f"dangling ending '{weak_ending_word}'")
    else:
        self_contained += 5.0
    if 2 <= sentence_count <= 8:
        self_contained += 8.0
    elif sentence_count == 1:
        self_contained -= 6.0
        clarity_reasons.append("single-sentence fragment")
    else:
        self_contained -= 4.0
        clarity_reasons.append("many sentences dilute the passage")
    if pronoun_open:
        self_contained -= 6.0
        clarity_reasons.append("pronoun with no established antecedent")
    if named_entity:
        self_contained += 5.0
    clarity_reasons.append(f"{sentence_count} sentence(s)")
    self_contained = _clamp(self_contained)

    # 3. Emotional/payoff arc (20 points of the total)
    emotional = 35.0
    emotion_reasons: list[str] = []
    if emotion_words:
        emotional += min(30.0, 7.0 * len(emotion_words))
        emotion_reasons.append("emotion words: " + ", ".join(emotion_words[:4]))
    if payoff_hits:
        emotional += min(24.0, 6.0 * len(payoff_hits))
        emotion_reasons.append("payoff markers: " + ", ".join(payoff_hits[:4]))
    if contrast_hits:
        emotional += min(12.0, 4.0 * len(contrast_hits))
        emotion_reasons.append("contrast markers: " + ", ".join(contrast_hits[:3]))
    if question_then_payoff:
        emotional += 10.0
        emotion_reasons.append("question then payoff arc")
    if number_matches:
        emotional += min(10.0, 4.0 * len(number_matches))
        emotion_reasons.append(f"{len(number_matches)} concrete number(s)")
    if "!" in text:
        emotional += 3.0
    if not emotion_reasons:
        emotion_reasons.append("low explicit emotional/payoff signal")
    emotional = _clamp(emotional)

    # 4. Quotable density (20 points of the total)
    quotable = 30.0
    quotable_reasons: list[str] = [
        f"content ratio {content_ratio:.2f}",
        f"lexical diversity {unique_content_ratio:.2f}",
    ]
    quotable += min(25.0, (content_ratio / 0.55) * 25.0)
    quotable += min(15.0, (unique_content_ratio / 0.85) * 15.0)
    if number_matches:
        quotable += min(12.0, 3.0 * len(number_matches))
        quotable_reasons.append(f"{len(number_matches)} numeric token(s)")
    if avg_word_probability is not None:
        probabilities_component = _clamp((avg_word_probability - 0.55) / 0.40, 0.0, 1.0) * 8.0
        quotable += probabilities_component
        quotable_reasons.append(f"ASR confidence {avg_word_probability:.2f}")
    if filler_hits:
        quotable -= min(24.0, 6.0 * len(filler_hits))
        quotable_reasons.append("filler penalty: " + ", ".join(filler_hits[:3]))
    quotable = _clamp(quotable)

    # 5. Length fit (15 points of the total)
    if 30.0 <= duration_seconds <= 45.0:
        length_fit = 100.0
    elif duration_seconds < 30.0:
        length_fit = 100.0 - (30.0 - duration_seconds) * 3.0
    else:
        length_fit = 100.0 - (duration_seconds - 45.0) * 2.0
    length_fit = _clamp(length_fit)

    total = (
        hook * effective_weights["hook"]
        + self_contained * effective_weights["self_contained"]
        + emotional * effective_weights["emotional_payoff"]
        + quotable * effective_weights["quotable_density"]
        + length_fit * effective_weights["length_fit"]
    )
    total = round(_clamp(total), 2)

    rationale = (
        f"{RUBRIC_VERSION} ({SCORING_MODEL}; weights={weights_source}). "
        f"Hook {hook:.1f}/100 [{_percent_label(effective_weights['hook'])}]: "
        f"{'; '.join(hook_reasons)}. "
        f"Self-contained {self_contained:.1f}/100 "
        f"[{_percent_label(effective_weights['self_contained'])}]: "
        f"{'; '.join(clarity_reasons)}. "
        f"Emotional/payoff {emotional:.1f}/100 "
        f"[{_percent_label(effective_weights['emotional_payoff'])}]: "
        f"{'; '.join(emotion_reasons)}. "
        f"Quotable density {quotable:.1f}/100 "
        f"[{_percent_label(effective_weights['quotable_density'])}]: "
        f"{'; '.join(quotable_reasons)}. "
        f"Length fit {length_fit:.1f}/100 "
        f"[{_percent_label(effective_weights['length_fit'])}]: {duration_seconds:.1f}s "
        f"(ideal 30-45s, allowed 20-60s). "
        f"Total {total:.2f}/100 = {effective_weights['hook']:.4f}*hook + "
        f"{effective_weights['self_contained']:.4f}*self_contained + "
        f"{effective_weights['emotional_payoff']:.4f}*emotional_payoff + "
        f"{effective_weights['quotable_density']:.4f}*quotable_density + "
        f"{effective_weights['length_fit']:.4f}*length_fit."
    )

    features: dict[str, Any] = {
        "rubric_version": RUBRIC_VERSION,
        "scoring_model": SCORING_MODEL,
        "weights": effective_weights,
        "weights_source": weights_source,
        "weight_adjustment_id": weight_adjustment_id,
        "scores": {
            "hook": round(hook, 2),
            "self_contained": round(self_contained, 2),
            "emotional_payoff": round(emotional, 2),
            "quotable_density": round(quotable, 2),
            "length_fit": round(length_fit, 2),
            "total": total,
        },
        "duration_seconds": round(duration_seconds, 3),
        "word_count": word_count,
        "sentence_count": sentence_count,
        "question_open": question_open,
        "filler_opening": filler_opening,
        "early_hook_phrases": early_hook_phrases,
        "early_superlatives": sorted(set(early_superlatives)),
        "early_numbers": early_numbers,
        "weak_opening_word": weak_opening_word,
        "terminal_punctuation": terminal_punctuation,
        "weak_ending_word": weak_ending_word,
        "named_entity": named_entity,
        "pronoun_open": pronoun_open,
        "emotion_words": emotion_words,
        "payoff_markers": payoff_hits,
        "contrast_markers": contrast_hits,
        "question_then_payoff": question_then_payoff,
        "number_count": len(number_matches),
        "content_ratio": round(content_ratio, 4),
        "unique_content_ratio": round(unique_content_ratio, 4),
        "avg_word_probability": avg_word_probability,
        "filler_hits": filler_hits,
        "reasoning": {
            "hook": hook_reasons,
            "self_contained": clarity_reasons,
            "emotional_payoff": emotion_reasons,
            "quotable_density": quotable_reasons,
        },
    }
    return RubricScore(
        hook=round(hook, 2),
        self_contained=round(self_contained, 2),
        emotional_payoff=round(emotional, 2),
        quotable_density=round(quotable, 2),
        length_fit=round(length_fit, 2),
        total=total,
        rationale=rationale,
        features=features,
    )


def select_non_overlapping(
    scored: list[ScoredCandidate],
    *,
    max_clips: int,
) -> tuple[list[ScoredCandidate], int, list[ScoredCandidate]]:
    """Rank candidates and greedily pick distinct non-overlapping clips."""
    ordered = sorted(
        scored,
        key=lambda item: (
            -item.score.total,
            -item.score.hook,
            item.window.start_ms,
            item.window.end_ms,
            item.window.text,
        ),
    )
    selected: list[ScoredCandidate] = []
    seen_hashes: set[str] = set()
    rejected_overlap = 0
    duplicates: list[ScoredCandidate] = []
    for candidate in ordered:
        if candidate.dedupe_hash in seen_hashes:
            duplicates.append(candidate)
            continue
        overlaps = any(
            candidate.window.start_ms < existing.window.end_ms
            and existing.window.start_ms < candidate.window.end_ms
            for existing in selected
        )
        if overlaps:
            rejected_overlap += 1
            continue
        selected.append(candidate)
        seen_hashes.add(candidate.dedupe_hash)
        if len(selected) >= max_clips:
            break
    return selected, rejected_overlap, duplicates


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


def _clip_title(text: str, max_length: int = 96) -> str:
    first_sentence = text.strip().split(". ")[0].strip()
    if len(first_sentence) <= max_length:
        return first_sentence
    return first_sentence[: max_length - 1].rstrip() + "…"


def _persist_score(
    conn: sqlite3.Connection,
    clip_id: int,
    score: RubricScore,
    *,
    now_iso: str,
) -> bool:
    existing = conn.execute(
        "SELECT * FROM clip_scores WHERE clip_id = ? AND is_current = 1",
        (clip_id,),
    ).fetchone()
    if existing is not None:
        same = (
            abs(float(existing["total_score"]) - score.total) < 1e-9
            and abs(float(existing["hook_score"]) - score.hook) < 1e-9
            and abs(float(existing["emotion_score"]) - score.emotional_payoff) < 1e-9
            and abs(float(existing["clarity_score"]) - score.self_contained) < 1e-9
            and abs(float(existing["novelty_score"]) - score.quotable_density) < 1e-9
            and abs(float(existing["retention_score"]) - score.length_fit) < 1e-9
            and existing["rationale"] == score.rationale
            and existing["model"] == SCORING_MODEL
            and existing["prompt_version"] == RUBRIC_VERSION
            and _load_json_object(existing["features_json"]) == score.features
        )
        if same:
            return False
        conn.execute(
            "UPDATE clip_scores SET is_current = 0 WHERE id = ?",
            (int(existing["id"]),),
        )
    conn.execute(
        """
        INSERT INTO clip_scores (
            clip_id, total_score, hook_score, emotion_score, clarity_score,
            novelty_score, retention_score, rationale, model, prompt_version,
            features_json, is_current, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
        """,
        (
            clip_id,
            score.total,
            score.hook,
            score.emotional_payoff,
            score.self_contained,
            score.quotable_density,
            score.length_fit,
            score.rationale,
            SCORING_MODEL,
            RUBRIC_VERSION,
            _json_dumps(score.features),
            now_iso,
        ),
    )
    return True


class ClipDetectionService:
    """Score stored word-level transcripts and persist idempotent clips."""

    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings

    def _load_podcast_transcript(self, podcast_id: int) -> dict[str, Any]:
        with self.database.connection() as conn:
            row = conn.execute(
                """
                SELECT p.id AS podcast_id, p.title AS podcast_title,
                       p.status AS podcast_status, p.duration_ms AS podcast_duration_ms,
                       t.id AS transcript_id, t.status AS transcript_status
                FROM podcasts p
                LEFT JOIN transcripts t ON t.podcast_id = p.id
                WHERE p.id = ?
                """,
                (podcast_id,),
            ).fetchone()
        if row is None:
            raise LookupError(f"Podcast {podcast_id} was not found.")
        return dict(row)

    def _candidates_for_transcript(self, transcript_id: int) -> tuple[list[CandidateWindow], int]:
        words = load_transcript_words(self.database, transcript_id)
        if not words:
            raise ValueError(f"Transcript {transcript_id} has no word-level timestamps.")
        windows, _ = generate_candidate_windows(
            words,
            min_duration_ms=self.settings.min_clip_seconds * 1000,
            max_duration_ms=self.settings.max_clip_seconds * 1000,
        )
        return windows, len(words)

    def score_transcript(self, transcript_id: int) -> list[ScoredCandidate]:
        windows, _ = self._candidates_for_transcript(transcript_id)
        weights, adjustment_id, _ = load_active_rubric_weights(self.database)
        return [
            ScoredCandidate(
                window=window,
                score=score_candidate(
                    window, weights=weights, weight_adjustment_id=adjustment_id
                ),
                dedupe_hash=clip_dedupe_hash(window.text),
            )
            for window in windows
        ]

    def detect_and_persist(
        self,
        podcast_id: int,
        *,
        max_clips: int | None = None,
        render_top_n: int | None = None,
    ) -> dict[str, Any]:
        info = self._load_podcast_transcript(podcast_id)
        transcript_id = info.get("transcript_id")
        if transcript_id is None:
            raise ValueError(f"Podcast {podcast_id} has no stored transcript.")
        if info.get("transcript_status") != "completed":
            raise ValueError(
                f"Transcript for podcast {podcast_id} is not completed "
                f"(status={info.get('transcript_status')})."
            )

        windows, word_count = self._candidates_for_transcript(int(transcript_id))
        if not windows:
            raise ValueError(
                f"No 20-60 s sentence-aligned candidate passages were found for "
                f"transcript {transcript_id}."
            )
        max_clips = max(1, min(10, max_clips or self.settings.clip_max_candidates))
        render_top_n = max(1, min(10, render_top_n or self.settings.clip_render_top_n))
        weights, adjustment_id, weights_source = load_active_rubric_weights(self.database)
        scored = [
            ScoredCandidate(
                window=window,
                score=score_candidate(
                    window, weights=weights, weight_adjustment_id=adjustment_id
                ),
                dedupe_hash=clip_dedupe_hash(window.text),
            )
            for window in windows
        ]
        selected, rejected_overlap, duplicates_in_run = select_non_overlapping(
            scored, max_clips=max_clips
        )

        now_iso = to_iso(utc_now())
        stored_clips: list[StoredClip] = []
        duplicate_content_skipped: list[dict[str, Any]] = [
            {
                "start_ms": item.window.start_ms,
                "end_ms": item.window.end_ms,
                "dedupe_hash": item.dedupe_hash,
                "reason": "duplicate_content_in_selection",
            }
            for item in duplicates_in_run[:20]
        ]
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for item in selected:
                    window = item.window
                    existing_by_hash = conn.execute(
                        "SELECT * FROM clips WHERE dedupe_hash = ?",
                        (item.dedupe_hash,),
                    ).fetchone()
                    existing_by_range = conn.execute(
                        "SELECT * FROM clips WHERE podcast_id = ? AND start_ms = ? AND end_ms = ?",
                        (podcast_id, window.start_ms, window.end_ms),
                    ).fetchone()
                    existing = existing_by_hash
                    if existing is not None and (
                        int(existing["podcast_id"]) != podcast_id
                        or int(existing["start_ms"]) != window.start_ms
                        or int(existing["end_ms"]) != window.end_ms
                    ):
                        # Same normalized content already exists as another clip:
                        # never create a duplicate clip row.
                        duplicate_content_skipped.append(
                            {
                                "start_ms": window.start_ms,
                                "end_ms": window.end_ms,
                                "dedupe_hash": item.dedupe_hash,
                                "reason": "duplicate_content_existing_clip",
                                "existing_clip_id": int(existing["id"]),
                            }
                        )
                        continue
                    if existing is None:
                        existing = existing_by_range
                    hook = window.sentence_texts[0] if window.sentence_texts else None
                    title = _clip_title(window.text)
                    created = False
                    if existing is None:
                        cursor = conn.execute(
                            """
                            INSERT INTO clips (
                                podcast_id, transcript_id, start_ms, end_ms, duration_ms,
                                text, hook, title, status, dedupe_hash, created_at, updated_at
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'selected', ?, ?, ?)
                            """,
                            (
                                podcast_id,
                                int(transcript_id),
                                window.start_ms,
                                window.end_ms,
                                window.duration_ms,
                                window.text,
                                hook,
                                title,
                                item.dedupe_hash,
                                now_iso,
                                now_iso,
                            ),
                        )
                        assert cursor.lastrowid is not None
                        clip_id = int(cursor.lastrowid)
                        created = True
                        status = "selected"
                    else:
                        clip_id = int(existing["id"])
                        status = str(existing["status"])
                        preserved_status = (
                            status
                            if status
                            in {"editing", "rendered", "qc_passed", "ready", "published"}
                            else "selected"
                        )
                        conn.execute(
                            """
                            UPDATE clips
                            SET transcript_id = ?, start_ms = ?, end_ms = ?, duration_ms = ?,
                                text = ?, hook = ?, title = ?, status = ?, dedupe_hash = ?,
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (
                                int(transcript_id),
                                window.start_ms,
                                window.end_ms,
                                window.duration_ms,
                                window.text,
                                hook,
                                title,
                                preserved_status,
                                item.dedupe_hash,
                                now_iso,
                                clip_id,
                            ),
                        )
                        status = preserved_status
                    score_updated = _persist_score(
                        conn, clip_id, item.score, now_iso=now_iso
                    )
                    stored_clips.append(
                        StoredClip(
                            clip_id=clip_id,
                            start_ms=window.start_ms,
                            end_ms=window.end_ms,
                            duration_ms=window.duration_ms,
                            text=window.text,
                            hook=hook,
                            title=title,
                            status=status,
                            total_score=item.score.total,
                            dedupe_hash=item.dedupe_hash,
                            created=created,
                            score_updated=score_updated,
                            reasoning=item.score.rationale,
                        )
                    )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        return {
            "podcast_id": podcast_id,
            "transcript_id": int(transcript_id),
            "transcript_word_count": word_count,
            "candidates_scored": len(windows),
            "candidates_rejected_overlap": rejected_overlap,
            "selected_count": len(stored_clips),
            "render_top_n": min(render_top_n, len(stored_clips)),
            "clips": stored_clips,
            "duplicate_content_skipped": duplicate_content_skipped,
            "rubric_version": RUBRIC_VERSION,
            "scoring_model": SCORING_MODEL,
            "rubric_weights": weights,
            "weights_source": weights_source,
            "weight_adjustment_id": adjustment_id,
            "qualitative_pass": "not_used_deterministic_only",
        }
