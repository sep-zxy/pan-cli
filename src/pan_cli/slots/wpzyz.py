"""wpzyz.top built-in slot (Spec 07)."""

from __future__ import annotations

import re

import httpx
from bs4 import BeautifulSoup

from pan_cli.config import AppConfig
from pan_cli.core.normalizer import extract_links_and_passcodes
from pan_cli.slots.base import RawCandidate
from pan_cli.slots.sidhub import _BuiltinSiteSlot

_ENTRIES = "article, .search-result, .result-item, .search-item, .post-item, .entry, .list-item"
_TITLE = "h1, h2, h3, h4, .entry-title, .post-title, .item-title, .title"
_EXCLUDED = re.compile(
    r"已失效|(?<!未)失效|置顶推广|广告|(?:^|[\s_-])(?:ad|invalid)(?:$|[\s_-])", re.I
)


class WpzyzSlot(_BuiltinSiteSlot):
    name = "wpzyz"
    tier = "primary"

    def __init__(
        self,
        config: AppConfig,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._configure(config, client, ("https://www.wpzyz.top",), 85)

    async def search(self, keyword: str, limit: int = 20) -> list[RawCandidate]:
        if limit <= 0 or not keyword.strip():
            return []
        async with self._session() as client:
            url = httpx.URL(self._domains[0]).copy_merge_params({"s": keyword})
            response = await self._page(client, url)
        soup = BeautifulSoup(response.text, "html.parser")
        found: list[RawCandidate] = []
        for item in soup.select(_ENTRIES) or soup.select("li"):
            if item.select_one(_ENTRIES) is not None:
                continue
            status = " ".join(
                [
                    item.get_text(" ", strip=True),
                    *item.get("class", []),
                    str(item.get("data-status", "")),
                ]
            )
            if _EXCLUDED.search(status):
                continue
            heading = item.select_one(_TITLE)
            title = heading.get_text(" ", strip=True) if heading is not None else keyword
            found.extend(
                extract_links_and_passcodes(
                    str(item),
                    default_source=self.name,
                    default_title=title or keyword,
                    page_url=str(response.url),
                )
            )
            if len(found) >= limit:
                break
        return found[:limit]
