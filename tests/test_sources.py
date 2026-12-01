from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from pan_cli.config import AppConfig
from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.slots.pansou import PanSouPrimarySlot
from pan_cli.sources import (
    SourcesRegistry,
    add_source,
    load_registry,
    save_registry,
    set_source_enabled,
    sync_sources,
)


def _mock_github() -> httpx.AsyncClient:
    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/commits/main"):
            return httpx.Response(200, json={"sha": "abc123def"})
        if request.url.path.endswith("/contents/plugin"):
            return httpx.Response(
                200,
                json=[
                    {"type": "dir", "name": "qiwei"},
                    {"type": "dir", "name": "deadsite"},
                ],
            )
        assert request.url.path.endswith("/docker-compose.yml")
        return httpx.Response(200, text="    environment:\n      - CHANNELS=yunpanx,deadtg\n")

    return httpx.AsyncClient(transport=httpx.MockTransport(serve))


async def test_sync_sources_deduplicates_probes_and_saves_registry(
    tmp_config: AppConfig, tmp_path: Path
) -> None:
    registry_path = tmp_path / "sources_registry.json"

    async def fake_probe(*, kind: str, name: str, keywords: list[str]):
        assert keywords == ["唐人街探案"]
        if name in {"qiwei", "yunpanx"}:
            return True, ["baidu", "quark"], 12, 320
        return False, [], 0, 500

    async with _mock_github() as client:
        result = await sync_sources(
            tmp_config,
            registry_path=registry_path,
            plugins_dir=tmp_path / "plugins",
            probe_keywords=["唐人街探案"],
            client=client,
            probe_fn=fake_probe,
        )

    assert result["synced"] is True
    assert result["upstream_commit"] == "abc123def"
    assert result["enabled_plugins"] == ["qiwei"]
    assert result["enabled_channels"] == ["yunpanx"]

    saved = load_registry(registry_path)
    assert [p.name for p in saved.plugins if p.enabled] == ["qiwei"]
    assert [c.name for c in saved.channels if c.enabled] == ["yunpanx"]


async def test_sync_sources_if_stale_skips_when_fresh(
    tmp_config: AppConfig, tmp_path: Path
) -> None:
    registry_path = tmp_path / "sources_registry.json"
    fresh = SourcesRegistry(
        last_synced_at=datetime.now(UTC).isoformat(timespec="seconds"),
        ttl_hours=168,
    )
    save_registry(fresh, registry_path)

    skipped = await sync_sources(tmp_config, registry_path=registry_path, if_stale=True)
    assert skipped["skipped"] is True
    assert skipped["reason"] == "registry_fresh"

    expired = SourcesRegistry(
        last_synced_at=(datetime.now(UTC) - timedelta(hours=200)).isoformat(timespec="seconds"),
        ttl_hours=168,
    )
    save_registry(expired, registry_path)

    async def fake_probe(*, kind: str, name: str, keywords: list[str]):
        return True, ["quark"], 3, 200

    async with _mock_github() as client:
        resynced = await sync_sources(
            tmp_config,
            registry_path=registry_path,
            if_stale=True,
            client=client,
            probe_fn=fake_probe,
        )
    assert resynced["skipped"] is False
    assert resynced["synced"] is True


async def test_add_source_deduplicates_plugins_channels_and_sites(
    tmp_config: AppConfig, tmp_path: Path
) -> None:
    registry_path = tmp_path / "sources_registry.json"

    async def ok_probe(*, kind: str, name: str, keywords: list[str]):
        return True, ["quark"], 4, 150

    added_p = await add_source(
        tmp_config,
        kind="plugin",
        name="quark4k",
        registry_path=registry_path,
        probe_fn=ok_probe,
    )
    dup_p = await add_source(
        tmp_config,
        kind="plugin",
        name="QUARK4K",
        registry_path=registry_path,
        probe_fn=ok_probe,
    )
    assert added_p["added"] is True
    assert dup_p["duplicate"] is True

    added_c = await add_source(
        tmp_config,
        kind="channel",
        name="@yunpanx",
        registry_path=registry_path,
        probe_fn=ok_probe,
    )
    dup_c = await add_source(
        tmp_config,
        kind="channel",
        name="yunpanx",
        registry_path=registry_path,
        probe_fn=ok_probe,
    )
    assert added_c["added"] is True and added_c["entry"]["name"] == "yunpanx"
    assert dup_c["duplicate"] is True

    added_s = await add_source(
        tmp_config,
        kind="site",
        name="json_site",
        domain="https://www.DemoPan.com/",
        search_url="{domain}/api?q={keyword}",
        mode="json",
        registry_path=registry_path,
        plugins_dir=tmp_path / "plugins",
        probe=False,
    )
    dup_s = await add_source(
        tmp_config,
        kind="site",
        name="another_alias",
        domain="http://demopan.com",
        search_url="{domain}/api?q={keyword}",
        registry_path=registry_path,
        plugins_dir=tmp_path / "plugins",
        probe=False,
    )
    assert added_s["added"] is True
    assert dup_s["duplicate"] is True

    toggled = set_source_enabled("quark4k", enabled=False, registry_path=registry_path)
    assert toggled["enabled"] is False
    assert load_registry(registry_path).enabled_primary_plugins() == []


async def test_add_source_site_rolls_back_on_empty_probe(
    tmp_config: AppConfig, tmp_path: Path
) -> None:
    registry_path = tmp_path / "sources_registry.json"

    def empty_site(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<div class='empty'>no links</div>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(empty_site)) as client:
        with pytest.raises(PanCliError) as exc:
            await add_source(
                tmp_config,
                kind="site",
                name="bad_site",
                domain="https://empty.example",
                search_url="{domain}/s?q={keyword}",
                registry_path=registry_path,
                plugins_dir=tmp_path / "plugins",
                probe=True,
                client=client,
            )
    assert exc.value.code == ErrorCode.SLOT_ERROR
    assert not (tmp_path / "plugins" / "yaml" / "bad_site.yaml").exists()


async def test_pansou_primary_loads_curated_plugins_from_registry(
    tmp_config: AppConfig, tmp_path: Path
) -> None:
    registry_path = Path(tmp_config.pansou.sources_registry_path)
    save_registry(
        SourcesRegistry.model_validate(
            {
                "plugins": [
                    {
                        "name": "quark4k",
                        "enabled": True,
                        "quality_score": 95,
                        "last_valid_count": 10,
                    },
                    {"name": "yingso", "enabled": True, "quality_score": 85, "last_valid_count": 5},
                    {"name": "disabled_src", "enabled": False, "quality_score": 99},
                ]
            }
        ),
        registry_path,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["plugins"] == ["quark4k", "yingso"]
        return httpx.Response(200, json={"code": 0, "data": {"merged_by_type": {}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await PanSouPrimarySlot(tmp_config, client=client).search("唐人街探案")
