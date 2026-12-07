"""New GitHub repositories found through the public search API.

``github.py`` follows chosen users and repositories. This one looks for
repositories created inside the collection window, which is what buzz's own
GitHub source collects.
"""

import asyncio
import os
from datetime import datetime, timezone
from typing import List, Optional
from urllib.parse import urlsplit

import httpx

from ..models import ContentItem, GitHubSearchConfig, SourceType
from .base import BaseScraper, FetchResult

# The unauthenticated search API allows ten requests a minute.
QUERY_PAUSE_SEC = 2.0


class GitHubSearchScraper(BaseScraper):
    """Scraper for repositories created since the window opened."""

    BASE_URL = "https://api.github.com/search/repositories"

    def __init__(self, config: GitHubSearchConfig, http_client: httpx.AsyncClient):
        """Initialize scraper.

        Args:
            config: GitHub search source configuration
            http_client: Shared async HTTP client
        """
        super().__init__(config.model_dump(), http_client)
        self.cfg = config
        self.token = os.getenv("GITHUB_TOKEN")

    def _headers(self) -> dict:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "Horizon-Aggregator",
        }
        if self.token:
            headers["Authorization"] = f"token {self.token}"
        return headers

    def _queries(self, since: datetime) -> List[str]:
        """One search query per rule; all of them look at repositories created since the window opened."""
        day = since.astimezone(timezone.utc).date().isoformat()
        queries = [f"stars:>{self.cfg.min_stars} created:>{day}"]
        queries.extend(
            f'"{keyword.strip()}" in:name,description created:>{day} stars:>{self.cfg.keyword_min_stars}'
            for keyword in self.cfg.keywords
            if keyword.strip()
        )
        queries.extend(
            f"topic:{topic} created:>{day} stars:>{stars}"
            for topic, stars in self.cfg.topics.items()
        )
        return queries

    async def fetch(self, since: datetime) -> FetchResult:
        result = FetchResult()
        if not self.cfg.enabled:
            return result

        queries = self._queries(since)
        for index, query in enumerate(queries):
            if index:
                await asyncio.sleep(QUERY_PAUSE_SEC)
            await result.collect(query, self._search(query, since))

        # A repository can match more than one query; keep the first copy.
        seen: set[str] = set()
        unique: List[ContentItem] = []
        for item in result.items:
            if item.id in seen:
                continue
            seen.add(item.id)
            unique.append(item)
        result.items = unique
        return result

    async def _search(self, query: str, since: datetime) -> List[ContentItem]:
        response = await self.client.get(
            self.BASE_URL,
            params={
                "q": query,
                "sort": "updated",
                "order": "desc",
                "per_page": self.cfg.per_query,
            },
            headers=self._headers(),
        )
        response.raise_for_status()
        payload = response.json()
        rows = payload.get("items") if isinstance(payload, dict) else None
        items = []
        for repo in rows or []:
            if not isinstance(repo, dict):
                continue
            item = self._to_item(repo, since)
            if item is not None:
                items.append(item)
        return items

    def _to_item(self, repo: dict, since: datetime) -> Optional[ContentItem]:
        full_name = (repo.get("full_name") or "").strip()
        created = self._parse_time(repo.get("created_at"))
        if not full_name or created is None or created < since:
            return None

        description = (repo.get("description") or "").strip()
        stars = self._int(repo.get("stargazers_count"))
        homepage = (repo.get("homepage") or "").strip()
        html_url = repo.get("html_url") or f"https://github.com/{full_name}"
        language = repo.get("language") or ""
        topics = [str(topic) for topic in (repo.get("topics") or [])]
        owner = repo.get("owner") or {}
        author = owner.get("login") if isinstance(owner, dict) else None
        if not author and "/" in full_name:
            author = full_name.split("/")[0]

        lines = [f"GitHub repository: {full_name}", f"Stars: {stars}"]
        if language:
            lines.append(f"Language: {language}")
        if topics:
            lines.append(f"Topics: {', '.join(topics)}")
        if description:
            lines.append("")
            lines.append(description)

        return ContentItem(
            id=self._generate_id(SourceType.GITHUB.value, "repo", full_name),
            source_type=SourceType.GITHUB,
            title=full_name,
            url=homepage if self._usable(homepage) else html_url,
            content="\n".join(lines),
            author=author,
            published_at=created,
            profile=self.cfg.profile,
            metadata={
                "feed_name": "GitHub 新仓库",
                "repo": full_name,
                "stars": stars,
                "language": language,
                "topics": topics,
                "homepage": homepage,
                "category": self.cfg.category,
            },
        )

    @staticmethod
    def _usable(url: str) -> bool:
        """A project homepage is only usable when it is a real http(s) address."""
        if not url:
            return False
        parts = urlsplit(url)
        return parts.scheme in {"http", "https"} and bool(parts.netloc)

    @staticmethod
    def _parse_time(value) -> Optional[datetime]:
        if not isinstance(value, str) or not value.strip():
            return None
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _int(value) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0
