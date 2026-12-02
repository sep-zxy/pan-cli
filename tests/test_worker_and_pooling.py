from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from pan_cli import worker
from pan_cli.config import QuarkDriveConfig, load_config
from pan_cli.drives.quark_web import QuarkDriveAdapter


def test_partial_slots_config_preserves_pansou_primary(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "slots:\n  sidhub: {enabled: false}\n  cinemafan: {enabled: false}\n",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.slots["sidhub"].enabled is False
    assert cfg.slots["cinemafan"].enabled is False
    assert cfg.slots["pansou_primary"].enabled is True
    assert cfg.slots["pansou_primary"].priority == 90


async def test_quark_session_scope_reuses_client_and_share_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_clients = 0
    token_calls = 0
    root_calls = 0
    original = httpx.AsyncClient

    def serve(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls, root_calls
        if request.url.path.endswith("/share/sharepage/token"):
            token_calls += 1
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"stoken": "tok"}})
        fid = request.url.params.get("pdir_fid")
        if fid == "0":
            root_calls += 1
            items = [{"fid": "dir1", "file_name": "Season 01", "dir": True, "size": 0}]
        else:
            items = [
                {"fid": "ep1", "file_name": "Show.S01E01.2160p.mkv", "dir": False, "size": 1000}
            ]
        return httpx.Response(200, json={"status": 200, "code": 0, "data": {"list": items}})

    def build(**kwargs: object) -> httpx.AsyncClient:
        nonlocal created_clients
        created_clients += 1
        return original(transport=httpx.MockTransport(serve), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", build)
    adapter = QuarkDriveAdapter(QuarkDriveConfig(), "cookie=ok")
    async with adapter.session_scope():
        root = await adapter.inspect_share("https://pan.quark.cn/s/abc123")
        sub = await adapter.inspect_share("https://pan.quark.cn/s/abc123", sub_dir="/Season 01")

    assert len(root.files) == 1 and root.files[0].is_dir
    assert len(sub.files) == 1 and sub.files[0].is_video
    assert created_clients == 1
    assert token_calls == 1
    assert root_calls == 1


async def test_worker_handles_ping_and_invalid_command(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("pansou:\n  base_url: ''\n", encoding="utf-8")
    async with worker._WorkerState(str(cfg_file)) as state:
        pong = await worker._handle_line(state, json.dumps({"id": "1", "command": "ping"}))
        bad = await worker._handle_line(state, json.dumps({"id": "2", "command": "unknown"}))

    assert pong["id"] == "1"
    assert pong["envelope"]["ok"] is True
    assert pong["envelope"]["data"] == {"ready": True}
    assert bad["id"] == "2"
    assert bad["envelope"]["ok"] is False
    assert bad["envelope"]["error"]["code"] == "INVALID_ARGUMENT"
