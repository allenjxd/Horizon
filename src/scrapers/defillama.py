"""Newly listed DefiLlama protocols.

The protocol list carries the day each protocol was listed; only the ones
listed inside the collection window are new.
"""

from datetime import datetime, timezone
from typing import List, Optional

import httpx

from ..models import ContentItem, DefiLlamaConfig, SourceType
from .base import BaseScraper, FetchResult


class DefiLlamaScraper(BaseScraper):
    """Scraper for protocols DefiLlama listed inside the window."""

    BASE_URL = "https://api.llama.fi/protocols"

    def __init__(self, config: DefiLlamaConfig, http_client: httpx.AsyncClient):
        """Initialize scraper.

        Args:
            config: DefiLlama source configuration
            http_client: Shared async HTTP client
        """
        super().__init__(config.model_dump(), http_client)
        self.cfg = config

    async def fetch(self, since: datetime) -> FetchResult:
        result = FetchResult()
        if not self.cfg.enabled:
            return result
        await result.collect("protocols", self._fetch(since))
        return result

    async def _fetch(self, since: datetime) -> List[ContentItem]:
        response = await self.client.get(self.BASE_URL)
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list):
            raise ValueError("DefiLlama did not return a protocol list")

        fresh = []
        for row in rows:
            if not isinstance(row, dict) or not row.get("slug"):
                continue
            born = self._listed_at(row.get("listedAt"))
            if born is None or born < since:
                continue
            fresh.append((born, row))
        fresh.sort(key=lambda pair: pair[0], reverse=True)

        items = []
        for born, row in fresh[: self.cfg.max_items]:
            item = self._to_item(row, born)
            if item is not None:
                items.append(item)
        return items

    def _to_item(self, row: dict, born: datetime) -> Optional[ContentItem]:
        slug = str(row.get("slug") or "").strip()
        if not slug:
            return None
        name = (row.get("name") or slug).strip()
        tvl = self._number(row.get("tvl"))
        change = self._number(row.get("change_7d"))
        category = row.get("category") or ""
        chains = ", ".join(str(chain) for chain in (row.get("chains") or []))
        symbol = (row.get("symbol") or "").strip()

        rough_tvl = int(tvl) if tvl is not None else None
        if rough_tvl is not None and rough_tvl >= 1000:
            rough_tvl = int(round(rough_tvl / 1000.0) * 1000)
        change_text = "未知" if change is None else f"{round(change, 2)}"
        body = (
            f"TVL {rough_tvl if rough_tvl is not None else '未知'} USD. "
            f"7d change {change_text}%. Category {category}. Chains {chains}."
        )

        return ContentItem(
            id=self._generate_id(SourceType.DEFILLAMA.value, "protocol", slug),
            source_type=SourceType.DEFILLAMA,
            title=name,
            url=f"https://defillama.com/protocol/{slug}",
            content=body,
            published_at=born,
            profile=self.cfg.profile,
            metadata={
                "feed_name": "DefiLlama",
                "slug": slug,
                "url": (row.get("url") or "").strip(),
                "tvl": tvl,
                "change_7d": change,
                "llama_category": category,
                "chains": chains,
                "symbol": symbol,
                "category": self.cfg.category,
            },
        )

    @staticmethod
    def _listed_at(value) -> Optional[datetime]:
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return None
        try:
            return datetime.fromtimestamp(int(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    @staticmethod
    def _number(value) -> Optional[float]:
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return None
        return float(value)
