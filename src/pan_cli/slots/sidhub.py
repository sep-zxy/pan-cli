"""SeedHub built-in slot with domain probing and bounded redirect resolution (Spec 07)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from bs4 import BeautifulSoup, Tag

from pan_cli.config import AppConfig
from pan_cli.core.normalizer import extract_links_and_passcodes
from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.slots.base import RawCandidate, SearchSlot

_REDIRECTS = {301, 302, 303, 307, 308}
_TARGET_DRIVES = {"pan.baidu.com", "pan.quark.cn"}
_NON_TARGET_DRIVE = re.compile(r"磁力|迅雷|阿里|UC网盘|\bUC\b|\b115\b|\bPikPak\b", re.I)
_INTERMEDIATE = re.compile(
    r"(?:^|/)(?:go(?:to)?|redirect|jump|link|out|open|download|cloud|resource|share|pan|url|r|d)(?:[/?_.-]|$)",
    re.I,
)
_QUALITY_HINTS = (
    (re.compile(r"2160p|\b4k\b|remux|原盘|蓝光", re.I), 12),
    (re.compile(r"hdr|\bdv\b|杜比|高码|帧享", re.I), 6),
    (re.compile(r"1080p", re.I), 4),
    (re.compile(r"\b(?:cam|hdts|tc|ts)\b|枪版|抢先版", re.I), -30),
)
_DETAIL_SELECTORS = (
    "h1 a[href], h2 a[href], h3 a[href], article > a[href], .detail-link, .movie-item a[href], "
    ".search-result a[href], .result-item a[href], .movie-title a[href], .post-title a[href], "
    "a[href^='/movie/'], a[href^='/detail/'], a[href^='/film/'], a[href^='/subject/'], "
    "a[href^='/post/'], a[href^='/video/'], a[href^='/v/']"
)


def _url(base: str, href: object) -> httpx.URL | None:
    if not isinstance(href, str) or not href.strip() or "\\" in href:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in href):
        return None
    try:
        url = httpx.URL(base).join(href.strip())
    except httpx.InvalidURL:
        return None
    if url.scheme in {"https", "http"} and url.host and not url.userinfo:
        return url.copy_with(fragment=None)
    return None


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    return url.scheme, url.host, url.port


def _title(anchor: Tag) -> str:
    for value in (anchor.get("title"), anchor.get_text(" ", strip=True)):
        if isinstance(value, str) and value.strip():
            return value.strip()
    image = anchor.find("img", alt=True)
    return str(image.get("alt", "")).strip() if isinstance(image, Tag) else ""


def _matches(title: str, keyword: str) -> bool:
    folded_title = re.sub(r"[\W_]", "", title.casefold())
    return all(re.sub(r"[\W_]", "", word) in folded_title for word in keyword.casefold().split())


class _BuiltinSiteSlot(SearchSlot):
    """HTTP client lifecycle and same-origin navigation for built-in slots."""

    def _configure(
        self,
        config: AppConfig,
        client: httpx.AsyncClient | None,
        defaults: tuple[str, ...],
        default_priority: int,
    ) -> None:
        self.config = config
        slot_cfg = config.slots.get(self.name)
        self.priority = slot_cfg.priority if slot_cfg else default_priority
        self.use_proxy = slot_cfg.use_proxy if slot_cfg else False
        self._client = client
        self._domains = tuple(
            domain.rstrip("/") for domain in ((slot_cfg.domains if slot_cfg else None) or defaults)
        )
        self._origins = {_origin(httpx.URL(domain)) for domain in self._domains}
        self._detail_limit = max(0, slot_cfg.max_detail_pages if slot_cfg else 3)

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[httpx.AsyncClient]:
        if self._client is not None:
            yield self._client
            return
        network = self.config.network
        async with httpx.AsyncClient(
            proxy=network.proxy_url if self.use_proxy and network.proxy_url else None,
            timeout=network.default_timeout_sec,
            headers={"User-Agent": network.user_agent},
            trust_env=False,
        ) as client:
            yield client

    def _site_url(self, base: str, href: object) -> httpx.URL | None:
        url = _url(base, href)
        return url if url is not None and _origin(url) in self._origins else None

    async def _page(self, client: httpx.AsyncClient, target: str | httpx.URL) -> httpx.Response:
        url = self._site_url(self._domains[0], str(target))
        for _ in range(6):
            if url is None:
                raise PanCliError(ErrorCode.SLOT_ERROR, f"{self.name} 页面地址超出站点域名")
            response = await client.get(url, follow_redirects=False)
            if response.status_code not in _REDIRECTS:
                response.raise_for_status()
                return response
            url = self._site_url(str(response.url), response.headers.get("Location"))
        raise PanCliError(ErrorCode.SLOT_ERROR, f"{self.name} 页面重定向次数过多")

    def _details(self, response: httpx.Response, keyword: str) -> list[tuple[httpx.URL, str]]:
        soup = BeautifulSoup(response.text, "html.parser")
        details: dict[httpx.URL, str] = {}
        base = str(response.url)
        for anchor in soup.select(_DETAIL_SELECTORS):
            title = _title(anchor)
            if not title or not _matches(title, keyword):
                continue
            href = anchor.get("href")
            if isinstance(href, str) and href.startswith(("?", "#")):
                continue
            url = self._site_url(base, href)
            if url and str(url) != base and url.path != "/":
                details.setdefault(url, title)
        return list(details.items())[: self._detail_limit]

    async def health_check(self) -> tuple[bool, str]:
        async with self._session() as client:
            try:
                await self._page(client, self._domains[0])
            except (httpx.HTTPError, PanCliError) as exc:
                return False, f"{self._domains[0]}: {exc}"
        return True, self._domains[0]


class SidhubSlot(_BuiltinSiteSlot):
    name = "sidhub"
    tier = "primary"
    _active_domains: dict[tuple[str, ...], str] = {}

    def __init__(
        self,
        config: AppConfig,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._configure(config, client, ("https://sidhub.cc", "https://seedog.cc"), 100)
        slot_cfg = config.slots.get(self.name)
        self._redirect_limit = max(0, slot_cfg.max_redirect_resolves if slot_cfg else 12)

    def _domain_order(self) -> tuple[str, ...]:
        active = self._active_domains.get(self._domains)
        if active is None:
            return self._domains
        return (active, *(domain for domain in self._domains if domain != active))

    async def _search_page(
        self, client: httpx.AsyncClient, domain: str, keyword: str
    ) -> httpx.Response:
        home = await self._page(client, domain)
        soup = BeautifulSoup(home.text, "html.parser")
        action = self._site_url(str(home.url), "/search")
        query_name = "q"
        for form in soup.select("form"):
            if str(form.get("method", "get")).lower() != "get":
                continue
            query = form.select_one("input[type='search'][name], input[name='q'], input[name='s']")
            if query is None:
                continue
            url = self._site_url(str(home.url), form.get("action") or str(home.url))
            if url is not None:
                action, query_name = url, str(query["name"])
                break
        assert action is not None
        return await self._page(client, action.copy_merge_params({query_name: keyword}))

    async def _resolve_intermediate(
        self,
        client: httpx.AsyncClient,
        url: httpx.URL,
        title: str,
        page_url: str,
    ) -> list[RawCandidate]:
        for _ in range(6):
            response = await client.get(url, follow_redirects=False)
            if response.status_code in _REDIRECTS:
                location = _url(str(response.url), response.headers.get("Location"))
            else:
                response.raise_for_status()
                found = extract_links_and_passcodes(
                    response.text, default_source=self.name, default_title=title, page_url=page_url
                )
                if found:
                    return found
                soup = BeautifulSoup(response.text, "html.parser")
                refresh = soup.find("meta", attrs={"http-equiv": re.compile("^refresh$", re.I)})
                match = (
                    re.search(r"\burl\s*=\s*(.+)", str(refresh.get("content", "")), re.I)
                    if isinstance(refresh, Tag)
                    else None
                )
                location = _url(str(response.url), match[1].strip(" \t'\"")) if match else None
            if location is None:
                return []
            if location.host in _TARGET_DRIVES:
                return extract_links_and_passcodes(
                    str(location), default_source=self.name, default_title=title, page_url=page_url
                )
            if _origin(location) not in self._origins:
                return []
            url = location
        raise PanCliError(ErrorCode.SLOT_ERROR, "sidhub 中转重定向次数过多")

    async def _search_domain(
        self, client: httpx.AsyncClient, domain: str, keyword: str
    ) -> list[RawCandidate]:
        search = await self._search_page(client, domain, keyword)
        found: list[RawCandidate] = []
        intermediate: dict[httpx.URL, tuple[int, str, str]] = {}
        for detail_url, title in self._details(search, keyword):
            detail = await self._page(client, detail_url)
            page_url = str(detail.url)
            found.extend(
                extract_links_and_passcodes(
                    detail.text, default_source=self.name, default_title=title, page_url=page_url
                )
            )
            for anchor in BeautifulSoup(detail.text, "html.parser").select("a[href]"):
                anchor_label = " ".join(
                    filter(None, (_title(anchor), anchor.get_text(" ", strip=True)))
                )
                label = f"{title} {anchor_label}".strip()
                url = self._site_url(page_url, anchor.get("href"))
                if url is None or str(url) == page_url or _NON_TARGET_DRIVE.search(anchor_label):
                    continue
                if not (_INTERMEDIATE.search(url.path) or re.search(r"百度|夸克|网盘", label)):
                    continue
                score = sum(points for pattern, points in _QUALITY_HINTS if pattern.search(label))
                if url not in intermediate or score > intermediate[url][0]:
                    intermediate[url] = (score, label, page_url)

        ranked = sorted(intermediate.items(), key=lambda item: -item[1][0])[: self._redirect_limit]
        tasks: list[asyncio.Task[list[RawCandidate]]] = []
        try:
            async with asyncio.TaskGroup() as group:
                for url, (_, title, page_url) in ranked:
                    tasks.append(
                        group.create_task(self._resolve_intermediate(client, url, title, page_url))
                    )
        except ExceptionGroup as exc:
            # Keep the original site exception type for orchestrator timeout reporting.
            raise exc.exceptions[0] from None
        return [*found, *(candidate for task in tasks for candidate in task.result())]

    async def search(self, keyword: str, limit: int = 20) -> list[RawCandidate]:
        if limit <= 0 or not keyword.strip():
            return []
        async with self._session() as client:
            last_error: httpx.HTTPError | None = None
            for domain in self._domain_order():
                try:
                    found = await self._search_domain(client, domain, keyword)
                except (httpx.TimeoutException, httpx.ConnectError) as exc:
                    last_error = exc
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code < 500:
                        raise
                    last_error = exc
                else:
                    self._active_domains[self._domains] = domain
                    return found[:limit]
            self._active_domains.pop(self._domains, None)
            assert last_error is not None
            raise last_error

    async def health_check(self) -> tuple[bool, str]:
        failures = []
        async with self._session() as client:
            for domain in self._domain_order():
                try:
                    await self._page(client, domain)
                except (httpx.HTTPError, PanCliError) as exc:
                    failures.append(f"{domain}: {exc}")
                else:
                    self._active_domains[self._domains] = domain
                    return True, domain
        self._active_domains.pop(self._domains, None)
        return False, " | ".join(failures)
