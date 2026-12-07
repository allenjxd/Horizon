from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import httpx

from src.models import DefiLlamaConfig
from src.scrapers.defillama import DefiLlamaScraper


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _protocol(slug: str, listed: datetime, **extra) -> dict:
    row = {
        "slug": slug,
        "name": slug.title(),
        "tvl": 1234567,
        "change_7d": 3.14159,
        "category": "Dexes",
        "chains": ["Ethereum", "Base"],
        "symbol": "TKN",
        "listedAt": int(listed.timestamp()),
    }
    row.update(extra)
    return row


def _client(payload) -> AsyncMock:
    response = MagicMock()
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    client = AsyncMock()
    client.get.return_value = response
    return client


def test_parses_new_protocols_into_content_items() -> None:
    since = _now() - timedelta(hours=24)
    listed = since + timedelta(hours=3)
    client = _client([_protocol("acme", listed)])
    scraper = DefiLlamaScraper(DefiLlamaConfig(enabled=True, profile="product-signal", category="market"), client)

    items = asyncio.run(scraper.fetch(since)).items

    assert len(items) == 1
    item = items[0]
    assert item.id == "defillama:protocol:acme"
    assert item.source_type.value == "defillama"
    assert item.title == "Acme"
    assert str(item.url) == "https://defillama.com/protocol/acme"
    # The API sends whole seconds, so the time is exact to the second.
    assert item.published_at == listed.replace(microsecond=0)
    assert item.profile == "product-signal"
    assert item.metadata["feed_name"] == "DefiLlama"
    assert item.metadata["tvl"] == 1234567
    assert item.metadata["llama_category"] == "Dexes"
    assert item.metadata["category"] == "market"
    # The same one-line summary buzz builds: TVL rounded to thousands.
    assert item.content == "TVL 1235000 USD. 7d change 3.14%. Category Dexes. Chains Ethereum, Base."


def test_missing_numbers_are_said_so_rather_than_guessed() -> None:
    since = _now() - timedelta(hours=24)
    client = _client([_protocol("acme", since + timedelta(hours=1), tvl=None, change_7d=None, chains=[])])
    scraper = DefiLlamaScraper(DefiLlamaConfig(enabled=True), client)

    item = asyncio.run(scraper.fetch(since)).items[0]

    assert item.content == "TVL 未知 USD. 7d change 未知%. Category Dexes. Chains ."


def test_protocols_listed_before_the_window_are_dropped() -> None:
    since = _now() - timedelta(hours=24)
    client = _client(
        [
            _protocol("old", since - timedelta(days=3)),
            _protocol("new", since + timedelta(hours=3)),
            {"slug": "undated", "name": "Undated"},
        ]
    )
    scraper = DefiLlamaScraper(DefiLlamaConfig(enabled=True), client)

    items = asyncio.run(scraper.fetch(since)).items

    assert [item.title for item in items] == ["New"]


def test_the_newest_listings_come_first_and_the_list_is_capped() -> None:
    since = _now() - timedelta(hours=24)
    client = _client(
        [
            _protocol("second", since + timedelta(hours=1)),
            _protocol("third", since + timedelta(hours=2)),
            _protocol("first", since + timedelta(hours=3)),
        ]
    )
    scraper = DefiLlamaScraper(DefiLlamaConfig(enabled=True, max_items=2), client)

    items = asyncio.run(scraper.fetch(since)).items

    assert [item.title for item in items] == ["First", "Third"]


def test_a_failed_request_is_recorded() -> None:
    response = MagicMock()
    response.raise_for_status.side_effect = httpx.HTTPStatusError(
        "server error", request=MagicMock(), response=MagicMock(status_code=500)
    )
    client = AsyncMock()
    client.get.return_value = response
    scraper = DefiLlamaScraper(DefiLlamaConfig(enabled=True), client)

    result = asyncio.run(scraper.fetch(_now() - timedelta(hours=24)))

    assert result.items == []
    assert list(result.failures) == ["protocols"]


def test_a_response_that_is_not_a_list_is_recorded() -> None:
    scraper = DefiLlamaScraper(DefiLlamaConfig(enabled=True), _client({"error": "nope"}))

    result = asyncio.run(scraper.fetch(_now() - timedelta(hours=24)))

    assert result.items == []
    assert list(result.failures) == ["protocols"]


def test_disabled_config_returns_empty() -> None:
    client = _client([_protocol("acme", _now())])
    scraper = DefiLlamaScraper(DefiLlamaConfig(enabled=False), client)

    assert asyncio.run(scraper.fetch(_now() - timedelta(hours=24))).items == []
    client.get.assert_not_called()
