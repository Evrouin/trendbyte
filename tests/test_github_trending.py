"""Tests for the GitHub Trending HTML collector."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.analysis.scorer import STAR_NORMALIZERS
from src.collectors.github_trending_collector import (
    GithubTrendingCollector,
    _parse_count,
    parse_trending,
)

FIXTURE = Path(__file__).parent / "fixtures" / "github_trending.html"


@pytest.fixture
def html_text() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def _response(text: str, status: int = 200) -> MagicMock:
    resp = MagicMock(status_code=status, text=text)
    resp.raise_for_status.side_effect = None
    return resp


def test_parse_trending_extracts_repos(html_text: str) -> None:
    repos = parse_trending(html_text)
    assert [r.full_name for r in repos] == [
        "google/GNM",
        "Leonxlnx/cinetic",
        "sickn33/agentic-awesome-skills",
        "HiveForensics-AI/knolo-core",
        "mattpocock/skills",
        "acme/fast-engine",
        "acme/no-lang",
    ]
    first = repos[0]
    assert first.language == "Python"
    assert first.stars == 3585
    assert first.stars_today == 1241
    assert first.description.startswith("An open ecosystem of parametric human models")
    assert first.url == "https://github.com/google/GNM"
    assert [r.language for r in repos] == [
        "Python",
        "TypeScript",
        "Python",
        "JavaScript",
        "Shell",
        "C++",
        "",
    ]
    assert repos[2].stars == 52445


def test_parse_handles_entities_and_missing_fields(html_text: str) -> None:
    repos = {r.full_name: r for r in parse_trending(html_text)}
    assert repos["acme/fast-engine"].description == "A C++ engine for R&D things"
    no_lang = repos["acme/no-lang"]
    assert no_lang.description == ""
    assert no_lang.stars_today == 1200


def test_parse_count() -> None:
    assert _parse_count("1,241") == 1241
    assert _parse_count("1.2k") == 1200
    assert _parse_count("") == 0


def test_source_name_and_scorer_multiplier() -> None:
    assert GithubTrendingCollector().source_name == "github_trending"
    assert STAR_NORMALIZERS["github_trending"] == STAR_NORMALIZERS["github"]


def test_collect_maps_repos_to_mentions(html_text: str) -> None:
    with patch(
        "src.collectors.github_trending_collector.requests.get",
        return_value=_response(html_text),
    ) as get:
        mentions = GithubTrendingCollector().collect()
    assert get.call_args.args[0] == "https://github.com/trending"
    assert mentions, "expected mentions"
    assert {m.source for m in mentions} == {"github_trending"}
    first = mentions[0]
    assert first.name == "Python"
    assert first.score == 1241.0
    assert first.stars == 3585
    assert first.url == "https://github.com/google/GNM"
    assert not first.description.startswith("Trending in")
    cpp = next(m for m in mentions if m.name == "C++")
    assert cpp.description == "A C++ engine for R&D things"
    # repos without a language are skipped
    assert all("no-lang" not in m.url for m in mentions)


def test_collect_raises_when_markup_has_no_repos() -> None:
    with (
        patch(
            "src.collectors.github_trending_collector.requests.get",
            return_value=_response("<html></html>"),
        ),
        patch("src.utils.time.sleep"),
        pytest.raises(ValueError),
    ):
        GithubTrendingCollector().collect()


def test_collect_propagates_http_errors() -> None:
    import requests

    resp = MagicMock(status_code=503, text="")
    resp.raise_for_status.side_effect = requests.HTTPError("503")
    with (
        patch("src.collectors.github_trending_collector.requests.get", return_value=resp) as get,
        patch("src.utils.time.sleep"),
        pytest.raises(requests.HTTPError),
    ):
        GithubTrendingCollector().collect()
    assert get.call_count == 3
