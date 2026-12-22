"""Researcher building blocks: fetch real feeds/pages, parse them, persist.

Nothing here contains a catalog of shows. Feeds and show pages are fetched over
HTTP at run time; only the license terms actually present in the fetched feed
or page are recorded. Parsing helpers are pure functions so they can be tested
without the network.
"""

from __future__ import annotations

import html as html_lib
import json
import re
import sqlite3
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import UTC
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from pydantic import BaseModel, ConfigDict

from shorts_factory.clock import to_iso, utc_now
from shorts_factory.database import Database
from shorts_factory.licenses import (
    LicenseDefinition,
    license_from_podcast_tag,
    match_license,
    most_restrictive,
)

ITUNES_SEARCH_URL = "https://itunes.apple.com/search"

DEFAULT_DISCOVERY_QUERIES: tuple[str, ...] = (
    "creative commons podcast",
    "open source podcast",
    "science podcast",
    "technology interview podcast",
    "history podcast",
    "education podcast",
)

_AUDIO_EXTENSIONS = (
    ".mp3",
    ".m4a",
    ".aac",
    ".ogg",
    ".oga",
    ".opus",
    ".wav",
    ".flac",
    ".mp4",
)
_ABOUT_LINK_RE = re.compile(r"(about|licen[cs]e|terms|legal|faq|copyright)", re.IGNORECASE)
_FEED_LINK_RE = re.compile(
    r"(/feed(?:/|$|\?)|/rss(?:/|$|\?)|feed\.xml$|\.rss$|/podcast\.xml$|/itunes$)",
    re.IGNORECASE,
)
_LICENSE_URL_RE = re.compile(
    r"creativecommons\.org/(?:licenses/|publicdomain/)", re.IGNORECASE
)
_EXCERPT_HINTS = (
    "creativecommons.org",
    "creative commons",
    "public domain",
    "licensed under",
    "license",
    "licence",
)


class DiscoveryError(RuntimeError):
    """Base error for discovery fetches and parsing."""


class FeedParseError(DiscoveryError):
    """A fetched document is not a usable podcast feed."""


class FetchedResource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    requested_url: str
    final_url: str
    status_code: int
    content_type: str
    content: bytes

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")


class LicenseEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: str
    evidence_url: str
    license_url: str | None = None
    excerpt: str


class FeedLicenseCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    license: LicenseDefinition
    evidence: LicenseEvidence


class FeedEpisode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    external_id: str
    title: str
    description: str | None = None
    webpage_url: str
    media_url: str
    media_type: str | None = None
    enclosure_length_bytes: int | None = None
    duration_ms: int | None = None
    published_at: str | None = None
    thumbnail_url: str | None = None
    published_raw: str | None = None


class ParsedFeed(BaseModel):
    model_config = ConfigDict(extra="forbid")

    feed_url: str
    title: str
    site_url: str | None = None
    description: str | None = None
    language: str | None = None
    raw_language: str | None = None
    copyright: str | None = None
    author: str | None = None
    image_url: str | None = None
    episodes: list[FeedEpisode] = field(default_factory=list)
    license_candidates: list[FeedLicenseCandidate] = field(default_factory=list)


