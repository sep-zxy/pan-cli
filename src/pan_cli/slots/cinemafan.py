"""cinemafan.org built-in slot (supports legacy Cloud blocks and facai88 shortlink redirects)."""

from __future__ import annotations

import asyncio
import re
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup

from pan_cli.config import AppConfig
from pan_cli.core.normalizer import extract_links_and_passcodes, normalize_share_url
from pan_cli.slots.base import RawCandidate
from pan_cli.slots.sidhub import _BuiltinSiteSlot

_CLOUD_BLOCKS = ".Movie_Cloud, #Movie_Cloud, .All_Cloud, #All_Cloud, article.post-content, #post"
_SHORTLINK_HOSTS = {"url.facai88.cn"}
_REDIRECTS = {301, 302, 303, 307, 308}
_PASSCODE_HINT = re.compile(r"(?:提取码|密码)[:：\s]*([a-zA-Z0-9]{4})")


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

    async def _resolve_shortlink(
        self,
        client: httpx.AsyncClient,
        short_url: str,
        title: str,
        page_url: str,
        passcode_hint: str | None,
    ) -> RawCandidate | None:
        current = short_url
        for _ in range(4):
            try:
                resp = await client.get(
                    current,
                    follow_redirects=False,
                    headers={"Referer": page_url},
                )
            except httpx.HTTPError:
                return None
            if resp.status_code not in _REDIRECTS:
                return None
            location = resp.headers.get("Location")
            if not location:
                return None
            target = str(httpx.URL(current).join(location))
            try:
                drive, _, canonical, code = normalize_share_url(target, passcode_hint)
            except ValueError:
                current = target
                continue
            return RawCandidate(
                source=self.name,
                source_title=title,
                share_url=canonical,
                passcode=code,
                drive_type=drive,
                page_url=page_url,
            )
        return None

    async def search(self, keyword: str, limit: int = 20) -> list[RawCandidate]:
        if limit <= 0 or not keyword.strip():
            return []
        found: list[RawCandidate] = []
        async with self._session() as client:
            url = httpx.URL(self._domains[0]).copy_merge_params({"s": keyword})
            search = await self._page(client, url)
            for detail_url, title in self._details(search, keyword):
                detail = await self._page(client, detail_url)
                page_url = str(detail.url)
                soup = BeautifulSoup(detail.text, "html.parser")
                blocks = soup.select(_CLOUD_BLOCKS)
                top_blocks = [
                    block
                    for block in blocks
                    if not any(parent in blocks for parent in block.parents)
                ]
                payload = "\n".join(str(block) for block in top_blocks)
                found.extend(
                    extract_links_and_passcodes(
                        payload,
                        default_source=self.name,
                        default_title=title,
                        page_url=page_url,
                    )
                )

                short_tasks = []
                seen_short: set[str] = set()
                for block in top_blocks:
                    block_text = block.get_text(" ", strip=True)
                    pwd_match = _PASSCODE_HINT.search(block_text)
                    pwd_hint = pwd_match[1] if pwd_match else None
                    for anchor in block.select("a[href]"):
                        href = anchor.get("href")
                        if not isinstance(href, str):
                            continue
                        host = (urlsplit(href).hostname or "").casefold()
                        if host in _SHORTLINK_HOSTS and href not in seen_short:
                            seen_short.add(href)
                            short_tasks.append(
                                self._resolve_shortlink(client, href, title, page_url, pwd_hint)
                            )
                if short_tasks:
                    resolved = await asyncio.gather(*short_tasks)
                    found.extend(item for item in resolved if item is not None)

                if len(found) >= limit:
                    break
        return found[:limit]
