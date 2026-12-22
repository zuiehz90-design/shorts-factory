"""Deterministic SEO metadata derived from the actual clip transcript.

Generation is local and reproducible (``deterministic-seo-v1``):

* title comes from the clip's opening hook sentence, cleaned and bounded to
  YouTube's 100-character limit;
* description quotes the clip, credits the source podcast and its recorded
  licence/evidence URL, and appends hashtags;
* tags and hashtags are extracted from content words actually spoken in the
  clip and bounded to YouTube's limits (tags <= 500 chars total).

No LLM call is made and no metadata is fabricated. Rows are stored once per
clip in ``seo_metadata``; re-running with unchanged inputs updates nothing.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from shorts_factory.agents.base import PermanentAgentError
from shorts_factory.clipping import TranscriptWord, load_transcript_words, word_importance
from shorts_factory.clock import to_iso, utc_now
from shorts_factory.config import Settings
from shorts_factory.database import Database

SEO_MODEL = "deterministic-seo-v1"
SEO_PROMPT_VERSION = "seo-deterministic-v1"
SEO_QUALITATIVE_PASS = "not_used_deterministic_only"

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
    literally kind sort lot really
    """.split()
)

_TOKEN_RE = re.compile(r"[a-z][a-z0-9'-]*", re.IGNORECASE)
_FILLER_OPENING_RE = re.compile(
    r"^(?:(?:so|and|but|well|yeah|yes|okay|ok|um|uh|you know|i mean)\b[\s,;:.-]*)+",
    re.IGNORECASE,
)
_NON_SPACE_START_RE = re.compile(r"^[,.;:!?%\)\]]")


@dataclass(frozen=True, slots=True)
class SeoOutcome:
    clip_id: int
    render_id: int
    title: str
    description: str
    tags: tuple[str, ...]
    hashtags: tuple[str, ...]
    category_id: str
    privacy_status: str
    seo_model: str
    prompt_version: str
    rationale: str
    created: bool
    updated: bool
    title_length: int
    description_length: int
    tags_total_chars: int
    keyword_count: int
    keywords: tuple[dict[str, Any], ...]


def _json_dumps(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _load_json_array(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed if isinstance(item, str)]


def _clean_text(text: str) -> str:
    cleaned = text.replace("<", " ").replace(">", " ")
    return " ".join(cleaned.split())


def _join_words(words: list[TranscriptWord]) -> str:
    parts: list[str] = []
    for word in words:
        text = _clean_text(word.text)
        if not text:
            continue
        if not parts:
            parts.append(text)
        elif _NON_SPACE_START_RE.match(text):
            parts[-1] += text
        else:
            parts.append(" " + text)
    return "".join(parts).strip()


def _clip_words(words: list[TranscriptWord], start_ms: int, end_ms: int) -> list[TranscriptWord]:
    return [
        word
        for word in words
        if word.end_ms > start_ms and word.start_ms < end_ms and word.text.strip()
    ]


def _truncate_words(text: str, max_length: int) -> str:
    text = text.strip()
    if len(text) <= max_length:
        return text
    if max_length <= 1:
        return text[:max_length]
    cut = text[: max_length - 1].rstrip()
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0].rstrip(" ,.;:-")
    return (cut.rstrip() + "…")[:max_length]


def _build_title(context: dict[str, Any], settings: Settings) -> tuple[str, str]:
    raw_hook = context.get("hook") or context.get("clip_title") or context.get("text") or ""
    first_sentence = str(raw_hook).split(". ")[0]
    title = _clean_text(_FILLER_OPENING_RE.sub("", first_sentence.strip()))
    title = title.strip(" \"'“”")
    if not title:
        first = _clean_text(str(context.get("text") or "").split(". ")[0])
        title = _FILLER_OPENING_RE.sub("", first).strip() or _clean_text(
            str(context.get("podcast_title") or "Podcast Short")
        )
    if title:
        title = title[0].upper() + title[1:]
    title_limit = settings.seo_title_max_length
    if len(title) < 12:
        suffix = _clean_text(str(context.get("source_name") or context.get("podcast_title") or ""))
        candidate = f"{title} | {suffix}".strip(" |")
        if len(candidate) > len(title):
            title = candidate
    title = _truncate_words(title, title_limit)
    if len(title) < 1:
        title = "Podcast Short"
    return title, "title derived from the clip hook sentence"


