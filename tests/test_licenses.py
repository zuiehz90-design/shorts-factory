from __future__ import annotations

import pytest

from shorts_factory.licenses import (
    license_from_podcast_tag,
    match_license,
    most_restrictive,
)


@pytest.mark.parametrize(
    ("text", "expected_key", "commercial", "derivatives", "share_alike"),
    [
        (
            "https://creativecommons.org/licenses/by/4.0/",
            "cc-by-4.0",
            True,
            True,
            False,
        ),
        ("CC BY-SA 4.0", "cc-by-sa-4.0", True, True, True),
        ("CC-BY-NC-ND-4.0", "cc-by-nc-nd-4.0", False, False, False),
        (
            "Creative Commons Attribution 4.0 International License",
            "cc-by-4.0",
            True,
            True,
            False,
        ),
        (
            "Licensed under a Creative Commons Attribution-NonCommercial 4.0 International License",
            "cc-by-nc-4.0",
            False,
            True,
            False,
        ),
        (
            "Creative Commons Attribution-NoDerivatives 4.0 International License",
            "cc-by-nd-4.0",
            True,
            False,
            False,
        ),
        (
            "Creative Commons Attribution-NonCommercial-ShareAlike 4.0 International",
            "cc-by-nc-sa-4.0",
            False,
            True,
            True,
        ),
        (
            "This episode is released under CC0 1.0 Universal (Public Domain Dedication).",
            "cc0-1.0",
            True,
            True,
            False,
        ),
        ("Public Domain Mark 1.0", "pdm-1.0", True, True, False),
        ("This work is in the public domain.", "public-domain", True, True, False),
    ],
)
def test_match_license_recognizes_explicit_terms(
    text: str,
    expected_key: str,
    commercial: bool,
    derivatives: bool,
    share_alike: bool,
) -> None:
    definition = match_license(text)
    assert definition is not None
    assert definition.key == expected_key
    assert definition.commercial_use_allowed is commercial
    assert definition.derivatives_allowed is derivatives
    assert definition.share_alike_required is share_alike


@pytest.mark.parametrize(
    "text",
    [
        "All rights reserved.",
        "Some rights reserved. Creative Commons.",
        "This work is not in the public domain.",
        "Copyright 2026 Example Show",
        "",
        None,
    ],
)
def test_match_license_ignores_vague_or_negative_statements(text: str | None) -> None:
    assert match_license(text) is None


def test_license_from_podcast_tag_uses_url_and_identifier() -> None:
    definition = license_from_podcast_tag(
        "cc-by-4.0", "https://creativecommons.org/licenses/by/4.0/"
    )
    assert definition is not None
    assert definition.key == "cc-by-4.0"
    assert definition.commercial_use_allowed is True
    assert definition.derivatives_allowed is True
    assert license_from_podcast_tag(None, None) is None
    assert license_from_podcast_tag("custom license", "https://example.com/license") is None


def test_most_restrictive_prefers_noncommercial_then_noderiv_then_sharealike() -> None:
    by = match_license("CC BY 4.0")
    by_sa = match_license("CC BY-SA 4.0")
    by_nc = match_license("CC BY-NC 4.0")
    by_nd = match_license("CC BY-ND 4.0")
    by_nc_sa = match_license("CC BY-NC-SA 4.0")
    assert by is not None and by_sa is not None and by_nc is not None
    assert by_nd is not None and by_nc_sa is not None

    assert most_restrictive([by, by_sa]).key == "cc-by-sa-4.0"
    assert most_restrictive([by, by_nd]).key == "cc-by-nd-4.0"
    assert most_restrictive([by, by_nc]).key == "cc-by-nc-4.0"
    assert most_restrictive([by_nc, by_nc_sa]).key == "cc-by-nc-sa-4.0"
    with pytest.raises(ValueError):
        most_restrictive([])
