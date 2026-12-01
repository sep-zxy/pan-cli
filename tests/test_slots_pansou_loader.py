from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import yaml

from pan_cli.config import AppConfig
from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.slots.loader import build_slot_http_client, load_slots
from pan_cli.slots.pansou import PanSouFallbackSlot, PanSouPrimarySlot
from pan_cli.slots.yaml_slot import YamlSearchSlot


async def test_pansou_primary_sends_restricted_plugins_and_tags_sources(
    tmp_config: AppConfig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    tmp_config.pansou.base_url = "https://pansou.test/"
    tmp_config.pansou.primary_plugins = ["qiwei", "quarktv"]
    tmp_config.secrets.pansou_api_key = "local-test-key"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "pansou.test"
        if request.url.path == "/api/health":
            assert request.method == "GET"
            return httpx.Response(200, json={"status": "ok"})
        assert request.url.path == "/api/search"
        assert request.method == "POST"
        assert request.headers["Authorization"] == "Bearer local-test-key"
        assert json.loads(request.content) == {
            "kw": "唐人街探案3",
            "cloud_types": ["baidu", "quark"],
            "plugins": ["qiwei", "quarktv"],
            "src": "plugin",
        }
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "merged_by_type": {
                        "baidu": [
                            {
                                "url": "https://pan.baidu.com/s/1movie",
                                "password": "b123",
                                "source": "plugin:qiwei",
                                "note": "唐人街探案3 4K",
                            }
                        ],
                        "quark": [
                            {"url": "https://pan.quark.cn/s/movie?pwd=q123", "source": "quarktv"}
                        ],
                    },
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        slot = PanSouPrimarySlot(tmp_config, client=client)
        results = await slot.search("唐人街探案3")
        health = await slot.health_check()

    assert [(item.source, item.passcode) for item in results] == [
        ("pansou:qiwei", "b123"),
        ("pansou:quarktv", "q123"),
    ]
    assert results[0].source_title == "唐人街探案3 4K"
    assert health == (True, "https://pansou.test/")

    class LocalPrimary:
        returncode = 0

        async def communicate(self, payload):
            request = json.loads(payload)
            if request["operation"] == "health":
                assert request["plugins"] == ["qiwei", "quarktv"]
                return b'{"code": 0, "data": {"plugins": 2}}', None
            assert request == {
                "operation": "search",
                "kw": "唐人街探案3",
                "cloud_types": ["baidu", "quark"],
                "plugins": ["qiwei", "quarktv"],
                "src": "plugin",
            }
            remote_request = httpx.Request(
                "POST",
                "https://pansou.test/api/search",
                json={key: value for key, value in request.items() if key != "operation"},
                headers={"Authorization": "Bearer local-test-key"},
            )
            return handler(remote_request).content, None

    async def launch(binary, **kwargs):
        assert binary == str(tmp_path / "pan-cli-pansou")
        assert {"QUARK_COOKIE", "PANSOU_API_KEY", "HTTP_PROXY", "PROXY"}.isdisjoint(kwargs["env"])
        return LocalPrimary()

    monkeypatch.setenv("PAN_CLI_PANSOU_BINARY", str(tmp_path / "pan-cli-pansou"))
    monkeypatch.setenv("HTTP_PROXY", "http://env-proxy.test:7890")
    monkeypatch.setenv("QUARK_COOKIE", "fake-cookie")
    monkeypatch.setenv("PANSOU_API_KEY", "fake-key")
    monkeypatch.setattr("asyncio.create_subprocess_exec", launch)
    tmp_config.pansou.base_url = ""
    slot = PanSouPrimarySlot(tmp_config)
    assert await slot.search("唐人街探案3") == results
    assert await slot.health_check() == (True, "本地 PanSou 已加载 2 个插件")


async def test_pansou_fallback_omits_plugin_filter(
    tmp_config: AppConfig, monkeypatch: pytest.MonkeyPatch
):
    tmp_config.pansou.fallback_timeout_sec = 17.0

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/search"
        assert json.loads(request.content) == {"kw": "Movie", "cloud_types": ["baidu", "quark"]}
        assert request.extensions["timeout"]["read"] == 17.0
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "merged_by_type": {
                        "quark": [
                            {"url": "https://pan.quark.cn/s/movie", "source": "tg:channel"},
                        ]
                    }
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results = await PanSouFallbackSlot(tmp_config, client=client).search("Movie")
    assert [item.source for item in results] == ["pansou:tg"]

    class LocalFallback:
        returncode = 0

        async def communicate(self, payload):
            assert json.loads(payload) == {
                "operation": "search",
                "src": "all",
                "kw": "Movie",
                "cloud_types": ["baidu", "quark"],
            }
            return (
                b'{"code":0,"data":{"merged_by_type":{"quark":[{"url":"https://pan.quark.cn/s/movie","source":"tg:channel"}]}}}',
                None,
            )

    async def launch(*args, **kwargs):
        assert kwargs["env"]["PROXY"] == tmp_config.network.proxy_url
        return LocalFallback()

    monkeypatch.setattr("asyncio.create_subprocess_exec", launch)
    tmp_config.slots["pansou_fallback"] = tmp_config.slots["pansou_primary"].model_copy(
        update={"use_proxy": True}
    )
    assert await PanSouFallbackSlot(tmp_config).search("Movie") == results


async def test_pansou_connection_error_raises_pansou_unreachable(
    tmp_config: AppConfig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        slot = PanSouPrimarySlot(tmp_config, client=client)
        with pytest.raises(PanCliError) as exc:
            await slot.search("Movie")
        health = await slot.health_check()
    assert exc.value.code == ErrorCode.PANSOU_UNREACHABLE
    assert exc.value.retryable is True
    assert health == (False, "connection refused")

    class TimedOutBackend:
        returncode = None

        async def communicate(self, payload=None):
            if payload is not None:
                raise TimeoutError
            return b"", None

        def kill(self):
            self.returncode = 1

    child = TimedOutBackend()

    async def launch(*args, **kwargs):
        return child

    monkeypatch.setattr("asyncio.create_subprocess_exec", launch)
    local = PanSouPrimarySlot(tmp_config)
    with pytest.raises(PanCliError) as exc:
        await local.search("Movie")
    assert exc.value.code == ErrorCode.PANSOU_UNREACHABLE
    assert child.returncode == 1

    async def missing(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr("asyncio.create_subprocess_exec", missing)
    monkeypatch.setenv("PAN_CLI_PANSOU_BINARY", str(tmp_path / "missing-pansou"))
    ok, detail = await local.health_check()
    assert not ok and "missing-pansou" in detail


def _write_plugin(
    path: Path,
    *,
    name: str = "movie_yaml",
    enabled: bool = True,
    priority: int = 75,
    method: str = "GET",
    domains: list[str] | None = None,
    custom_link_regex: str | None = None,
) -> Path:
    path.write_text(
        yaml.safe_dump(
            {
                "name": name,
                "enabled": enabled,
                "priority": priority,
                "use_proxy": False,
                "domains": domains or ["https://movie.test"],
                "search": {
                    "url": "{domain}/catalog?kw={keyword}",
                    "method": method,
                    "item_selector": ".item",
                    "title_selector": "a::text",
                    "detail_url_selector": "a::attr(href)",
                    "max_details": 1,
                },
                "detail": {"content_selector": ".download", "custom_link_regex": custom_link_regex},
            }
        ),
        encoding="utf-8",
    )
    return path


async def test_yaml_slot_parses_list_and_detail_with_builtin_extractor(tmp_path: Path):
    definition = _write_plugin(
        tmp_path / "movie.yaml", domains=["https://unavailable.test", "https://movie.test/"]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "unavailable.test":
            return httpx.Response(502)
        assert request.url.host == "movie.test"
        if request.url.path == "/catalog":
            assert request.url.query == b"kw=%E7%94%B5%E5%BD%B1%20%26%20TV"
            return httpx.Response(
                200,
                text='<div class="item"><a href="detail/1"><b>电影</b> 4K</a></div>'
                '<div class="item"><a href="detail/2">下一条</a></div>',
            )
        assert request.url.path == "/detail/1"
        return httpx.Response(
            200,
            text='<div class="download"><a href="https://pan.baidu.com/s/1movie">网盘</a>'
            '提取码 b123</div><a href="https://pan.quark.cn/s/not-in-selected-region">忽略</a>',
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results = await YamlSearchSlot(definition, AppConfig(), client=client).search("电影 & TV")
    (candidate,) = results
    assert candidate.source == "movie_yaml"
    assert candidate.source_title == "电影 4K"
    assert candidate.share_url == "https://pan.baidu.com/s/1movie"
    assert candidate.passcode == "b123"
    assert candidate.page_url == "https://movie.test/detail/1"

    json_yaml = tmp_path / "json_slot.yaml"
    json_yaml.write_text(
        yaml.safe_dump(
            {
                "name": "json_yaml",
                "enabled": True,
                "domains": ["https://api.test"],
                "search": {
                    "url": "{domain}/search?q={keyword}",
                    "mode": "json",
                    "items_path": "data.items",
                    "title_field": "name",
                    "url_field": "link",
                    "passcode_field": "pwd",
                },
                "detail": {"content_selector": "body"},
            }
        ),
        encoding="utf-8",
    )

    def serve_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "items": [
                        {
                            "name": "测试电影 4K",
                            "link": "https://pan.baidu.com/s/1j123",
                            "pwd": "J123",
                        }
                    ]
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve_json)) as client:
        json_results = await YamlSearchSlot(json_yaml, AppConfig(), client=client).search(
            "测试电影"
        )
    assert [(item.source, item.share_url, item.passcode) for item in json_results] == [
        ("json_yaml", "https://pan.baidu.com/s/1j123", "J123")
    ]


async def test_yaml_slot_supports_custom_link_regex(tmp_path: Path):
    definition = _write_plugin(
        tmp_path / "movie.yaml",
        method="POST",
        custom_link_regex=r'link="(?P<url>https://[^" ]+)";code="(?P<passcode>[a-z0-9]{4})"',
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/catalog":
            assert request.method == "POST"
            return httpx.Response(200, text='<div class="item"><a href="/detail/1">Movie</a></div>')
        assert request.method == "GET"
        return httpx.Response(
            200,
            text='<div class="download">https://pan.baidu.com/s/1ignored'
            '<script>link="https://pan.quark.cn/s/movie";code="q123"</script></div>',
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results = await YamlSearchSlot(definition, AppConfig(), client=client).search("Movie")
    (candidate,) = results
    assert candidate.source == "movie_yaml"
    assert candidate.share_url == "https://pan.quark.cn/s/movie"
    assert candidate.drive_type == "quark"
    assert candidate.passcode == "q123"


async def test_build_slot_http_client_respects_use_proxy_isolation(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HTTP_PROXY", "http://environment-proxy.test:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://environment-proxy.test:8080")
    config = AppConfig()
    config.network.proxy_url = "http://explicit-proxy.test:8081"

    real_client = httpx.AsyncClient
    proxy_options = []

    def record_options(**kwargs):
        proxy_options.append(kwargs.pop("proxy", None))
        return real_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", record_options)
    transport = httpx.MockTransport(lambda request: httpx.Response(200))
    async with build_slot_http_client(config, transport=transport) as direct:
        assert direct.trust_env is False
        assert (await direct.get("http://movie.test")).status_code == 200
    async with build_slot_http_client(config, use_proxy=True, transport=transport) as proxied:
        assert proxied.trust_env is False
    config.network.proxy_url = None
    async with build_slot_http_client(config, use_proxy=True, transport=transport) as no_proxy:
        assert no_proxy.trust_env is False
    assert proxy_options == [None, "http://explicit-proxy.test:8081", None]


def test_load_slots_loads_yaml_and_custom_py_sorted_by_priority(tmp_path: Path):
    yaml_dir = tmp_path / "yaml"
    custom_dir = tmp_path / "custom"
    yaml_dir.mkdir()
    custom_dir.mkdir()
    _write_plugin(yaml_dir / "active.yaml")
    _write_plugin(yaml_dir / "inactive.yaml", name="inactive", enabled=False, priority=500)
    _write_plugin(yaml_dir / "template.yaml.example", name="template", priority=500)
    (custom_dir / "custom_movie.py").write_text(
        "from pan_cli.slots.base import SearchSlot\n\n"
        "class CustomMovieSlot(SearchSlot):\n"
        "    name = 'custom_movie'\n"
        "    priority = 150\n"
        "    async def search(self, keyword, limit=20):\n"
        "        return []\n",
        encoding="utf-8",
    )
    config = AppConfig()
    config.slots["wpzyz"].enabled = False
    slots = load_slots(config, plugins_dir=tmp_path, include_fallback=True)

    assert [slot.name for slot in slots] == [
        "custom_movie",
        "sidhub",
        "pansou_primary",
        "cinemafan",
        "movie_yaml",
        "pansou_fallback",
    ]
