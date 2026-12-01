from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from pan_cli.config import AppConfig
from pan_cli.slots.cinemafan import CinemafanSlot
from pan_cli.slots.sidhub import SidhubSlot
from pan_cli.slots.wpzyz import WpzyzSlot

_FIXTURES = Path(__file__).parent / "fixtures" / "slots"


def _html(filename: str) -> httpx.Response:
    return httpx.Response(200, html=(_FIXTURES / filename).read_text(encoding="utf-8"))


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)


async def test_sidhub_falls_back_to_second_domain_and_caches_it() -> None:
    config = AppConfig()
    config.slots["sidhub"].domains = ["https://offline.example", "https://mirror.example"]
    visited: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        visited.append(host)
        if host == "offline.example":
            return httpx.Response(502)
        if request.url.path == "/":
            return httpx.Response(200, html="<form action='/lookup'><input name='q'></form>")
        if request.url.path == "/lookup":
            assert request.url.params["q"] == "测试电影"
            return _html("sidhub_search.html")
        assert request.url.path == "/detail/movie"
        return _html("sidhub_forward.html")

    async with _client(serve) as client:
        initial = SidhubSlot(config, client=client)
        found = await initial.search("测试电影")
        assert [candidate.share_url for candidate in found] == ["https://pan.quark.cn/s/quark1"]
        assert visited[0] == "offline.example"
        assert "mirror.example" in visited
        visited.clear()
        new_instance = SidhubSlot(config, client=client)
        assert await new_instance.search("测试电影") == found
    assert set(visited) == {"mirror.example"}


async def test_sidhub_caps_redirect_resolves_and_filters_non_target_drives() -> None:
    config = AppConfig()
    config.slots["sidhub"].domains = ["https://bounded.example"]
    config.slots["sidhub"].max_redirect_resolves = 3
    resolved: set[str] = set()

    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "bounded.example"
        path = request.url.path
        if path == "/":
            return httpx.Response(200, html="<main></main>")
        if path == "/search":
            return _html("sidhub_search.html")
        if path == "/detail/movie":
            return _html("sidhub_detail.html")
        assert path.startswith("/go/")
        resolved.add(path)
        if path == "/go/result18":
            return httpx.Response(
                302, headers={"Location": "https://pan.baidu.com/s/1movie?pwd=B123"}
            )
        if path == "/go/result19":
            return _html("sidhub_forward.html")
        if path == "/go/result20":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:8888/"})
        pytest.fail(f"Unexpected intermediate: {path}")

    async with _client(serve) as client:
        found = await SidhubSlot(config, client=client).search("测试电影")
    assert resolved == {"/go/result18", "/go/result19", "/go/result20"}
    assert {
        (candidate.source, candidate.drive_type, candidate.passcode) for candidate in found
    } == {
        ("sidhub", "baidu", "B123"),
        ("sidhub", "quark", "Q456"),
    }


async def test_wpzyz_extracts_valid_entries_and_skips_invalid_ads() -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.wpzyz.top"
        assert request.url.params["s"] == "测试电影"
        return _html("wpzyz_search.html")

    async with _client(serve) as client:
        found = await WpzyzSlot(AppConfig(), client=client).search("测试电影")

    assert [(item.source, item.source_title, item.share_url, item.passcode) for item in found] == [
        ("wpzyz", "测试电影 4K", "https://pan.baidu.com/s/1movie", "A123"),
        ("wpzyz", "测试电影 HDR", "https://pan.quark.cn/s/movie", "B234"),
    ]


async def test_cinemafan_parses_movie_cloud_blocks_with_multi_passcodes() -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.cinemafan.org"
        if request.url.path == "/":
            assert request.url.params["s"] == "测试电影"
            return _html("cinemafan_search.html")
        assert request.url.path == "/post/movie"
        return _html("cinemafan_detail.html")

    async with _client(serve) as client:
        found = await CinemafanSlot(AppConfig(), client=client).search("测试电影")

    assert [(item.source, item.share_url, item.passcode) for item in found] == [
        ("cinemafan", "https://pan.baidu.com/s/1movie", "M001"),
        ("cinemafan", "https://pan.quark.cn/s/quark1", "M002"),
        ("cinemafan", "https://pan.quark.cn/s/quark2", "M003"),
    ]
    assert {item.page_url for item in found} == {"https://www.cinemafan.org/post/movie"}

    def serve_shortlink(request: httpx.Request) -> httpx.Response:
        if request.url.host == "url.facai88.cn":
            return httpx.Response(307, headers={"Location": "https://pan.quark.cn/s/facai123"})
        if request.url.path == "/":
            return httpx.Response(
                200,
                html="<div class='grid'><a href='https://www.cinemafan.org/All_Cloud/99.html'>测试电影</a></div>",
            )
        return httpx.Response(
            200,
            html="<article class='post-content'><a href='https://url.facai88.cn/AbCd'>夸克</a></article>",
        )

    async with _client(serve_shortlink) as client:
        modern = await CinemafanSlot(AppConfig(), client=client).search("测试电影")
    assert [(item.drive_type, item.share_url) for item in modern] == [
        ("quark", "https://pan.quark.cn/s/facai123")
    ]


async def test_slot_timeout_or_http_error_propagates_for_orchestrator_isolation() -> None:
    config = AppConfig()
    config.slots["sidhub"].domains = ["https://timeout.example", "https://failure.example"]

    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.host in {"timeout.example", "www.wpzyz.top"}:
            raise httpx.ReadTimeout("offline timeout", request=request)
        return httpx.Response(500)

    async with _client(serve) as client:
        with pytest.raises(httpx.HTTPStatusError) as sidhub:
            await SidhubSlot(config, client=client).search("测试电影")
        assert sidhub.value.request.url.host == "failure.example"
        with pytest.raises(httpx.ReadTimeout):
            await WpzyzSlot(config, client=client).search("测试电影")
        with pytest.raises(httpx.HTTPStatusError):
            await CinemafanSlot(config, client=client).search("测试电影")


async def test_builtin_slots_health_check_reports_domain_status() -> None:
    config = AppConfig()
    config.slots["sidhub"].domains = ["https://health1.example", "https://health2.example"]
    healthy = True

    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.host == "health1.example":
            return httpx.Response(502)
        if healthy:
            return httpx.Response(200, html="<main></main>")
        raise httpx.ConnectError("offline", request=request)

    async with _client(serve) as client:
        slots = [
            (SidhubSlot(config, client=client), "https://health2.example"),
            (WpzyzSlot(config, client=client), "https://www.wpzyz.top"),
            (CinemafanSlot(config, client=client), "https://www.cinemafan.org"),
        ]
        for slot, domain in slots:
            assert await slot.health_check() == (True, domain)
        healthy = False
        for slot, domain in slots:
            ok, detail = await slot.health_check()
            assert not ok
            assert domain in detail and "offline" in detail
