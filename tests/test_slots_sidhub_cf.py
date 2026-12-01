import json
import time
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from pan_cli.config import AppConfig
from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.slots import sidhub as sidhub_module
from pan_cli.slots.sidhub import SidhubSlot, _CfClearance

_FIXTURES = Path(__file__).parent / "fixtures" / "slots"


def _html(filename: str) -> httpx.Response:
    return httpx.Response(200, html=(_FIXTURES / filename).read_text(encoding="utf-8"))


async def _no_sleep(_seconds: float) -> None:
    return None


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)


def _clearance(cookie: str, user_agent: str, *, seconds: int = 3600) -> _CfClearance:
    return _CfClearance(
        cookie=cookie,
        user_agent=user_agent,
        domain=".seedhub.cc",
        expires_at=time.time() + seconds,
    )


def _seed_cache(path: Path, host: str, clearance: _CfClearance) -> None:
    path.write_text(
        json.dumps({"version": 1, "hosts": {host: clearance.to_payload()}}), encoding="utf-8"
    )


def _seedhub_config(*, enabled: bool = True) -> AppConfig:
    config = AppConfig()
    slot = config.slots["sidhub"]
    slot.domains = ["https://www.seedhub.cc"]
    slot.cf.enabled = enabled
    return config


def _challenge() -> httpx.Response:
    return httpx.Response(
        403,
        headers={"cf-mitigated": "challenge"},
        html="<html><head><title>Just a moment...</title></head>"
        "<body><script src='/cdn-cgi/challenge-platform/h/g/x'></script></body></html>",
    )


async def test_sidhub_cf_reuses_cached_clearance_cookie_and_user_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "sidhub_cf.json"
    monkeypatch.setattr(sidhub_module, "_cf_cache_path", lambda: cache)
    _seed_cache(cache, "www.seedhub.cc", _clearance("cf-cached", "UA-cached"))

    def solver(url: str) -> _CfClearance:
        pytest.fail(f"不应在缓存有效时启动浏览器：{url}")

    seen: list[tuple[str, str]] = []

    def serve(request: httpx.Request) -> httpx.Response:
        seen.append((request.headers["user-agent"], request.headers["cookie"]))
        if request.url.path == "/detail/movie":
            return _html("sidhub_forward.html")
        assert request.url.path == "/s/测试电影/"
        return _html("sidhub_search.html")

    async with _client(serve) as client:
        found = await SidhubSlot(
            _seedhub_config(), client=client, cf_solver=solver, sleep_fn=_no_sleep
        ).search("测试电影")

    assert [(item.drive_type, item.share_url) for item in found] == [
        ("quark", "https://pan.quark.cn/s/quark1")
    ]
    assert seen
    assert all(agent == "UA-cached" for agent, _ in seen)
    assert all("cf_clearance=cf-cached" in cookie for _, cookie in seen)


async def test_sidhub_cf_refreshes_clearance_once_after_challenge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "sidhub_cf.json"
    monkeypatch.setattr(sidhub_module, "_cf_cache_path", lambda: cache)
    _seed_cache(cache, "www.seedhub.cc", _clearance("cf-stale", "UA-stale"))

    solved: list[str] = []

    def solver(url: str) -> _CfClearance:
        solved.append(url)
        return _clearance("cf-fresh", "UA-fresh")

    requests: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        cookie = request.headers.get("cookie", "")
        requests.append(cookie)
        if request.url.path == "/s/测试电影/":
            return _html("sidhub_search.html") if "cf-fresh" in cookie else _challenge()
        assert request.url.path == "/detail/movie"
        assert "cf-fresh" in cookie
        return _html("sidhub_forward.html")

    async with _client(serve) as client:
        found = await SidhubSlot(
            _seedhub_config(), client=client, cf_solver=solver, sleep_fn=_no_sleep
        ).search("测试电影")

    assert [(item.drive_type, item.share_url) for item in found] == [
        ("quark", "https://pan.quark.cn/s/quark1")
    ]
    assert solved == ["https://www.seedhub.cc/"]
    assert any("cf-stale" in cookie for cookie in requests)
    assert requests[-1].startswith("cf_clearance=cf-fresh")
    stored = json.loads(cache.read_text(encoding="utf-8"))["hosts"]["www.seedhub.cc"]
    assert stored["cookie"] == "cf-fresh"
    assert stored["user_agent"] == "UA-fresh"


async def test_sidhub_cf_disabled_keeps_original_challenge_error() -> None:
    solved: list[str] = []

    def solver(url: str) -> _CfClearance:
        solved.append(url)
        return _clearance("cf-unused", "UA-unused")

    def serve(request: httpx.Request) -> httpx.Response:
        return _challenge()

    async with _client(serve) as client:
        with pytest.raises(PanCliError) as raised:
            await SidhubSlot(
                _seedhub_config(enabled=False),
                client=client,
                cf_solver=solver,
                sleep_fn=_no_sleep,
            ).search("测试电影")

    assert raised.value.code == ErrorCode.SLOT_ERROR
    assert "Cloudflare" in raised.value.message
    assert raised.value.hint is not None
    assert "slots.sidhub.cf" in raised.value.hint
    assert solved == []


async def test_sidhub_cf_solver_failure_reports_actionable_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sidhub_module, "_cf_cache_path", lambda: tmp_path / "missing.json")

    def solver(url: str) -> _CfClearance:
        raise RuntimeError("browser unavailable")

    def serve(request: httpx.Request) -> httpx.Response:
        pytest.fail("求解失败时不应发起页面请求")

    async with _client(serve) as client:
        with pytest.raises(PanCliError) as raised:
            await SidhubSlot(
                _seedhub_config(), client=client, cf_solver=solver, sleep_fn=_no_sleep
            ).search("测试电影")

    assert raised.value.code == ErrorCode.SLOT_ERROR
    assert raised.value.hint is not None
    assert "playwright install chromium" in raised.value.hint
    assert "cf.clearance" in raised.value.hint


async def test_sidhub_cf_rate_limit_backs_off_then_retries() -> None:
    config = _seedhub_config()
    config.slots["sidhub"].cf.clearance = "cf-manual"
    config.slots["sidhub"].cf.user_agent = "UA-manual"
    search_attempts: list[str] = []

    def solver(url: str) -> _CfClearance:
        pytest.fail(f"手动 Cookie 可用时不应启动浏览器：{url}")

    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/s/测试电影/":
            search_attempts.append(request.headers["cookie"])
            if len(search_attempts) == 1:
                return httpx.Response(429, headers={"Retry-After": "0"}, html="slow down")
            return _html("sidhub_search.html")
        assert request.url.path == "/detail/movie"
        return _html("sidhub_forward.html")

    async with _client(serve) as client:
        found = await SidhubSlot(
            config, client=client, cf_solver=solver, sleep_fn=_no_sleep
        ).search("测试电影")

    assert [item.share_url for item in found] == ["https://pan.quark.cn/s/quark1"]
    assert search_attempts == ["cf_clearance=cf-manual"] * 2
