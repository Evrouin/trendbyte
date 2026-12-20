"""Tests for categorizer and rising stars."""

from src.analysis.rising_stars import RisingStarDetector
from src.categorization.categorizer import Categorizer
from src.models import Mention


class _FakeConn:
    """Returns joined category/keyword rows, like the real query for approved keywords."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    def execute(self, sql: str, params: tuple = ()) -> "_FakeConn":
        self.queries.append(sql)
        return self

    def commit(self) -> None:
        pass

    def fetchall(self) -> list[dict[str, str | None]]:
        return [
            {"category": "ai", "keyword": "pytorch"},
            {"category": "web", "keyword": "react"},
            {"category": "devops", "keyword": "docker"},
            {"category": "security", "keyword": None},
        ]


def test_categorize_known_tech() -> None:
    cat = Categorizer(_FakeConn())
    assert cat.categorize("pytorch") == ["ai"]
    assert cat.categorize(" React ") == ["web"]
    assert cat.categorize("docker") == ["devops"]


def test_categorize_unknown_is_other() -> None:
    assert Categorizer(_FakeConn()).categorize("somenewthing") == ["other"]
    assert Categorizer().categorize("pytorch") == ["other"]


def test_categorizer_reads_only_approved_keywords() -> None:
    conn = _FakeConn()
    Categorizer(conn).categorize("react")
    assert "ck.status = 'approved'" in conn.queries[0]


def test_add_keyword_is_not_approved() -> None:
    conn = _FakeConn()
    Categorizer(conn).add_keyword("ai", "Foo")
    assert "'legacy'" in conn.queries[0]


def test_rising_star_new_multi_source() -> None:
    detector = RisingStarDetector(min_confidence=0.3)
    previous: list[Mention] = []
    current = [
        Mention(source="github", name="Bun", url="http://x", description=""),
        Mention(source="hackernews", name="Bun", url="http://x", description=""),
        Mention(source="devto", name="Bun", url="http://x", description=""),
    ]
    stars = detector.detect(current, previous)
    assert len(stars) == 1
    assert stars[0].name == "Bun"
    assert stars[0].confidence >= 0.5


def test_rising_star_ignores_low_signal() -> None:
    detector = RisingStarDetector(min_confidence=0.5)
    previous: list[Mention] = []
    current = [
        Mention(source="github", name="Meh", url="", description=""),
    ]
    stars = detector.detect(current, previous)
    assert len(stars) == 0
