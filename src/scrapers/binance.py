"""Binance product announcements.

Reads the public announcement list of one catalog and the detail of each
article. Catalog 49 is product and wallet news; contract listings are
filtered by title because they are not products.
"""

import asyncio
from datetime import datetime, timezone
from typing import List, Optional, Tuple

import httpx
from bs4 import BeautifulSoup

from ..models import BinanceConfig, ContentItem, SourceType
from .base import BaseScraper, FetchResult

LIST_URL = "https://www.binance.com/bapi/composite/v1/public/cms/article/catalog/list/query"
DETAIL_URL = "https://www.binance.com/bapi/composite/v1/public/cms/article/detail/query"
DETAIL_PAGE = "https://www.binance.com/en/support/announcement/detail/{code}"
# The same cap buzz keeps for an original, so one announcement cannot carry megabytes.
MAX_BODY_CHARS = 4000
DETAIL_PAUSE_SEC = 0.2
# The public API answers a browser's user agent; the default httpx one can be refused.
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/135.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


class BinanceAnnouncementScraper(BaseScraper):
    """Scraper for Binance announcements in one catalog."""

    def __init__(self, config: BinanceConfig, http_client: httpx.AsyncClient):
        """Initialize scraper.

        Args:
            config: Binance source configuration
            http_client: Shared async HTTP client
        """
        super().__init__(config.model_dump(), http_client)
        self.cfg = config
        self._excluded = [word.strip().lower() for word in config.exclude_words if word.strip()]

    async def fetch(self, since: datetime) -> FetchResult:
        result = FetchResult()
        if not self.cfg.enabled:
            return result

        try:
            articles = await self._list()
        except Exception as exc:
            result.fail("list", exc)
            return result

        for index, article in enumerate(articles[: self.cfg.max_items]):
            code = str(article.get("code") or "").strip()
            title = (article.get("title") or "").strip()
            if not code or not title:
                continue
            if any(word in title.lower() for word in self._excluded):
                continue
            if index:
                await asyncio.sleep(DETAIL_PAUSE_SEC)
            await result.collect(code, self._one(code, title, since))
        return result

    async def _list(self) -> List[dict]:
        response = await self.client.get(
            LIST_URL,
            params={
                "catalogId": self.cfg.catalog_id,
                "pageNo": 1,
                "pageSize": self.cfg.page_size,
            },
            headers=HEADERS,
        )
        response.raise_for_status()
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        articles = data.get("articles") if isinstance(data, dict) else None
        if not articles:
            raise ValueError("Binance returned no announcements")
        return [article for article in articles if isinstance(article, dict)]

    async def _one(self, code: str, title: str, since: datetime) -> List[ContentItem]:
        body, published = await self._detail(code)
        if published is None:
            raise ValueError(f"Binance announcement {code} has no usable publish date")
        if published < since:
            return []
        return [
            ContentItem(
                id=self._generate_id(SourceType.BINANCE.value, "announcement", code),
                source_type=SourceType.BINANCE,
                title=title,
                url=DETAIL_PAGE.format(code=code),
                content=body,
                published_at=published,
                profile=self.cfg.profile,
                metadata={
                    "feed_name": "币安公告",
                    "code": code,
                    "catalog_id": self.cfg.catalog_id,
                    "category": self.cfg.category,
                },
            )
        ]

    async def _detail(self, code: str) -> Tuple[str, Optional[datetime]]:
        """The article text and its publication time.

        An unreadable detail raises, so the announcement is reported as a
        failed one instead of disappearing.
        """
        response = await self.client.get(DETAIL_URL, params={"articleCode": code}, headers=HEADERS)
        response.raise_for_status()
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise ValueError(f"Binance detail for {code} has no data")

        body_html = data.get("body") or ""
        text = " ".join(BeautifulSoup(body_html, "html.parser").get_text(" ").split())
        published = self._publish_time(data.get("publishDate"))
        return text[:MAX_BODY_CHARS], published

    @staticmethod
    def _publish_time(stamp) -> Optional[datetime]:
        if not isinstance(stamp, (int, float)) or isinstance(stamp, bool):
            return None
        # The API sends milliseconds; anything smaller is not a plausible date.
        if stamp <= 10_000_000_000:
            return None
        try:
            return datetime.fromtimestamp(stamp / 1000, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