def _extract_keywords(
    clip_words: list[TranscriptWord], text: str, *, limit: int
) -> list[dict[str, Any]]:
    counts: dict[str, int] = {}
    first_seen: dict[str, int] = {}
    importance: dict[str, float] = {}
    display: dict[str, str] = {}
    source_words = clip_words
    if not source_words:
        tokens = _TOKEN_RE.findall(text)
        for index, token in enumerate(tokens):
            lower = token.lower().strip("'-")
            if len(lower) < 3 or lower in _STOPWORDS:
                continue
            counts[lower] = counts.get(lower, 0) + 1
            first_seen.setdefault(lower, index)
            importance[lower] = max(importance.get(lower, 0.0), word_importance(lower))
            display.setdefault(lower, lower)
    else:
        for index, word in enumerate(source_words):
            raw = _clean_text(word.text)
            for token in _TOKEN_RE.findall(raw):
                lower = token.lower().strip("'-")
                if len(lower) < 3 or lower in _STOPWORDS or lower.isdigit():
                    continue
                if lower.endswith("'s"):
                    lower = lower[:-2]
                if len(lower) < 3:
                    continue
                counts[lower] = counts.get(lower, 0) + 1
                first_seen.setdefault(lower, index)
                importance[lower] = max(
                    importance.get(lower, 0.0), word_importance(lower)
                )
                display.setdefault(lower, token.strip("'-"))
    ranked = sorted(
        counts,
        key=lambda token: (
            -counts[token],
            -importance.get(token, 0.0),
            first_seen.get(token, 10**9),
            token,
        ),
    )
    result: list[dict[str, Any]] = []
    for token in ranked[:limit]:
        result.append(
            {
                "keyword": token,
                "display": display.get(token, token),
                "count": counts[token],
                "importance": round(importance.get(token, 0.0), 3),
            }
        )
    return result


def _build_hashtags(keywords: list[dict[str, Any]], settings: Settings) -> list[str]:
    hashtags: list[str] = ["#Shorts"]
    for item in keywords:
        token = re.sub(r"[^A-Za-z0-9]", "", str(item["display"]))
        if len(token) < 3:
            continue
        token = token[:28]
        candidate = "#" + token[0].upper() + token[1:]
        if candidate.lower() in {tag.lower() for tag in hashtags}:
            continue
        hashtags.append(candidate)
        if len(hashtags) >= settings.seo_max_hashtags:
            break
    if len(hashtags) < 2:
        hashtags.append("#Podcast")
    return hashtags[: settings.seo_max_hashtags]


def _build_tags(
    keywords: list[dict[str, Any]],
    context: dict[str, Any],
    settings: Settings,
) -> list[str]:
    candidates: list[str] = []
    for item in keywords:
        token = _clean_text(str(item["keyword"]))
        if 2 <= len(token) <= 30 and token not in candidates:
            candidates.append(token)
    source_name = _clean_text(str(context.get("source_name") or ""))
    if source_name:
        for token in _TOKEN_RE.findall(source_name):
            lower = token.lower()
            if len(lower) >= 3 and lower not in _STOPWORDS and lower not in candidates:
                candidates.append(lower)
            if len(candidates) >= settings.seo_max_tags:
                break
    for extra in ("podcast", "shorts"):
        if extra not in candidates:
            candidates.append(extra)
    selected: list[str] = []
    total = 0
    for tag in candidates:
        if len(selected) >= settings.seo_max_tags:
            break
        tag = _truncate_words(tag, 30)
        if not tag or tag in selected:
            continue
        # YouTube counts tags with commas/quotes before filtering.
        included = bool(re.search(r"\s", tag))
        width = len(tag) + (2 if included else 0) + (1 if selected else 0)
        if total + width > settings.seo_tags_max_chars:
            continue
        selected.append(tag)
        total += width
    return selected


def _build_description(
    context: dict[str, Any],
    *,
    clip_text: str,
    hashtags: list[str],
    settings: Settings,
) -> str:
    podcast_title = _clean_text(str(context.get("podcast_title") or "the original podcast"))
    source_name = _clean_text(str(context.get("source_name") or "the source publisher"))
    webpage_url = _clean_text(str(context.get("webpage_url") or ""))
    license_name = _clean_text(str(context.get("license_name") or "the recorded licence"))
    license_url = _clean_text(
        str(context.get("license_url") or context.get("rights_evidence_url") or "")
    )
    evidence_url = _clean_text(str(context.get("rights_evidence_url") or ""))
    attribution_text = _clean_text(str(context.get("attribution_text") or ""))

    quote = _truncate_words(_clean_text(clip_text), 900)
    lines: list[str] = [
        quote,
        "",
        f'Credit: "{podcast_title}" by {source_name}. Original episode: {webpage_url}',
        f"Licence: {license_name}"
        + (f" ({license_url})" if license_url else "")
        + (f" — rights evidence: {evidence_url}" if evidence_url else ""),
    ]
    if context.get("attribution_required"):
        lines.append("Attribution to the original podcast is required by this licence.")
    if context.get("share_alike_required"):
        lines.append("This licence has a share-alike condition; reuse must keep the same licence.")
    if attribution_text:
        lines.append(f"Attribution note: {attribution_text}")
    lines.extend(
        [
            "",
            "This Short uses the original podcast audio with added word-synced captions, "
            "vertical framing and loudness normalization.",
            "",
            " ".join(hashtags),
        ]
    )
    description = _clean_text("\n".join(lines))
    # Preserve line breaks while removing characters YouTube rejects.
    description = "\n".join(
        _clean_text(line) for line in "\n".join(lines).splitlines()
    ).strip()
    if len(description) > settings.seo_description_max_length:
        description = _truncate_words(description, settings.seo_description_max_length)
    return description


