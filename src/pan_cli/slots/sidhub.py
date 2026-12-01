"""SeedHub built-in slot with domain probing and bounded redirect resolution (Spec 07).

Cloudflare clearance support (Spec 14): SeedHub serves every path behind a managed
challenge, so an `httpx`-only client can never read the pages. The slot therefore
reuses a `cf_clearance` cookie minted by a real browser (Playwright) and keeps its
matching User-Agent, caching both per host on disk.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup, Tag

from pan_cli.config import AppConfig, CfBypassConfig, user_config_dir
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
    "a[href^='/post/'], a[href^='/video/'], a[href^='/v/'], "
    "a[href*='/All_Cloud/'], a[href*='/Movie_Cloud/']"
)
_CHALLENGE_TITLE = re.compile(
    r"just a moment|请稍候|verifying you are human|checking your browser"
    r"|attention required|ddos-guard",
    re.I,
)
_CHALLENGE_STATUS = {403, 503}
_CF_CACHE_SKEW_SEC = 60.0
_CF_COOKIE = "cf_clearance"
_RATE_LIMIT_RETRIES = 2
_INTERMEDIATE_CONCURRENCY = 4
# SeedHub 对同一 IP 的请求突发做限流：实测 12 并发大量 429、1 秒间隔仍偶发 429，
# 一次检索约 12 个请求（1 搜索页 + 3 详情页 + 8 中转页）：0.8 秒仍会撞 429，0.9 秒错峰稳定。
_REQUEST_INTERVAL_SEC = 0.9
_CF_HINT = (
    "在 config.yaml 的 slots.sidhub.cf 中设置 enabled: true 自动过盾（需 Playwright），"
    "或在 cf.clearance / cf.user_agent 中填入浏览器复制的 cf_clearance 与对应 UA"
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


def _retry_after_sec(response: httpx.Response, attempt: int) -> float:
    header = response.headers.get("retry-after", "").strip()
    try:
        seconds = float(header)
    except ValueError:
        seconds = 2.0 * attempt + random.uniform(0.0, 1.0)
    return max(0.0, min(seconds, 10.0))


def _cookie_domain(host: str) -> str:
    labels = [label for label in host.split(".") if label]
    base = ".".join(labels[-2:]) if len(labels) >= 2 else host
    return f".{base}" if base else host


@dataclass(frozen=True)
class _CfClearance:
    """A Cloudflare browser-clearance cookie bound to one host and User-Agent."""

    cookie: str
    user_agent: str
    domain: str
    expires_at: float

    def fresh(self, now: float | None = None) -> bool:
        reference = time.time() if now is None else now
        return bool(self.cookie and self.user_agent) and self.expires_at - _CF_CACHE_SKEW_SEC > (
            reference
        )

    def to_payload(self) -> dict[str, object]:
        return {
            "cookie": self.cookie,
            "user_agent": self.user_agent,
            "domain": self.domain,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_payload(cls, payload: object) -> _CfClearance | None:
        if not isinstance(payload, dict):
            return None
        cookie = payload.get("cookie")
        user_agent = payload.get("user_agent")
        domain = payload.get("domain")
        expires_at = payload.get("expires_at")
        if not isinstance(cookie, str) or not cookie or not isinstance(user_agent, str):
            return None
        if not isinstance(expires_at, int | float) or expires_at <= time.time():
            return None
        return cls(
            cookie=cookie,
            user_agent=user_agent,
            domain=domain if isinstance(domain, str) and domain else "",
            expires_at=float(expires_at),
        )


def _cf_cache_path() -> Path:
    return user_config_dir() / "sidhub_cf.json"


def _load_cf_cache() -> dict[str, _CfClearance]:
    try:
        payload = json.loads(_cf_cache_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    hosts = payload.get("hosts") if isinstance(payload, dict) else None
    if not isinstance(hosts, dict):
        return {}
    clearances: dict[str, _CfClearance] = {}
    for host, value in hosts.items():
        clearance = _CfClearance.from_payload(value)
        if clearance is not None:
            clearances[str(host)] = clearance
    return clearances


def _store_cf_clearance(host: str, clearance: _CfClearance) -> None:
    clearances = _load_cf_cache()
    clearances[host] = clearance
    payload = {
        "version": 1,
        "hosts": {key: value.to_payload() for key, value in clearances.items()},
    }
    path = _cf_cache_path()
    tmp = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        with suppress(OSError):
            tmp.chmod(0o600)
        tmp.replace(path)
    except OSError:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)


def _solve_cf_clearance(
    url: str,
    *,
    browser: str = "",
    headless: bool = False,
    timeout_sec: float = 90.0,
    user_agent: str = "",
    proxy_url: str | None = None,
) -> _CfClearance:
    """Mint a fresh `cf_clearance` cookie by driving a real Chromium through the challenge."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise PanCliError(
            ErrorCode.SLOT_ERROR,
            f"未安装 Playwright，无法自动获取 {url} 的 Cloudflare 放行 Cookie。",
            hint=(
                "安装后重试：uv sync --extra cf 并执行 playwright install chromium"
                "（或把 cf.browser 设为 chrome/msedge），也可以在 slots.sidhub.cf.clearance "
                "手动填入浏览器 Cookie。"
            ),
        ) from exc

    deadline = time.monotonic() + max(5.0, timeout_sec)
    launch: dict[str, object] = {
        "headless": headless,
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    channel = browser.strip().lower()
    if channel in {"chrome", "msedge"}:
        launch["channel"] = channel
    elif browser.strip():
        launch["executable_path"] = browser.strip()
    if proxy_url:
        launch["proxy"] = {"server": proxy_url}
    context_options: dict[str, object] = {
        "locale": "zh-CN",
        "viewport": {"width": 1366, "height": 900},
    }
    if user_agent.strip():
        context_options["user_agent"] = user_agent.strip()

    try:
        with sync_playwright() as playwright:
            instance = playwright.chromium.launch(**launch)
            try:
                context = instance.new_context(**context_options)
                context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
                )
                page = context.new_page()
                page.goto("about:blank")
                agent = str(
                    context_options.get("user_agent") or page.evaluate("navigator.userAgent")
                )
                page.goto(
                    url,
                    timeout=max(1000, int((deadline - time.monotonic()) * 1000)),
                    wait_until="domcontentloaded",
                )
                while True:
                    try:
                        title = page.title()
                    except Exception:  # navigation between challenge and target page
                        title = ""
                    if title and not _CHALLENGE_TITLE.search(title):
                        break
                    if time.monotonic() >= deadline:
                        raise PanCliError(
                            ErrorCode.SLOT_ERROR,
                            f"{httpx.URL(url).host} 的 Cloudflare 验证未在 "
                            f"{timeout_sec:.0f} 秒内通过。",
                            hint="可尝试把 cf.browser 指向本机 Chrome/Edge，" + _CF_HINT,
                        )
                    page.wait_for_timeout(500)
                cookie = next(
                    (item for item in context.cookies() if item.get("name") == _CF_COOKIE), None
                )
            finally:
                instance.close()
    except PanCliError:
        raise
    except Exception as exc:
        raise PanCliError(
            ErrorCode.SLOT_ERROR,
            f"浏览器过盾失败：{type(exc).__name__}: {exc}",
            hint=f"确认 Playwright 浏览器可用（playwright install chromium），或{_CF_HINT}",
        ) from exc

    if not cookie or not str(cookie.get("value") or ""):
        raise PanCliError(
            ErrorCode.SLOT_ERROR,
            f"浏览器已打开 {url} 但未取得 {_CF_COOKIE} Cookie。",
            hint=f"目标站点可能加强了校验，稍后重试或{_CF_HINT}",
        )
    expires = cookie.get("expires")
    expires_at = (
        float(expires) if isinstance(expires, int | float) and expires > 0 else (time.time() + 3600)
    )
    domain = cookie.get("domain")
    return _CfClearance(
        cookie=str(cookie["value"]),
        user_agent=agent,
        domain=domain if isinstance(domain, str) else "",
        expires_at=expires_at,
    )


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
    _seedhub_domain = "https://www.seedhub.cc"
    _seedhub_hosts = {"www.seedhub.cc", "seedhub.cc"}
    _legacy_domains = ("https://sidhub.cc", "https://seedog.cc")
    _active_domains: dict[tuple[str, ...], str] = {}

    class _ChallengeError(PanCliError):
        pass

    def __init__(
        self,
        config: AppConfig,
        *,
        client: httpx.AsyncClient | None = None,
        cf_solver: Callable[[str], _CfClearance] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._configure(config, client, self._legacy_domains, 100)
        if self._domains == self._legacy_domains:
            self._domains = (self._seedhub_domain, *self._domains)
            self._origins.add(_origin(httpx.URL(self._seedhub_domain)))
        slot_cfg = config.slots.get(self.name)
        self._redirect_limit = max(0, slot_cfg.max_redirect_resolves if slot_cfg else 12)
        self._cf: CfBypassConfig = slot_cfg.cf if slot_cfg else CfBypassConfig()
        self._cf_solver = cf_solver
        self._cf_cache: dict[str, _CfClearance] = {}
        self._cf_cache_loaded = False
        self._cf_lock = asyncio.Lock()
        self._sleep = sleep_fn or asyncio.sleep
        self._pace_lock = asyncio.Lock()
        self._next_request_at = 0.0

    # -- Cloudflare clearance -------------------------------------------------

    def _manual_clearance(self, host: str) -> _CfClearance | None:
        cookie = self._cf.clearance.strip()
        if not cookie:
            return None
        agent = self._cf.user_agent.strip() or self.config.network.user_agent
        return _CfClearance(
            cookie=cookie,
            user_agent=agent,
            domain=_cookie_domain(host),
            expires_at=float("inf"),
        )

    def _cached_clearance(self, host: str) -> _CfClearance | None:
        if not self._cf_cache_loaded:
            self._cf_cache = _load_cf_cache()
            self._cf_cache_loaded = True
        clearance = self._cf_cache.get(host)
        return clearance if clearance is not None and clearance.fresh() else None

    def _default_solver(self, url: str) -> _CfClearance:
        network = self.config.network
        return _solve_cf_clearance(
            url,
            browser=self._cf.browser,
            headless=self._cf.headless,
            timeout_sec=self._cf.timeout_sec,
            user_agent=self._cf.user_agent,
            proxy_url=network.proxy_url if self.use_proxy and network.proxy_url else None,
        )

    async def _ensure_clearance(self, host: str, *, force: bool = False) -> _CfClearance | None:
        if not self._cf.enabled or not host:
            return None
        manual = self._manual_clearance(host)
        if manual is not None:
            return manual
        if not force and (cached := self._cached_clearance(host)) is not None:
            return cached
        async with self._cf_lock:
            if not force and (cached := self._cached_clearance(host)) is not None:
                return cached
            solver = self._cf_solver or self._default_solver
            try:
                clearance = await asyncio.to_thread(solver, f"https://{host}/")
            except PanCliError:
                raise
            except Exception as exc:
                raise PanCliError(
                    ErrorCode.SLOT_ERROR,
                    f"获取 {host} 的 Cloudflare 放行 Cookie 失败：{type(exc).__name__}: {exc}",
                    hint=(
                        "确认 Playwright 可用（uv sync --extra cf 后执行 "
                        "playwright install chromium），或" + _CF_HINT
                    ),
                ) from exc
            if not isinstance(clearance, _CfClearance) or not clearance.cookie:
                raise PanCliError(
                    ErrorCode.SLOT_ERROR,
                    f"获取 {host} 的 Cloudflare 放行 Cookie 失败：求解器未返回有效 Cookie。",
                    hint=_CF_HINT,
                )
            if not clearance.domain:
                clearance = _CfClearance(
                    cookie=clearance.cookie,
                    user_agent=clearance.user_agent,
                    domain=_cookie_domain(host),
                    expires_at=clearance.expires_at,
                )
            self._cf_cache[host] = clearance
            self._cf_cache_loaded = True
            _store_cf_clearance(host, clearance)
            return clearance

    def _apply_clearance(self, client: httpx.AsyncClient, clearance: _CfClearance | None) -> None:
        if clearance is None:
            return
        client.headers["User-Agent"] = clearance.user_agent
        client.cookies.set(
            _CF_COOKIE,
            clearance.cookie,
            domain=clearance.domain or ".seedhub.cc",
            path="/",
        )

    async def _prepare(self, client: httpx.AsyncClient, target: str | httpx.URL) -> None:
        if not self._cf.enabled:
            return
        url = target if isinstance(target, httpx.URL) else _url(self._domains[0], str(target))
        if url is None or not url.host:
            return
        self._apply_clearance(client, await self._ensure_clearance(url.host))

    async def _refresh_clearance(self, client: httpx.AsyncClient, domain: str) -> bool:
        """Refresh a challenged clearance; return False when bypass is disabled."""
        host = httpx.URL(domain).host or ""
        if not self._cf.enabled:
            return False
        if self._manual_clearance(host) is not None:
            raise self._ChallengeError(
                ErrorCode.SLOT_ERROR,
                f"{host} 的 Cloudflare 验证未通过：手动配置的 cf.clearance 已失效。",
                hint=(
                    "请在浏览器打开站点后复制新的 cf_clearance 与对应 User-Agent，"
                    "填入 slots.sidhub.cf.clearance / user_agent"
                ),
            )
        self._apply_clearance(client, await self._ensure_clearance(host, force=True))
        return True

    def _is_challenge(self, response: httpx.Response) -> bool:
        if response.headers.get("cf-mitigated", "").lower() == "challenge":
            return True
        if response.status_code not in _CHALLENGE_STATUS:
            return False
        body = response.text[:4096]
        return "challenge-platform" in body or bool(_CHALLENGE_TITLE.search(body))

    def _require_access(self, response: httpx.Response) -> None:
        if not self._is_challenge(response):
            return
        hint = (
            "已自动刷新 Cloudflare 放行 Cookie 仍被拦截，请更换出口 IP，"
            "或把 cf.browser 指向本机 Chrome/Edge 后重试。"
            if self._cf.enabled
            else _CF_HINT
        )
        raise self._ChallengeError(
            ErrorCode.SLOT_ERROR,
            f"{response.url.host} 要求 Cloudflare 浏览器验证。",
            hint=hint,
        )

    # -- Page access ----------------------------------------------------------

    async def _pace(self) -> None:
        """Space SeedHub requests at least `_REQUEST_INTERVAL_SEC` apart."""
        if not self._cf.enabled:
            return
        async with self._pace_lock:
            delay = self._next_request_at - time.monotonic()
            if delay > 0:
                await self._sleep(delay)
            self._next_request_at = time.monotonic() + _REQUEST_INTERVAL_SEC

    async def _fetch(self, client: httpx.AsyncClient, url: httpx.URL) -> httpx.Response:
        """Paced GET with clearance preparation and bounded 429 backoff."""
        await self._pace()
        response = await client.get(url, follow_redirects=False)
        for attempt in range(1, _RATE_LIMIT_RETRIES + 1):
            if response.status_code != 429:
                return response
            await self._sleep(_retry_after_sec(response, attempt))
            await self._prepare(client, url)
            await self._pace()
            response = await client.get(url, follow_redirects=False)
        return response

    async def _page(self, client: httpx.AsyncClient, target: str | httpx.URL) -> httpx.Response:
        url = self._site_url(self._domains[0], str(target))
        for _ in range(6):
            if url is None:
                raise PanCliError(ErrorCode.SLOT_ERROR, f"{self.name} 页面地址超出站点域名")
            await self._prepare(client, url)
            response = await self._fetch(client, url)
            if response.status_code not in _REDIRECTS:
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    self._require_access(exc.response)
                    raise
                self._require_access(response)
                return response
            url = self._site_url(str(response.url), response.headers.get("Location"))
        raise PanCliError(ErrorCode.SLOT_ERROR, f"{self.name} 页面重定向次数过多")

    async def _probe(self, client: httpx.AsyncClient, domain: str) -> None:
        """Fetch a domain home page, refreshing the clearance once when challenged."""
        try:
            await self._page(client, domain)
        except self._ChallengeError:
            if not await self._refresh_clearance(client, domain):
                raise
            await self._page(client, domain)

    def _domain_order(self) -> tuple[str, ...]:
        active = self._active_domains.get(self._domains)
        if active is None:
            return self._domains
        return (active, *(domain for domain in self._domains if domain != active))

    # Public page layout documented by CaliCastle/seedhub-cli (081b273c).
    def _details(self, response: httpx.Response, keyword: str) -> list[tuple[httpx.URL, str]]:
        if not response.url.path.startswith("/s/"):
            return super()._details(response, keyword)
        details: dict[httpx.URL, str] = {}
        base = str(response.url)
        for anchor in BeautifulSoup(response.text, "html.parser").select("a.image[href]"):
            url = self._site_url(base, anchor.get("href"))
            title = _title(anchor)
            if url is None or not re.fullmatch(r"/movies/\d+/?", url.path):
                continue
            if title and _matches(title, keyword):
                details.setdefault(url.copy_with(path=url.path.rstrip("/") + "/"), title)
        if not details:
            return super()._details(response, keyword)
        return list(details.items())[: self._detail_limit]

    async def _search_page(
        self, client: httpx.AsyncClient, domain: str, keyword: str
    ) -> httpx.Response:
        search_path = f"/s/{quote(keyword.strip(), safe='')}/"
        base = httpx.URL(domain)
        if base.host in self._seedhub_hosts:
            return await self._page(client, base.join(search_path))

        home = await self._page(client, domain)
        if home.url.host in self._seedhub_hosts:
            return await self._page(client, home.url.join(search_path))
        soup = BeautifulSoup(home.text, "html.parser")
        for form in soup.select("form"):
            if str(form.get("method", "get")).lower() != "get":
                continue
            query = form.select_one("input[type='search'][name], input[name='q'], input[name='s']")
            if query is None:
                continue
            url = self._site_url(str(home.url), form.get("action") or str(home.url))
            if url is not None:
                return await self._page(
                    client, url.copy_merge_params({str(query["name"]): keyword})
                )

        try:
            return await self._page(
                client, home.url.join("/search").copy_merge_params({"q": keyword})
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in {404, 405}:
                raise
        return await self._page(client, home.url.join(search_path))

    async def _resolve_intermediate(
        self,
        client: httpx.AsyncClient,
        url: httpx.URL,
        title: str,
        page_url: str,
    ) -> list[RawCandidate]:
        for _ in range(6):
            await self._prepare(client, url)
            response = await self._fetch(client, url)
            self._require_access(response)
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
                if url.path.rstrip("/") == "/link_start":
                    if not re.fullmatch(r"pan_id_\d+", url.params.get("redirect_to", "")):
                        continue
                    marker = (
                        anchor
                        if anchor.has_attr("data-link")
                        else anchor.find_parent(attrs={"data-link": True})
                    )
                    if isinstance(marker, Tag):
                        drive = str(marker["data-link"]).lower()
                        if "quark" not in drive and "baidu" not in drive:
                            continue
                elif not (_INTERMEDIATE.search(url.path) or re.search(r"百度|夸克|网盘", label)):
                    continue
                score = sum(points for pattern, points in _QUALITY_HINTS if pattern.search(label))
                if url not in intermediate or score > intermediate[url][0]:
                    intermediate[url] = (score, label, page_url)

        ranked = sorted(intermediate.items(), key=lambda item: -item[1][0])[: self._redirect_limit]
        tasks: list[asyncio.Task[list[RawCandidate]]] = []
        gate = asyncio.Semaphore(_INTERMEDIATE_CONCURRENCY)

        async def resolve(url: httpx.URL, title: str, page_url: str) -> list[RawCandidate]:
            async with gate:
                return await self._resolve_intermediate(client, url, title, page_url)

        try:
            async with asyncio.TaskGroup() as group:
                for url, (_, title, page_url) in ranked:
                    tasks.append(group.create_task(resolve(url, title, page_url)))
        except ExceptionGroup as exc:
            # Keep the original site exception type for orchestrator timeout reporting.
            raise exc.exceptions[0] from None
        return [*found, *(candidate for task in tasks for candidate in task.result())]

    async def _search_with_refresh(
        self, client: httpx.AsyncClient, domain: str, keyword: str
    ) -> list[RawCandidate]:
        try:
            return await self._search_domain(client, domain, keyword)
        except self._ChallengeError:
            if not await self._refresh_clearance(client, domain):
                raise
            return await self._search_domain(client, domain, keyword)

    async def search(self, keyword: str, limit: int = 20) -> list[RawCandidate]:
        if limit <= 0 or not keyword.strip():
            return []
        async with self._session() as client:
            last_error: httpx.HTTPError | None = None
            for domain in self._domain_order():
                try:
                    found = await self._search_with_refresh(client, domain, keyword)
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
                    await self._probe(client, domain)
                except self._ChallengeError as exc:
                    self._active_domains.pop(self._domains, None)
                    return False, str(exc)
                except (httpx.HTTPError, PanCliError) as exc:
                    failures.append(f"{domain}: {exc}")
                else:
                    self._active_domains[self._domains] = domain
                    return True, domain
        self._active_domains.pop(self._domains, None)
        return False, " | ".join(failures)
