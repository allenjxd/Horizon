from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from src.models import Config, GitHubSearchConfig
from src.scrapers.github_search import GitHubSearchScraper


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _repo(full_name: str, created: datetime, **extra) -> dict:
    repo = {
        "full_name": full_name,
        "description": "A thing that does something",
        "stargazers_count": 42,
        "homepage": "",
        "html_url": f"https://github.com/{full_name}",
        "language": "Python",
        "topics": ["cli"],
        "created_at": created.isoformat().replace("+00:00", "Z"),
        "owner": {"login": full_name.split("/")[0]},
    }
    repo.update(extra)
    return repo


def _client(payload) -> AsyncMock:
    response = MagicMock()
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    client = AsyncMock()
    client.get.return_value = response
    return client


def _config(**extra) -> GitHubSearchConfig:
    # One query only, so the pause between queries never runs in a test.
    return GitHubSearchConfig(enabled=True, topics={}, **extra)


def test_parses_repositories_into_content_items() -> None:
    since = _now() - timedelta(hours=24)
    client = _client({"items": [_repo("a/b", since + timedelta(hours=1), homepage="https://b.example")]})
    scraper = GitHubSearchScraper(_config(profile="product-signal", category="product"), client)

    items = asyncio.run(scraper.fetch(since)).items

    assert len(items) == 1
    item = items[0]
    assert item.id == "github:repo:a/b"
    assert item.source_type.value == "github"
    assert item.title == "a/b"
    assert str(item.url) == "https://b.example/"
    assert item.author == "a"
    assert item.published_at == since + timedelta(hours=1)
    assert item.profile == "product-signal"
    assert item.metadata["feed_name"] == "GitHub 新仓库"
    assert item.metadata["stars"] == 42
    assert item.metadata["category"] == "product"
    assert "A thing that does something" in item.content


def test_a_repository_without_a_usable_homepage_links_to_github() -> None:
    since = _now() - timedelta(hours=24)
    client = _client({"items": [_repo("a/b", since + timedelta(hours=1), homepage="not a url")]})
    scraper = GitHubSearchScraper(_config(), client)

    items = asyncio.run(scraper.fetch(since)).items

    assert str(items[0].url) == "https://github.com/a/b"


def test_repositories_created_before_the_window_are_dropped() -> None:
    since = _now() - timedelta(hours=24)
    client = _client(
        {
            "items": [
                _repo("old/one", since - timedelta(hours=2)),
                _repo("new/one", since + timedelta(hours=2)),
            ]
        }
    )
    scraper = GitHubSearchScraper(_config(), client)

    items = asyncio.run(scraper.fetch(since)).items

    assert [item.title for item in items] == ["new/one"]


def test_every_query_looks_at_repositories_created_since_the_window() -> None:
    since = _now() - timedelta(hours=24)
    client = _client({"items": []})
    scraper = GitHubSearchScraper(
        GitHubSearchConfig(
            enabled=True,
            min_stars=20,
            keyword_min_stars=10,
            keywords=["agent"],
            topics={"saas": 5},
        ),
        client,
    )

    asyncio.run(scraper.fetch(since))

    queries = [call.kwargs["params"]["q"] for call in client.get.call_args_list]
    day = since.date().isoformat()
    assert queries == [
        f"stars:>20 created:>{day}",
        f'"agent" in:name,description created:>{day} stars:>10',
        f"topic:saas created:>{day} stars:>5",
    ]


def test_a_repository_matching_two_queries_is_kept_once(monkeypatch) -> None:
    monkeypatch.setattr("src.scrapers.github_search.asyncio.sleep", AsyncMock())
    since = _now() - timedelta(hours=24)
    repo = _repo("a/b", since + timedelta(hours=1))
    client = _client({"items": [repo]})
    scraper = GitHubSearchScraper(GitHubSearchConfig(enabled=True, topics={"saas": 5, "cli": 8}), client)

    items = asyncio.run(scraper.fetch(since)).items

    assert len(items) == 1


def test_a_refused_query_is_recorded_and_the_others_still_run(monkeypatch) -> None:
    monkeypatch.setattr("src.scrapers.github_search.asyncio.sleep", AsyncMock())
    since = _now() - timedelta(hours=24)
    refused = MagicMock()
    refused.raise_for_status.side_effect = httpx.HTTPStatusError(
        "rate limited", request=MagicMock(), response=MagicMock(status_code=403)
    )
    ok = MagicMock()
    ok.json.return_value = {"items": [_repo("a/b", since + timedelta(hours=1))]}
    ok.raise_for_status.return_value = None
    client = AsyncMock()
    client.get.side_effect = [refused, ok]
    scraper = GitHubSearchScraper(GitHubSearchConfig(enabled=True, topics={"saas": 5}), client)

    result = asyncio.run(scraper.fetch(since))

    assert [item.title for item in result.items] == ["a/b"]
    # The refused query is the general one; the topic query still ran.
    assert list(result.failures) == [f"stars:>20 created:>{since.date().isoformat()}"]
    assert "HTTPStatusError" in next(iter(result.failures.values()))


def test_disabled_config_returns_empty() -> None:
    client = _client({"items": [_repo("a/b", _now())]})
    scraper = GitHubSearchScraper(GitHubSearchConfig(enabled=False), client)

    assert asyncio.run(scraper.fetch(_now() - timedelta(hours=24))).items == []
    client.get.assert_not_called()


def test_a_configuration_without_the_new_sources_still_loads() -> None:
    path = Path(__file__).resolve().parents[1] / "data" / "config.example.json"
    config = Config.model_validate(json.loads(path.read_text(encoding="utf-8")))

    assert config.sources.github_search.enabled is False
    assert config.sources.binance.enabled is False
    assert config.sources.defillama.enabled is False
