"""Tests for new collectors."""

from unittest.mock import MagicMock, patch

from src.collectors.github_trending_collector import GithubTrendingCollector
from src.collectors.mastodon_collector import MastodonCollector
from src.collectors.stackoverflow_collector import StackOverflowCollector


def test_stackoverflow_source_name():
    assert StackOverflowCollector().source_name == "stackoverflow"


def test_mastodon_source_name():
    assert MastodonCollector().source_name == "mastodon"


def test_github_trending_source_name():
    assert GithubTrendingCollector().source_name == "github_trending"


@patch("src.collectors.stackoverflow_collector.requests.get")
def test_stackoverflow_parses_response(mock_get: MagicMock):
    mock_get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "items": [
                {
                    "tags": ["python", "pandas"],
                    "title": "How to merge dataframes",
                    "link": "https://stackoverflow.com/q/123",
                    "score": 5,
                    "view_count": 1000,
                },
                {
                    "tags": ["cooking", "food"],
                    "title": "Best recipe",
                    "link": "https://stackoverflow.com/q/456",
                    "score": 2,
                    "view_count": 500,
                },
            ]
        },
    )
    mentions = StackOverflowCollector().collect()
    assert len(mentions) == 1
    assert mentions[0].name == "Python"
    assert mentions[0].source == "stackoverflow"


@patch("src.collectors.mastodon_collector.requests.get")
def test_mastodon_handles_empty(mock_get: MagicMock):
    mock_get.return_value = MagicMock(status_code=200, json=lambda: [])
    mentions = MastodonCollector().collect()
    assert mentions == []


def test_mastodon_fetches_instances_concurrently_in_order():
    import threading
    from unittest.mock import MagicMock, patch

    from src.collectors import mastodon_collector as mc

    # Every fetch waits until all instances are in flight at once. A serial fetch can never
    # release the barrier (it times out and the test fails), so no wall-clock limit is needed.
    barrier = threading.Barrier(len(mc.INSTANCES), timeout=10)

    def fake_get(url, **kwargs):
        barrier.wait()
        resp = MagicMock()
        resp.status_code = 200
        host = url.split("/")[2]
        resp.json.return_value = [
            {"content": "<p>Loving Python</p>", "url": f"https://{host}/1", "tags": []}
        ]
        return resp

    with patch.object(mc.requests, "get", side_effect=fake_get) as get:
        mentions = MastodonCollector().collect()
    assert [m.url.split("/")[2] for m in mentions] == [i.split("/")[2] for i in mc.INSTANCES]
    assert all(c.kwargs["timeout"] == mc.REQUEST_TIMEOUT for c in get.call_args_list)