class SeoService:
    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings

    def _load_context(self, clip_id: int) -> dict[str, Any]:
        with self.database.connection() as conn:
            clip_row = conn.execute(
                """
                SELECT c.*, p.title AS podcast_title, p.webpage_url, p.source_id,
                       p.thumbnail_url, p.duration_ms AS podcast_duration_ms,
                       s.name AS source_name, s.url AS source_url, s.site_url,
                       s.rights_evidence_url,
                       l.name AS license_name, l.spdx_id AS license_spdx_id,
                       l.url AS license_url, l.attribution_required,
                       l.share_alike_required, l.attribution_text,
                       t.id AS transcript_id
                FROM clips c
                JOIN podcasts p ON p.id = c.podcast_id
                JOIN sources s ON s.id = p.source_id
                LEFT JOIN licenses l ON l.id = s.license_id
                LEFT JOIN transcripts t
                       ON t.podcast_id = p.id AND t.status = 'completed'
                WHERE c.id = ?
                """,
                (clip_id,),
            ).fetchone()
            if clip_row is None:
                raise PermanentAgentError(f"Clip {clip_id} was not found.")
            render_row = conn.execute(
                """
                SELECT * FROM renders
                WHERE clip_id = ? AND qc_status = 'passed'
                ORDER BY version DESC LIMIT 1
                """,
                (clip_id,),
            ).fetchone()
        if render_row is None:
            raise PermanentAgentError(
                f"Clip {clip_id} has no QC-passed render; SEO metadata is only generated "
                "after the quality gate passes."
            )
        context = dict(clip_row)
        context["render_id"] = int(render_row["id"])
        context["render_output_path"] = render_row["output_path"]
        if not context.get("license_name"):
            raise PermanentAgentError(
                f"Clip {clip_id} has no recorded licence; SEO metadata cannot add a "
                "truthful credit without license evidence."
            )
        return context

    def _clip_transcript_text(
        self, context: dict[str, Any]
    ) -> tuple[str, list[TranscriptWord], str]:
        transcript_id = context.get("transcript_id")
        words: list[TranscriptWord] = []
        if transcript_id is not None:
            words = load_transcript_words(self.database, int(transcript_id))
        clip_start = int(context["start_ms"])
        clip_end = int(context["end_ms"])
        selected = _clip_words(words, clip_start, clip_end)
        text = _join_words(selected)
        if not text.strip():
            text = _clean_text(str(context.get("text") or ""))
        hash_source = " ".join(_TOKEN_RE.findall(text.lower()))
        text_sha = hashlib.sha256(hash_source.encode("utf-8")).hexdigest()
        return text, selected, text_sha

    def generate(self, clip_id: int) -> tuple[dict[str, Any], SeoOutcome]:
        context = self._load_context(clip_id)
        clip_text, clip_words, text_sha = self._clip_transcript_text(context)
        if not clip_text.strip():
            raise PermanentAgentError(f"Clip {clip_id} has no transcript text for SEO.")
        keywords = _extract_keywords(
            clip_words, clip_text, limit=max(20, self.settings.seo_max_tags * 2)
        )
        title, title_reason = _build_title(context, self.settings)
        hashtags = _build_hashtags(keywords, self.settings)
        tags = _build_tags(keywords, context, self.settings)
        description = _build_description(
            context,
            clip_text=clip_text,
            hashtags=hashtags,
            settings=self.settings,
        )
        tags_total = len(",".join(tags))
        rationale = (
            f"{SEO_PROMPT_VERSION} ({SEO_MODEL}); {title_reason}; "
            f"{len(keywords)} content keyword(s) extracted from actual transcript words "
            f"({', '.join(item['keyword'] for item in keywords[:8])}); "
            f"{len(hashtags)} hashtag(s), {len(tags)} tag(s), tags length {tags_total}/500; "
            f"credit cites '{context.get('podcast_title')}' / {context.get('source_name')} "
            f"under {context.get('license_name')}. No LLM qualitative pass used."
        )
        now_iso = to_iso(utc_now())
        tags_list = list(tags)
        hashtags_list = list(hashtags)
        with self.database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT * FROM seo_metadata WHERE clip_id = ?", (clip_id,)
                ).fetchone()
                created = False
                updated = False
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO seo_metadata (
                            clip_id, render_id, title, description, tags_json,
                            hashtags_json, category_id, privacy_status, seo_model,
                            prompt_version, rationale, source_text_sha256,
                            created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clip_id,
                            context["render_id"],
                            title,
                            description,
                            _json_dumps(tags_list),
                            _json_dumps(hashtags_list),
                            self.settings.youtube_category_id,
                            self.settings.youtube_privacy_status,
                            SEO_MODEL,
                            SEO_PROMPT_VERSION,
                            rationale,
                            text_sha,
                            now_iso,
                            now_iso,
                        ),
                    )
                    created = True
                else:
                    same = (
                        int(existing["render_id"] or 0) == int(context["render_id"])
                        and existing["title"] == title
                        and existing["description"] == description
                        and _load_json_array(existing["tags_json"]) == tags_list
                        and _load_json_array(existing["hashtags_json"]) == hashtags_list
                        and existing["category_id"] == self.settings.youtube_category_id
                        and existing["privacy_status"] == self.settings.youtube_privacy_status
                        and existing["seo_model"] == SEO_MODEL
                        and existing["prompt_version"] == SEO_PROMPT_VERSION
                        and existing["rationale"] == rationale
                        and existing["source_text_sha256"] == text_sha
                    )
                    if not same:
                        conn.execute(
                            """
                            UPDATE seo_metadata
                            SET render_id = ?, title = ?, description = ?, tags_json = ?,
                                hashtags_json = ?, category_id = ?, privacy_status = ?,
                                seo_model = ?, prompt_version = ?, rationale = ?,
                                source_text_sha256 = ?, updated_at = ?
                            WHERE clip_id = ?
                            """,
                            (
                                context["render_id"],
                                title,
                                description,
                                _json_dumps(tags_list),
                                _json_dumps(hashtags_list),
                                self.settings.youtube_category_id,
                                self.settings.youtube_privacy_status,
                                SEO_MODEL,
                                SEO_PROMPT_VERSION,
                                rationale,
                                text_sha,
                                now_iso,
                                clip_id,
                            ),
                        )
                        updated = True
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        outcome = SeoOutcome(
            clip_id=clip_id,
            render_id=int(context["render_id"]),
            title=title,
            description=description,
            tags=tuple(tags_list),
            hashtags=tuple(hashtags_list),
            category_id=self.settings.youtube_category_id,
            privacy_status=self.settings.youtube_privacy_status,
            seo_model=SEO_MODEL,
            prompt_version=SEO_PROMPT_VERSION,
            rationale=rationale,
            created=created,
            updated=updated,
            title_length=len(title),
            description_length=len(description),
            tags_total_chars=tags_total,
            keyword_count=len(keywords),
            keywords=tuple(keywords[:10]),
        )
        payload = self.metadata_payload(clip_id)
        return payload, outcome

    @staticmethod
    def _metadata_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "clip_id": int(row["clip_id"]),
            "render_id": int(row["render_id"]) if row["render_id"] is not None else None,
            "title": row["title"],
            "description": row["description"],
            "tags": _load_json_array(row["tags_json"]),
            "hashtags": _load_json_array(row["hashtags_json"]),
            "category_id": row["category_id"],
            "privacy_status": row["privacy_status"],
            "seo_model": row["seo_model"],
            "prompt_version": row["prompt_version"],
            "rationale": row["rationale"],
            "source_text_sha256": row["source_text_sha256"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def metadata_payload(self, clip_id: int) -> dict[str, Any]:
        with self.database.connection() as conn:
            row = conn.execute(
                "SELECT * FROM seo_metadata WHERE clip_id = ?", (clip_id,)
            ).fetchone()
        if row is None:
            raise PermanentAgentError(f"SEO metadata for clip {clip_id} was not found.")
        return self._metadata_from_row(row)

    def get_metadata(self, clip_id: int) -> dict[str, Any] | None:
        with self.database.connection() as conn:
            row = conn.execute(
                "SELECT * FROM seo_metadata WHERE clip_id = ?", (clip_id,)
            ).fetchone()
        return self._metadata_from_row(row) if row is not None else None

    def list_metadata(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self.database.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM seo_metadata ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._metadata_from_row(row) for row in rows]

    def generate_and_persist(self, clip_id: int) -> SeoOutcome:
        _, outcome = self.generate(clip_id)
        return outcome
