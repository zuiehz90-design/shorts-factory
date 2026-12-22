"""License registry and recognition helpers.

This module knows about licenses, never about specific shows. It maps explicit
Creative Commons / public-domain evidence to the normalized flags stored in the
``licenses`` table. Recognition is deterministic and errs on the restrictive
side when a snippet mentions several licenses.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, ConfigDict

LicenseType = Literal[
    "public_domain",
    "creative_commons",
    "explicit_permission",
    "standard_youtube",
    "other",
]


class LicenseDefinition(BaseModel):
    """Normalized license terms used by the database and the rights gate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: str
    name: str
    spdx_id: str
    license_type: LicenseType
    url: str | None
    commercial_use_allowed: bool
    derivatives_allowed: bool
    attribution_required: bool
    share_alike_required: bool


_CC_KIND_META: dict[str, tuple[str, str, bool, bool, bool, bool]] = {
    # kind: (display name, SPDX base, commercial, derivatives, attribution, share-alike)
    "by": ("Creative Commons Attribution", "CC-BY", True, True, True, False),
    "by-sa": ("Creative Commons Attribution-ShareAlike", "CC-BY-SA", True, True, True, True),
    "by-nd": ("Creative Commons Attribution-NoDerivatives", "CC-BY-ND", True, False, True, False),
    "by-nc": ("Creative Commons Attribution-NonCommercial", "CC-BY-NC", False, True, True, False),
    "by-nc-sa": (
        "Creative Commons Attribution-NonCommercial-ShareAlike",
        "CC-BY-NC-SA",
        False,
        True,
        True,
        True,
    ),
    "by-nc-nd": (
        "Creative Commons Attribution-NonCommercial-NoDerivatives",
        "CC-BY-NC-ND",
        False,
        False,
        True,
        False,
    ),
}

_CC_URL_RE = re.compile(
    r"creativecommons\.org/licenses/(?P<kind>by-nc-sa|by-nc-nd|by-sa|by-nd|by-nc|by)/"
    r"(?P<version>\d\.\d)",
    re.IGNORECASE,
)
_CC_CODE_RE = re.compile(
    r"\bcc-(?P<kind>by-nc-sa|by-nc-nd|by-sa|by-nd|by-nc|by)-(?P<version>\d\.\d)\b",
    re.IGNORECASE,
)
_CC0_URL_RE = re.compile(r"creativecommons\.org/publicdomain/zero/1\.0", re.IGNORECASE)
_PDM_URL_RE = re.compile(r"creativecommons\.org/publicdomain/mark/1\.0", re.IGNORECASE)
_CC0_CODE_RE = re.compile(r"\bcc0(?:[- ]?1\.0)?\b", re.IGNORECASE)
_PDM_CODE_RE = re.compile(r"\bpdm[- ]?1\.0\b", re.IGNORECASE)
_VERSION_RE = re.compile(r"\b([1-4]\.\d)\b")
_CC_BY_PHRASE_RE = re.compile(r"\bcc[\s-]?by\b", re.IGNORECASE)


def _cc_license(kind: str, version: str | None) -> LicenseDefinition:
    label, spdx_base, commercial, derivatives, attribution, share_alike = _CC_KIND_META[kind]
    if version:
        return LicenseDefinition(
            key=f"cc-{kind}-{version}",
            name=f"{label} {version} International",
            spdx_id=f"{spdx_base}-{version}",
            license_type="creative_commons",
            url=f"https://creativecommons.org/licenses/{kind}/{version}/",
            commercial_use_allowed=commercial,
            derivatives_allowed=derivatives,
            attribution_required=attribution,
            share_alike_required=share_alike,
        )
    return LicenseDefinition(
        key=f"cc-{kind}",
        name=f"{label} (unversioned)",
        spdx_id=f"LicenseRef-{spdx_base}",
        license_type="creative_commons",
        url=None,
        commercial_use_allowed=commercial,
        derivatives_allowed=derivatives,
        attribution_required=attribution,
        share_alike_required=share_alike,
    )


def cc0_license() -> LicenseDefinition:
    return LicenseDefinition(
        key="cc0-1.0",
        name="CC0 1.0 Universal",
        spdx_id="CC0-1.0",
        license_type="public_domain",
        url="https://creativecommons.org/publicdomain/zero/1.0/",
        commercial_use_allowed=True,
        derivatives_allowed=True,
        attribution_required=False,
        share_alike_required=False,
    )


