"""Contract tests for Phase 0 skeleton: sandbox path guard, config loading, and JSON envelope."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pan_cli.config import load_config, resolve_baidu_sandbox_path
from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.main import app


@pytest.mark.parametrize(
    ("raw_path", "expected"),
    [
        ("/apps/bdpan/影视仓/电影", "/apps/bdpan/影视仓/电影"),
        ("/影视仓/电影", "/apps/bdpan/影视仓/电影"),
        ("影视仓/剧集/", "/apps/bdpan/影视仓/剧集"),
        ("/apps/bdpan", "/apps/bdpan"),
    ],
)
def test_resolve_baidu_sandbox_path_accepts_and_normalizes_valid_paths(
    raw_path: str, expected: str
) -> None:
    assert resolve_baidu_sandbox_path(raw_path) == expected


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "   ",
        "/apps/other/movies",
        "/我的资源/电影",
        "/apps/bdpan/../secret",
        "影视仓/../../etc",
    ],
)
def test_resolve_baidu_sandbox_path_rejects_escape(bad_path: str) -> None:
    with pytest.raises(PanCliError) as exc_info:
        resolve_baidu_sandbox_path(bad_path)
    assert exc_info.value.code == ErrorCode.PATH_OUT_OF_SANDBOX


def test_load_config_reads_yaml_and_env_overrides(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "funnel:\n  default_inspect_limit: 5\n  per_drive_concurrency: 1\n",
        encoding="utf-8",
    )
    env_file = tmp_path / ".env"
    env_file.write_text('QUARK_COOKIE="test_cookie_value"\n', encoding="utf-8")

    cfg = load_config(cfg_file, env_file=env_file)
    assert cfg.funnel.default_inspect_limit == 5
    assert cfg.funnel.per_drive_concurrency == 1
    assert cfg.get_quark_cookie() == "test_cookie_value"


def test_load_config_missing_explicit_file_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(PanCliError) as exc_info:
        load_config(tmp_path / "nonexistent.yaml")
    assert exc_info.value.code == ErrorCode.CONFIG_ERROR


def test_cli_global_error_interceptor_outputs_strict_json_envelope(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["doctor", "--config", str(tmp_path / "missing.yaml"), "--json"],
    )
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["command"] == "doctor"
    assert payload["data"] is None
    assert payload["error"]["code"] == "CONFIG_ERROR"
    assert "elapsed_ms" in payload["meta"]
