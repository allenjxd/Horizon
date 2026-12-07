from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from src.models import BinanceConfig
from src.scrapers.binance import BinanceAnnouncementScraper


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def _article(code: str, title: str) -> dict:
    return {"code": code, "title": title}


def _client(articles: list[dict], details: dict[str, dict]) -> AsyncMock:
    listing = MagicMock()
    listing.json.return_value = {"data": {"articles": articles}}
    listing.raise_for_status.return_value = None

    def detail_for(params):
        code = params["articleCode"]
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"data": details[code]}
        return response

    client = AsyncMock()
    client.get.side_effect = lambda url, **kwargs: (
        listing if "catalog/list" in url else detail_for(kwargs["params"])
    )
    return client


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr("src.scrapers.binance.asyncio.sleep", AsyncMock())


def test_parses_announcements_into_content_items() -> None:
    since = _now() - timedelta(hours=24)
    published = since + timedelta(hours=2)
    client = _client(
        [_article("abc", "币安钱包上线新功能")],
        {"abc": {"body": "<p>正文在这里。</p><p>第二段。</p>", "publishDate": _ms(published)}},
    )
    scraper = BinanceAnnouncementScraper(BinanceConfig(enabled=True, profile="product-signal"), client)

    items = asyncio.run(scraper.fetch(since)).items

    assert len(items) == 1
    item = items[0]
    assert item.id == "binance:announcement:abc"
    assert item.source_type.value == "binance"
    assert item.title == "币安钱包上线新功能"
    assert str(item.url) == "https://www.binance.com/en/support/announcement/detail/abc"
    # The API sends milliseconds, so the time is exact to the millisecond.
    assert item.published_at == datetime.fromtimestamp(_ms(published) / 1000, tz=timezone.utc)
    assert item.profile == "product-signal"
    assert item.metadata["feed_name"] == "币安公告"
    assert item.metadata["catalog_id"] == 49
    assert item.content == "正文在这里。 第二段。"


def test_contract_listings_are_dropped_by_title() -> None:
    since = _now() - timedelta(hours=24)
    published = since + timedelta(hours=2)
    client = _client(
        [
            _article("fut", "Binance Futures Will List XYZ Perpetual"),
            _article("spot", "Binance Will List XYZ"),
        ],
        {
            "fut": {"body": "x", "publishDate": _ms(published)},
            "spot": {"body": "x", "publishDate": _ms(published)},
        },
    )
    scraper = BinanceAnnouncementScraper(BinanceConfig(enabled=True), client)

    items = asyncio.run(scraper.fetch(since)).items

    assert [item.title for item in items] == ["Binance Will List XYZ"]


def test_announcements_published_before_the_window_are_dropped() -> None:
    since = _now() - timedelta(hours=24)
    client = _client(
        [_article("old", "旧公告"), _article("new", "新公告")],
        {
            "old": {"body": "x", "publishDate": _ms(since - timedelta(hours=3))},
            "new": {"body": "x", "publishDate": _ms(since + timedelta(hours=3))},
        },
    )
    scraper = BinanceAnnouncementScraper(BinanceConfig(enabled=True), client)

    items = asyncio.run(scraper.fetch(since)).items

    assert [item.title for item in items] == ["新公告"]


def test_a_failed_detail_is_recorded_and_the_others_still_run() -> None:
    since = _now() - timedelta(hours=24)
    published = since + timedelta(hours=2)
    listing = MagicMock()
    listing.json.return_value = {"data": {"articles": [_article("bad", "坏的"), _article("good", "好的")]}}
    listing.raise_for_status.return_value = None
    bad = MagicMock()
    bad.raise_for_status.side_effect = httpx.HTTPStatusError(
        "server error", request=MagicMock(), response=MagicMock(status_code=500)
    )
    good = MagicMock()
    good.raise_for_status.return_value = None
    good.json.return_value = {"data": {"body": "x", "publishDate": _ms(published)}}
    client = AsyncMock()
    client.get.side_effect = lambda url, **kwargs: (
        listing if "catalog/list" in url else (bad if kwargs["params"]["articleCode"] == "bad" else good)
    )
    scraper = BinanceAnnouncementScraper(BinanceConfig(enabled=True), client)

    result = asyncio.run(scraper.fetch(since))

    assert [item.title for item in result.items] == ["好的"]
    assert list(result.failures) == ["bad"]


def test_a_listing_without_announcements_is_a_failure() -> None:
    listing = MagicMock()
    listing.json.return_value = {"data": {"articles": []}}
    listing.raise_for_status.return_value = None
    client = AsyncMock()
    client.get.return_value = listing
    scraper = BinanceAnnouncementScraper(BinanceConfig(enabled=True), client)

    result = asyncio.run(scraper.fetch(_now() - timedelta(hours=24)))

    assert result.items == []
    assert list(result.failures) == ["list"]


def test_disabled_config_returns_empty() -> None:
    client = AsyncMock()
    scraper = BinanceAnnouncementScraper(BinanceConfig(enabled=False), client)

    assert asyncio.run(scraper.fetch(_now() - timedelta(hours=24))).items == []
    client.get.assert_not_called()