def public_domain_mark_license() -> LicenseDefinition:
    return LicenseDefinition(
        key="pdm-1.0",
        name="Public Domain Mark 1.0",
        spdx_id="PDM-1.0",
        license_type="public_domain",
        url="https://creativecommons.org/publicdomain/mark/1.0/",
        commercial_use_allowed=True,
        derivatives_allowed=True,
        attribution_required=False,
        share_alike_required=False,
    )


def public_domain_license() -> LicenseDefinition:
    return LicenseDefinition(
        key="public-domain",
        name="Public Domain",
        spdx_id="LicenseRef-PublicDomain",
        license_type="public_domain",
        url=None,
        commercial_use_allowed=True,
        derivatives_allowed=True,
        attribution_required=False,
        share_alike_required=False,
    )


def match_license(text: str | None) -> LicenseDefinition | None:
    """Recognize a license from a URL, SPDX-style code or explicit name.

    Returns ``None`` when the text does not name a recognizable license. A bare
    mention of "Creative Commons" (without a license type) is not a license.
    """
    if not text:
        return None

    match = _CC_URL_RE.search(text) or _CC_CODE_RE.search(text)
    if match:
        return _cc_license(match.group("kind").lower(), match.group("version"))

    if _CC0_URL_RE.search(text) or _CC0_CODE_RE.search(text):
        return cc0_license()
    if _PDM_URL_RE.search(text) or _PDM_CODE_RE.search(text):
        return public_domain_mark_license()

    lower = re.sub(r"\s+", " ", text.lower())
    if "not in the public domain" in lower or "not public domain" in lower:
        public_domain_excluded = True
    else:
        public_domain_excluded = False

    if "public domain mark" in lower:
        return public_domain_mark_license()
    if "public domain dedication" in lower or "public domain zero" in lower:
        return cc0_license()

    has_cc_context = (
        "creative commons" in lower
        or bool(_CC_BY_PHRASE_RE.search(lower))
        or (
            "attribution" in lower
            and ("licen" in lower or "sharealike" in lower or "noderiv" in lower)
        )
    )
    if has_cc_context:
        non_commercial = bool(
            re.search(r"non[\s-]?commercial|\bby[\s-]?nc\b|\bnc\b", lower)
        )
        no_derivatives = bool(
            re.search(r"no[\s-]?deriv(?:ative)?s?|\bby[\s-]?nd\b|\bnd\b", lower)
        )
        share_alike = bool(
            re.search(r"share[\s-]?alike|\bby[\s-]?sa\b|\bsa\b", lower)
        )
        kind: str | None = None
        if non_commercial and share_alike:
            kind = "by-nc-sa"
        elif non_commercial and no_derivatives:
            kind = "by-nc-nd"
        elif non_commercial:
            kind = "by-nc"
        elif no_derivatives:
            kind = "by-nd"
        elif share_alike:
            kind = "by-sa"
        elif "creative commons attribution" in lower or _CC_BY_PHRASE_RE.search(lower):
            kind = "by"
        if kind:
            version_match = _VERSION_RE.search(text)
            return _cc_license(kind, version_match.group(1) if version_match else None)

    if "public domain" in lower and not public_domain_excluded:
        return public_domain_license()
    return None


def license_from_podcast_tag(
    identifier: str | None, url: str | None
) -> LicenseDefinition | None:
    """Parse a ``<podcast:license>`` tag (URL attribute plus identifier text)."""
    pieces = [piece.strip() for piece in (url, identifier) if piece and piece.strip()]
    if not pieces:
        return None
    return match_license(" ".join(pieces))


def most_restrictive(licenses: Iterable[LicenseDefinition]) -> LicenseDefinition:
    """Choose the most restrictive license when evidence conflicts.

    Conservative order: non-commercial over commercial, no-derivatives over
    derivatives, share-alike over permissive.
    """
    unique = {license_.key: license_ for license_ in licenses}
    if not unique:
        raise ValueError("At least one license is required.")
    return min(
        unique.values(),
        key=lambda item: (
            int(item.commercial_use_allowed),
            int(item.derivatives_allowed),
            int(not item.share_alike_required),
            item.key,
        ),
    )
