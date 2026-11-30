"""cinemafan.org built-in slot (Spec 07)."""

from __future__ import annotations

import httpx
from bs4 import BeautifulSoup

from pan_cli.config import AppConfig
from pan_cli.core.normalizer import extract_links_and_passcodes
from pan_cli.slots.base import RawCandidate
from pan_cli.slots.sidhub import _BuiltinSiteSlot

_CLOUD_BLOCKS = ".Movie_Cloud, #Movie_Cloud, .All_Cloud, #All_Cloud"


class CinemafanSlot(_BuiltinSiteSlot):
    name = "cinemafan"
    tier = "primary"

    def __init__(
        self,
        config: AppConfig,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._configure(config, client, ("https://www.cinemafan.org",), 80)

    async def search(self, keyword: str, limit: int = 20) -> list[RawCandidate]:
        if limit <= 0 or not keyword.strip():
            return []
        found: list[RawCandidate] = []
        async with self._session() as client:
            url = httpx.URL(self._domains[0]).copy_merge_params({"s": keyword})
            search = await self._page(client, url)
            for detail_url, title in self._details(search, keyword):
                detail = await self._page(client, detail_url)
                soup = BeautifulSoup(detail.text, "html.parser")
                blocks = soup.select(_CLOUD_BLOCKS)
                payload = "\n".join(
                    str(block)
                    for block in blocks
                    if not any(parent in blocks for parent in block.parents)
                )
                found.extend(
                    extract_links_and_passcodes(
                        payload,
                        default_source=self.name,
                        default_title=title,
                        page_url=str(detail.url),
                    )
                )
                if len(found) >= limit:
                    break
        return found[:limit]
