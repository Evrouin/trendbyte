"""Tests for name/description cleanup shared by all collectors."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from src.collectors import clean_name, clean_text, make_mention
from src.collectors.stackoverflow_collector import StackOverflowCollector


def test_entities_are_unescaped() -> None:
    assert clean_name("C&#43;&#43;") == "C++"
    assert clean_name("AT&amp;T") is None  # '&' survives unescape, so it is rejected


def test_name_with_html_fragment_is_rejected() -> None:
    assert clean_name('inline"&gt;RE') is None
    assert clean_name("<b>Rust</b>") == "Rust"
    assert clean_name("Rust<span") == "Rust"
    assert clean_name("") is None
    assert clean_name(None) is None


def test_clean_text_strips_tags_and_collapses_whitespace() -> None:
    assert clean_text("<p>Hello&nbsp;<a href='x'>world</a></p>\n  ok") == "Hello world ok"


def test_make_mention_rejects_bad_name_and_clamps_negatives() -> None:
    assert make_mention(source="s", name='x"&gt;y', url="u", description="d") is None
    m = make_mention(
        source="s", name="C&#43;&#43;", url="u", description="a &amp; b", stars=-5, score=-2.0
    )
    assert m is not None
    assert m.name == "C++"
    assert m.description == "a & b"
    assert m.stars == 0
    assert m.score == 0.0


def test_stackoverflow_negative_scores_clamped() -> None:
    payload = {
        "items": [
            {
                "tags": ["python"],
                "link": "https://stackoverflow.com/q/1",
                "title": "Why &lt;b&gt; fails?",
                "score": -7,
                "view_count": 1000,
            }
        ]
    }
    resp = MagicMock(status_code=200)
    resp.json.return_value = payload
    with patch("src.collectors.stackoverflow_collector.requests.get", return_value=resp):
        mentions = StackOverflowCollector().collect()
    assert len(mentions) == 1
    assert mentions[0].stars == 0
    assert mentions[0].score >= 0
    assert "<" not in mentions[0].description


@pytest.mark.parametrize("bad", ["a>b", "a&b", 'a"b'])
def test_bad_chars_rejected(bad: str) -> None:
    assert clean_name(bad) is None