class ITunesPodcast(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    collection_id: int | None = None
    name: str
    artist: str | None = None
    feed_url: str
    show_url: str | None = None
    genre: str | None = None
    track_count: int | None = None


class PageInspection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page_url: str
    is_feed: bool = False
    feed_urls: list[str] = field(default_factory=list)
    license_candidates: list[FeedLicenseCandidate] = field(default_factory=list)
    fetched_pages: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Small parsing utilities
# ---------------------------------------------------------------------------


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _direct_children(parent: ET.Element, local_name: str) -> list[ET.Element]:
    return [child for child in list(parent) if _local_name(child.tag) == local_name]


def _first_text(parent: ET.Element, local_name: str) -> str | None:
    for child in _direct_children(parent, local_name):
        if child.text and child.text.strip():
            return child.text.strip()
    return None


def strip_html(value: str | None) -> str | None:
    if not value:
        return None
    text = re.sub(r"<script\b[^>]*>.*?</script>", " ", value, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<style\b[^>]*>.*?</style>", " ", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_lib.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def excerpt_around(text: str, needles: tuple[str, ...] = _EXCERPT_HINTS, window: int = 180) -> str:
    normalized = re.sub(r"\s+", " ", text).strip()
    lower = normalized.lower()
    index = -1
    for needle in needles:
        found = lower.find(needle)
        if found >= 0 and (index < 0 or found < index):
            index = found
    if index < 0:
        return normalized[: window * 2].strip()
    start = max(0, index - window)
    end = min(len(normalized), index + window)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(normalized) else ""
    return f"{prefix}{normalized[start:end].strip()}{suffix}"[: 2 * window + 4]


def normalize_language(raw: str | None) -> str | None:
    if not raw:
        return None
    value = raw.strip().lower().replace("_", "-")
    if not value:
        return None
    primary = value.split("-", 1)[0]
    return primary[:2] if primary else None


def parse_duration_ms(raw: str | None) -> int | None:
    if not raw:
        return None
    value = raw.strip().lower()
    if not value:
        return None
    if value.isdigit():
        seconds = int(value)
    elif ":" in value:
        parts = [part.strip() for part in value.split(":")]
        if not all(part.isdigit() for part in parts) or len(parts) > 3:
            return None
        seconds = 0
        for part in parts:
            seconds = seconds * 60 + int(part)
    else:
        return None
    return seconds * 1000 if seconds > 0 else None


def parse_published_at(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        parsed = parsedate_to_datetime(raw.strip())
    except (TypeError, ValueError, IndexError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return to_iso(parsed)


def is_audio_enclosure(url: str, media_type: str | None) -> bool:
    if media_type:
        lowered = media_type.strip().lower()
        if lowered.startswith("audio/"):
            return True
        if lowered.startswith(("video/", "image/", "text/")):
            return False
    path = urlparse(url).path.lower()
    return path.endswith(_AUDIO_EXTENSIONS)


def _absolute_http_url(base_url: str, candidate: str | None) -> str | None:
    if not candidate:
        return None
    url = urljoin(base_url, candidate.strip())
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return url


# ---------------------------------------------------------------------------
# HTTP fetching
# ---------------------------------------------------------------------------


def build_http_client(settings: Any) -> httpx.AsyncClient:
    timeout = httpx.Timeout(
        settings.discovery_timeout_seconds,
        connect=min(10.0, settings.discovery_timeout_seconds),
    )
    return httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": settings.discovery_user_agent},
        trust_env=False,
    )


async def fetch_limited(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int,
) -> FetchedResource:
    """Fetch a URL with a hard byte cap, returning the decoded body."""
    chunks: list[bytes] = []
    total = 0
    try:
        async with client.stream("GET", url) as response:
            if response.status_code >= 400:
                raise DiscoveryError(
                    f"HTTP {response.status_code} while fetching {url}"
                )
            async for chunk in response.aiter_bytes():
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise DiscoveryError(
                        f"Response from {url} exceeded the {max_bytes} byte limit."
                    )
                chunks.append(chunk)
            content_type = response.headers.get("content-type", "")
            final_url = str(response.url)
            status_code = response.status_code
    except httpx.HTTPError as exc:
        raise DiscoveryError(f"Network error fetching {url}: {exc}") from exc
    except httpx.TimeoutException as exc:
        raise DiscoveryError(f"Timed out fetching {url}") from exc
    return FetchedResource(
        requested_url=url,
        final_url=final_url,
        status_code=status_code,
        content_type=content_type,
        content=b"".join(chunks),
    )


async def search_itunes(
    client: httpx.AsyncClient,
    query: str,
    *,
    limit: int = 25,
    country: str = "US",
) -> list[ITunesPodcast]:
    """Search the public iTunes podcast directory for real shows."""
    try:
        response = await client.get(
            ITUNES_SEARCH_URL,
            params={
                "term": query,
                "media": "podcast",
                "entity": "podcast",
                "limit": max(1, min(limit, 100)),
                "country": country,
            },
        )
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise DiscoveryError(f"iTunes search failed for {query!r}: {exc}") from exc

    results = payload.get("results", []) if isinstance(payload, dict) else []
    podcasts: list[ITunesPodcast] = []
    for entry in results:
        if not isinstance(entry, dict):
            continue
        feed_url = entry.get("feedUrl")
        name = entry.get("collectionName") or entry.get("trackName")
        if not isinstance(feed_url, str) or not feed_url.strip():
            continue
        if not isinstance(name, str) or not name.strip():
            continue
        collection_id = entry.get("collectionId")
        track_count = entry.get("trackCount")
        podcasts.append(
            ITunesPodcast(
                collection_id=collection_id if isinstance(collection_id, int) else None,
                name=name.strip(),
                artist=(
                    entry.get("artistName")
                    if isinstance(entry.get("artistName"), str)
                    else None
                ),
                feed_url=feed_url.strip(),
                show_url=(
                    entry.get("collectionViewUrl")
                    if isinstance(entry.get("collectionViewUrl"), str)
                    else None
                ),
                genre=(
                    entry.get("primaryGenreName")
                    if isinstance(entry.get("primaryGenreName"), str)
                    else None
                ),
                track_count=track_count if isinstance(track_count, int) else None,
            )
        )
    return podcasts


# ---------------------------------------------------------------------------
# RSS parsing
# ---------------------------------------------------------------------------


def _license_candidate_from_element(
    element: ET.Element, *, feed_url: str
) -> FeedLicenseCandidate | None:
    identifier = (element.text or "").strip()
    attrs = element.attrib
    url = (
        attrs.get("url")
        or attrs.get("href")
        or attrs.get("resource")
        or attrs.get("{http://www.w3.org/1999/02/22-rdf-syntax-ns#}resource")
        or ""
    ).strip()
    definition = license_from_podcast_tag(identifier or None, url or None)
    if definition is None:
        return None
    parts = [part for part in (identifier, url) if part]
    excerpt = "license tag: " + " ".join(parts)
    return FeedLicenseCandidate(
        license=definition,
        evidence=LicenseEvidence(
            kind="feed_license_tag",
            evidence_url=feed_url,
            license_url=url or definition.url,
            excerpt=excerpt[:400],
        ),
    )


_SHOW_LEVEL_PHRASES = (
    "all recordings",
    "all episodes",
    "all content",
    "unless otherwise noted",
    "this podcast is licensed",
    "this show is licensed",
    "episodes are licensed",
    "show notes are licensed",
    "episodes and show notes",
    "podcast is licensed",
    "released under",
    "published under",
)
_MUSIC_CREDIT_TERMS = (
    "music",
    "theme song",
    "theme music",
    "soundtrack",
    "bandcamp",
    "soundcloud",
    "intro music",
    "outro music",
    "song by",
    "track by",
    "composer",
    "performed by",
)
_SHOW_NOUNS = ("episode", "recording", "podcast", "show notes", "the show", "series")


_MEDIA_CREDIT_TERMS = (
    "photo",
    "image",
    "photograph",
    "illustration",
    "artwork",
    "video clip",
    "thumbnail",
)
_SHOW_NOUN_RE = re.compile(
    r"(episodes?|recordings?|podcast|show notes|this show|the show|series|all content)"
)
_LICENSING_VERB_RE = re.compile(
    r"(licensed|licence|license|released|published|dedicated|available)"
)


def is_show_level_license_context(context: str, *, allow_copyright: bool = False) -> bool:
    """Accept only show-level license statements, not photo/music/song credits."""
    lowered = re.sub(r"\s+", " ", context.lower())
    if any(phrase in lowered for phrase in _SHOW_LEVEL_PHRASES):
        return True
    show_noun = _SHOW_NOUN_RE.search(lowered)
    licensing_verb = _LICENSING_VERB_RE.search(lowered)
    if show_noun is not None and licensing_verb is not None:
        distance = abs(show_noun.start() - licensing_verb.start())
        if distance <= 100:
            return True
    if any(term in lowered for term in _MUSIC_CREDIT_TERMS):
        return False
    if any(term in lowered for term in _MEDIA_CREDIT_TERMS):
        return False
    if allow_copyright:
        return any(marker in lowered for marker in ("copyright", "©"))
    return False


def _text_license_candidates(
    text: str | None,
    *,
    page_url: str,
    kind: str,
    allow_copyright: bool = False,
) -> list[FeedLicenseCandidate]:
    if not text:
        return []
    lowered = text.lower()
    starts: list[int] = []
    for needle in ("creative commons", "creativecommons.org", "public domain"):
        offset = 0
        while len(starts) < 8:
            found = lowered.find(needle, offset)
            if found < 0:
                break
            starts.append(found)
            offset = found + len(needle)
    starts.sort()
    seen_positions: set[int] = set()
    for position in starts:
        if position in seen_positions:
            continue
        seen_positions.add(position)
        window_start = max(0, position - 300)
        window = text[window_start : position + 500]
        definition = match_license(window)
        if definition is None:
            continue
        excerpt = excerpt_around(window)
        if not is_show_level_license_context(excerpt, allow_copyright=allow_copyright):
            continue
        return [
            FeedLicenseCandidate(
                license=definition,
                evidence=LicenseEvidence(
                    kind=kind,
                    evidence_url=page_url,
                    license_url=definition.url,
                    excerpt=excerpt[:420],
                ),
            )
        ]
    definition = match_license(text[:200_000])
    if definition is None:
        return []
    excerpt = excerpt_around(text[:200_000])
    if not is_show_level_license_context(excerpt, allow_copyright=allow_copyright):
        return []
    return [
        FeedLicenseCandidate(
            license=definition,
            evidence=LicenseEvidence(
                kind=kind,
                evidence_url=page_url,
                license_url=definition.url,
                excerpt=excerpt[:420],
            ),
        )
    ]


def _license_candidates_from_feed_metadata(
    channel: ET.Element,
    feed_url: str,
) -> list[FeedLicenseCandidate]:
    candidates: list[FeedLicenseCandidate] = []

    # Explicit <podcast:license> / <creativecommons:license> / <license> tags.
    for child in list(channel):
        if _local_name(child.tag) != "license":
            continue
        candidate = _license_candidate_from_element(child, feed_url=feed_url)
        if candidate is not None:
            candidates.append(candidate)

    # Channel-level description and copyright statements only; episode notes often
    # carry third-party music credits and must not be mistaken for a show license.
    description = strip_html(_first_text(channel, "description"))
    copyright_text = _first_text(channel, "copyright")
    for kind, raw_text in (("feed_copyright", copyright_text), ("feed_description", description)):
        candidates.extend(
            _text_license_candidates(
                raw_text,
                page_url=feed_url,
                kind=kind,
                allow_copyright=(kind == "feed_copyright"),
            )
        )
    return candidates


def parse_feed(content: bytes | str, feed_url: str) -> ParsedFeed:
    """Parse an RSS 2.0 podcast feed fetched from ``feed_url``."""
    raw_bytes = content.encode("utf-8") if isinstance(content, str) else content
    try:
        root = ET.fromstring(raw_bytes)
    except ET.ParseError as exc:
        raise FeedParseError(f"Invalid XML from {feed_url}: {exc}") from exc

    if _local_name(root.tag) != "rss":
        raise FeedParseError(
            f"Unsupported feed format <{_local_name(root.tag)}> from {feed_url}; expected RSS."
        )
    channels = _direct_children(root, "channel")
    if not channels:
        raise FeedParseError(f"RSS feed from {feed_url} has no <channel>.")
    channel = channels[0]

    title = _first_text(channel, "title") or feed_url
    site_url = _absolute_http_url(feed_url, _first_text(channel, "link"))
    description = strip_html(_first_text(channel, "description"))
    raw_language = _first_text(channel, "language")
    copyright_text = _first_text(channel, "copyright")
    author = _first_text(channel, "author")

    image_url: str | None = None
    for image_child in _direct_children(channel, "image"):
        href = image_child.attrib.get("href")
        if href and _absolute_http_url(feed_url, href):
            image_url = _absolute_http_url(feed_url, href)
            break
        url_text = _first_text(image_child, "url")
        if url_text:
            image_url = _absolute_http_url(feed_url, url_text)
            break
    if image_url is None:
        for child in list(channel):
            if _local_name(child.tag) == "image":
                href = child.attrib.get("href")
                if href:
                    image_url = _absolute_http_url(feed_url, href)
                    break

    episodes: list[FeedEpisode] = []
    seen_external_ids: set[str] = set()

    for item in _direct_children(channel, "item"):
        enclosure_url: str | None = None
        media_type: str | None = None
        enclosure_length: int | None = None
        for enclosure in _direct_children(item, "enclosure"):
            candidate_url = _absolute_http_url(feed_url, enclosure.attrib.get("url"))
            candidate_type = (enclosure.attrib.get("type") or "").strip() or None
            if candidate_url is None:
                continue
            if not is_audio_enclosure(candidate_url, candidate_type):
                continue
            enclosure_url = candidate_url
            media_type = candidate_type
            raw_length = (enclosure.attrib.get("length") or "").strip()
            if raw_length.isdigit() and int(raw_length) > 0:
                enclosure_length = int(raw_length)
            break
        if enclosure_url is None:
            continue

        episode_title = (_first_text(item, "title") or "Untitled episode").strip()
        guid = _first_text(item, "guid")
        external_id = (guid or enclosure_url).strip()
        if not external_id or external_id in seen_external_ids:
            continue
        seen_external_ids.add(external_id)

        webpage_url = (
            _absolute_http_url(feed_url, _first_text(item, "link"))
            or site_url
            or feed_url
        )
        raw_description = (
            _first_text(item, "description")
            or _first_text(item, "encoded")
            or _first_text(item, "summary")
        )
        description_text = strip_html(raw_description)
        if description_text and len(description_text) > 4000:
            description_text = description_text[:3997].rstrip() + "..."

        published_raw = _first_text(item, "pubdate")
        published_at = parse_published_at(published_raw)
        duration_ms = parse_duration_ms(_first_text(item, "duration"))

        thumbnail_url = image_url
        for image_child in _direct_children(item, "image"):
            href = image_child.attrib.get("href")
            resolved = _absolute_http_url(feed_url, href)
            if resolved:
                thumbnail_url = resolved
                break

        episodes.append(
            FeedEpisode(
                external_id=external_id,
                title=episode_title,
                description=description_text,
                webpage_url=webpage_url,
                media_url=enclosure_url,
                media_type=media_type,
                enclosure_length_bytes=enclosure_length,
                duration_ms=duration_ms,
                published_at=published_at,
                thumbnail_url=thumbnail_url,
                published_raw=published_raw,
            )
        )

    candidates = _license_candidates_from_feed_metadata(channel, feed_url)
    return ParsedFeed(
        feed_url=feed_url,
        title=title,
        site_url=site_url,
        description=description[:2000] if description else None,
        language=normalize_language(raw_language),
        raw_language=raw_language,
        copyright=copyright_text,
        author=author,
        image_url=image_url,
        episodes=episodes,
        license_candidates=candidates,
    )


# ---------------------------------------------------------------------------
# Show page inspection
# ---------------------------------------------------------------------------


class _HTMLCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.meta: dict[str, str] = {}
        self.feed_links: list[tuple[str, str, str]] = []
        self.license_links: list[str] = []
        self.anchors: list[tuple[str, str]] = []
        self.text_parts: list[str] = []
        self._anchor_href: str | None = None
        self._anchor_parts: list[str] = []
        self._skip_depth = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attrs = {key.lower(): (value or "") for key, value in attrs_list}
        if tag in ("script", "style", "noscript", "svg"):
            self._skip_depth += 1
            return
        if tag == "title":
            self._in_title = True
            return
        if tag == "meta":
            key = (attrs.get("name") or attrs.get("property") or attrs.get("http-equiv") or "")
            content = attrs.get("content", "")
            if key and content:
                self.meta[key.lower()] = content
            return
        if tag == "link":
            href = attrs.get("href", "").strip()
            if not href:
                return
            rel = attrs.get("rel", "").lower()
            link_type = attrs.get("type", "").lower()
            if "license" in rel.split():
                self.license_links.append(href)
            if ("alternate" in rel.split() and ("rss" in link_type or "atom" in link_type)) or (
                "rss" in link_type or "atom" in link_type
            ):
                self.feed_links.append((href, attrs.get("title", ""), link_type))
            return
        if tag == "a":
            self._anchor_href = attrs.get("href", "").strip() or None
            self._anchor_parts = []
            return

    def handle_startendtag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs_list)
        if tag.lower() == "a":
            self.handle_endtag("a")
        elif tag.lower() in ("script", "style", "noscript", "svg"):
            self._skip_depth = max(0, self._skip_depth - 1)

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._in_title:
            self.title_parts.append(data)
        if self._anchor_href is not None:
            self._anchor_parts.append(data)
        self.text_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("script", "style", "noscript", "svg"):
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if tag == "title":
            self._in_title = False
            return
        if tag == "a" and self._anchor_href is not None:
            text = re.sub(r"\s+", " ", " ".join(self._anchor_parts)).strip()
            self.anchors.append((self._anchor_href, text))
            self._anchor_href = None
            self._anchor_parts = []

    def snapshot(self) -> dict[str, Any]:
        normalized_text = re.sub(r"\s+", " ", " ".join(self.text_parts)).strip()
        return {
            "title": re.sub(r"\s+", " ", " ".join(self.title_parts)).strip(),
            "meta": self.meta,
            "feed_links": self.feed_links,
            "license_links": self.license_links,
            "anchors": self.anchors,
            "text": normalized_text,
        }


def _license_candidates_from_html(
    html: str, page_url: str, *, page_kind: str
) -> list[FeedLicenseCandidate]:
    collector = _HTMLCollector()
    try:
        collector.feed(html)
        collector.close()
    except Exception:  # noqa: BLE001 - malformed HTML should not abort discovery
        pass
    parsed = collector.snapshot()
    text: str = parsed["text"]
    meta: dict[str, str] = parsed["meta"]
    candidates: list[FeedLicenseCandidate] = []

    # 1. Links pointing at a Creative Commons / public-domain deed, but only when
    # the surrounding text describes a show-level license (not music credits).
    for href, anchor_text in parsed["anchors"]:
        absolute_href = _absolute_http_url(page_url, href)
        combined = f"{absolute_href or ''} {anchor_text}"
        definition = match_license(combined)
        if definition is None:
            if not absolute_href or not _LICENSE_URL_RE.search(absolute_href):
                continue
            definition = match_license(absolute_href)
        if definition is None:
            continue
        if anchor_text:
            context = excerpt_around(text, needles=(anchor_text.lower()[:80],), window=200)
        else:
            context = excerpt_around(
                text, needles=("creative commons", "licensed under"), window=200
            )
        if not is_show_level_license_context(context):
            continue
        candidates.append(
            FeedLicenseCandidate(
                license=definition,
                evidence=LicenseEvidence(
                    kind=page_kind,
                    evidence_url=page_url,
                    license_url=absolute_href or definition.url,
                    excerpt=context[:420],
                ),
            )
        )
        return candidates

    # 2. Meta description / open graph description.
    for key in ("description", "og:description", "twitter:description"):
        content = meta.get(key)
        if not content:
            continue
        meta_candidates = _text_license_candidates(content, page_url=page_url, kind=page_kind)
        if meta_candidates:
            return meta_candidates

    # 3. Explicit license statement in visible page text.
    return _text_license_candidates(text[:200_000], page_url=page_url, kind=page_kind)


def _html_links(html: str, page_url: str) -> dict[str, Any]:
    collector = _HTMLCollector()
    try:
        collector.feed(html)
        collector.close()
    except Exception:  # noqa: BLE001
        pass
    parsed = collector.snapshot()
    feed_urls: list[str] = []
    for href, _title, _type in parsed["feed_links"]:
        resolved = _absolute_http_url(page_url, href)
        if resolved and resolved not in feed_urls:
            feed_urls.append(resolved)
    for href, _text in parsed["anchors"]:
        if not _FEED_LINK_RE.search(href):
            continue
        resolved = _absolute_http_url(page_url, href)
        if resolved and resolved not in feed_urls and not resolved.lower().endswith(".svg"):
            feed_urls.append(resolved)
    page_host = urlparse(page_url).netloc.lower()
    license_links: list[str] = []
    for href in [*parsed["license_links"]]:
        resolved = _absolute_http_url(page_url, href)
        if resolved and resolved not in license_links:
            license_links.append(resolved)
    related_links: list[str] = []
    for href, text in parsed["anchors"]:
        if not _ABOUT_LINK_RE.search(f"{href} {text}"):
            continue
        resolved = _absolute_http_url(page_url, href)
        if not resolved or resolved in related_links or resolved in feed_urls:
            continue
        if urlparse(resolved).netloc.lower() != page_host:
            continue
        related_links.append(resolved)
    return {
        "feed_urls": feed_urls[:5],
        "license_links": license_links[:3],
        "related_links": related_links[:5],
        "page_title": parsed["title"],
    }


def _looks_like_feed(resource: FetchedResource) -> bool:
    content_type = resource.content_type.lower()
    if "rss" in content_type or "atom" in content_type:
        return True
    head = resource.content[:400].lstrip().lower()
    return head.startswith(b"<?xml") and b"<rss" in resource.content[:2000].lower()


_TITLE_STOPWORDS = {
    "the",
    "and",
    "with",
    "from",
    "for",
    "this",
    "that",
    "podcast",
    "show",
    "radio",
    "network",
    "official",
    "site",
    "home",
    "audio",
    "video",
}


def _page_matches_expected_title(html: str, expected_title: str) -> bool:
    """Check that a followed About/License page actually belongs to this show."""
    expected_tokens = {
        token
        for token in re.findall(r"[a-z0-9]+", expected_title.lower())
        if len(token) >= 3 and token not in _TITLE_STOPWORDS
    }
    if not expected_tokens:
        return False
    collector = _HTMLCollector()
    try:
        collector.feed(html)
        collector.close()
    except Exception:  # noqa: BLE001
        pass
    parsed = collector.snapshot()
    haystack = f"{parsed['title']} {parsed['text']}"
    page_tokens = set(re.findall(r"[a-z0-9]+", haystack.lower()))
    if expected_tokens <= page_tokens:
        return True
    normalized_title = re.sub(r"[^a-z0-9]+", " ", expected_title.lower()).strip()
    normalized_page = re.sub(r"[^a-z0-9]+", " ", haystack.lower())
    return bool(normalized_title) and normalized_title in normalized_page


async def inspect_show_page(
    client: httpx.AsyncClient,
    show_url: str,
    settings: Any,
    *,
    expected_title: str | None = None,
) -> PageInspection:
    """Inspect a public show page for its RSS feed and license statement."""
    resource = await fetch_limited(
        client, show_url, max_bytes=settings.discovery_max_page_bytes
    )
    if _looks_like_feed(resource):
        return PageInspection(
            page_url=resource.final_url,
            is_feed=True,
            feed_urls=[resource.final_url],
        )

    page_url = resource.final_url
    html = resource.text
    fetched_pages = [page_url]
    candidates = _license_candidates_from_html(html, page_url, page_kind="show_page")
    links = _html_links(html, page_url)
    feed_urls: list[str] = list(links["feed_urls"])

    follow_targets: list[tuple[str, str]] = []
    for link in links["license_links"]:
        follow_targets.append((link, "license_page"))
    for link in links["related_links"]:
        if link not in links["license_links"]:
            follow_targets.append((link, "about_page"))

    max_follow = 2
    followed = 0
    for target_url, kind in follow_targets:
        if candidates or followed >= max_follow:
            break
        if target_url in fetched_pages:
            continue
        try:
            sub_resource = await fetch_limited(
                client, target_url, max_bytes=settings.discovery_max_page_bytes
            )
        except DiscoveryError:
            continue
        followed += 1
        fetched_pages.append(sub_resource.final_url)
        if _looks_like_feed(sub_resource):
            if sub_resource.final_url not in feed_urls:
                feed_urls.append(sub_resource.final_url)
            continue
        sub_html = sub_resource.text
        if expected_title and not _page_matches_expected_title(sub_html, expected_title):
            continue
        candidates = _license_candidates_from_html(
            sub_html, sub_resource.final_url, page_kind=kind
        )
        if not candidates:
            sub_links = _html_links(sub_html, sub_resource.final_url)
            for feed_candidate in sub_links["feed_urls"]:
                if feed_candidate not in feed_urls:
                    feed_urls.append(feed_candidate)
            for related in sub_links["related_links"]:
                if related not in links["related_links"] and related not in fetched_pages:
                    links["related_links"].append(related)

    # If the show page itself had no license, a linked license/about page may.
    if not candidates and not links["license_links"]:
        # A single extra pass through newly discovered related links (e.g. About).
        seen = set(fetched_pages)
        extra_targets = [
            link
            for link in links["related_links"]
            if link not in seen and link not in feed_urls
        ][:1]
        for target_url in extra_targets:
            try:
                sub_resource = await fetch_limited(
                    client, target_url, max_bytes=settings.discovery_max_page_bytes
                )
            except DiscoveryError:
                continue
            fetched_pages.append(sub_resource.final_url)
            if _looks_like_feed(sub_resource):
                continue
            if expected_title and not _page_matches_expected_title(
                sub_resource.text, expected_title
            ):
                continue
            candidates = _license_candidates_from_html(
                sub_resource.text, sub_resource.final_url, page_kind="about_page"
            )
            if candidates:
                break

    return PageInspection(
        page_url=page_url,
        feed_urls=feed_urls,
        license_candidates=candidates,
        fetched_pages=fetched_pages,
    )


_KIND_PRIORITY = {
    "license_page": 6,
    "about_page": 5,
    "show_page": 4,
    "feed_license_tag": 3,
    "feed_copyright": 2,
    "feed_description": 1,
}


def choose_license_candidate(
    candidates: list[FeedLicenseCandidate],
) -> FeedLicenseCandidate | None:
    """Pick the most restrictive license and the strongest evidence for it."""
    if not candidates:
        return None
    chosen_license = most_restrictive(candidate.license for candidate in candidates)
    matching = [
        candidate for candidate in candidates if candidate.license.key == chosen_license.key
    ]
    return max(
        matching,
        key=lambda candidate: _KIND_PRIORITY.get(candidate.evidence.kind, 0),
    )


# ---------------------------------------------------------------------------
# SQLite persistence for discovered sources and episodes
# ---------------------------------------------------------------------------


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


@dataclass(slots=True)
class SourceUpsert:
    source_id: int
    created: bool


def upsert_source(
    database: Database,
    *,
    name: str,
    feed_url: str,
    site_url: str | None,
    description: str | None,
    license_id: int | None,
    evidence_url: str | None,
    rights_notes: str | None,
    discovery_evidence: dict[str, Any],
) -> SourceUpsert:
    """Insert or refresh a discovered RSS source (without deciding rights)."""
    now_iso = to_iso(utc_now())
    evidence_json = _json_dumps(discovery_evidence)
    with database.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT id FROM sources WHERE platform = 'rss' AND url = ?",
                (feed_url,),
            ).fetchone()
            if existing is not None:
                source_id = int(existing["id"])
                conn.execute(
                    """
                    UPDATE sources
                    SET name = ?,
                        site_url = COALESCE(?, site_url),
                        description = ?,
                        language = 'en',
                        license_id = ?,
                        rights_status = 'pending',
                        rights_verified_at = NULL,
                        rights_evidence_url = ?,
                        rights_notes = ?,
                        discovery_evidence_json = ?,
                        active = 1,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        name,
                        site_url,
                        description,
                        license_id,
                        evidence_url,
                        rights_notes,
                        evidence_json,
                        now_iso,
                        source_id,
                    ),
                )
            else:
                cursor = conn.execute(
                    """
                    INSERT INTO sources (
                        name, platform, url, site_url, external_id, description, language,
                        license_id, rights_status, rights_evidence_url, rights_notes,
                        discovery_evidence_json, active, created_at, updated_at
                    )
                    VALUES (?, 'rss', ?, ?, NULL, ?, 'en', ?, 'pending', ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        name,
                        feed_url,
                        site_url,
                        description,
                        license_id,
                        evidence_url,
                        rights_notes,
                        evidence_json,
                        now_iso,
                        now_iso,
                    ),
                )
                assert cursor.lastrowid is not None
                source_id = int(cursor.lastrowid)
                existing = None
            conn.execute("COMMIT")
            return SourceUpsert(source_id=source_id, created=existing is None)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


@dataclass(slots=True)
class EpisodeUpsert:
    podcast_id: int
    created: bool
    status: str


def upsert_episode(
    database: Database,
    *,
    source_id: int,
    episode: FeedEpisode,
    feed_url: str,
) -> EpisodeUpsert:
    """Insert or refresh a discovered episode, preserving downstream state."""
    now_iso = to_iso(utc_now())
    discovery_meta = {
        "feed_url": feed_url,
        "media_type": episode.media_type,
        "enclosure_length_bytes": episode.enclosure_length_bytes,
        "published_raw": episode.published_raw,
    }
    with database.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT id, status, metadata_json FROM podcasts "
                "WHERE source_id = ? AND external_id = ?",
                (source_id, episode.external_id),
            ).fetchone()
            if existing is not None:
                podcast_id = int(existing["id"])
                status = str(existing["status"])
                metadata = _load_json_object(existing["metadata_json"])
                metadata.update({"discovery": discovery_meta})
                conn.execute(
                    """
                    UPDATE podcasts
                    SET title = ?,
                        description = ?,
                        webpage_url = ?,
                        media_url = ?,
                        duration_ms = COALESCE(?, duration_ms),
                        published_at = ?,
                        thumbnail_url = COALESCE(?, thumbnail_url),
                        metadata_json = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        episode.title,
                        episode.description,
                        episode.webpage_url,
                        episode.media_url,
                        episode.duration_ms,
                        episode.published_at,
                        episode.thumbnail_url,
                        _json_dumps(metadata),
                        now_iso,
                        podcast_id,
                    ),
                )
                conn.execute("COMMIT")
                return EpisodeUpsert(podcast_id=podcast_id, created=False, status=status)

            metadata = {"discovery": discovery_meta}
            cursor = conn.execute(
                """
                INSERT INTO podcasts (
                    source_id, external_id, title, description, webpage_url,
                    media_url, duration_ms, published_at, thumbnail_url, language,
                    status, metadata_json, discovered_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'en', 'discovered', ?, ?, ?, ?)
                """,
                (
                    source_id,
                    episode.external_id,
                    episode.title,
                    episode.description,
                    episode.webpage_url,
                    episode.media_url,
                    episode.duration_ms,
                    episode.published_at,
                    episode.thumbnail_url,
                    _json_dumps(metadata),
                    now_iso,
                    now_iso,
                    now_iso,
                ),
            )
            assert cursor.lastrowid is not None
            podcast_id = int(cursor.lastrowid)
            conn.execute("COMMIT")
            return EpisodeUpsert(podcast_id=podcast_id, created=True, status="discovered")
        except sqlite3.IntegrityError:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
