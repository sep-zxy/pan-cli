"""Opt-in environment probes and offline skill/CLI contract verification."""

import os
import re
import shlex
import subprocess
import sysconfig
from pathlib import Path

import pytest

from pan_cli.models import CliEnvelope, DoctorData, SearchData

pytestmark = pytest.mark.integration

_ROOT = Path(__file__).resolve().parents[1]
_SKILL = _ROOT / "skills" / "pan-media-manager" / "SKILL.md"
_CLI = Path(sysconfig.get_path("scripts")) / ("pan-cli.exe" if os.name == "nt" else "pan-cli")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(_CLI), *args],
        cwd=_ROOT,
        env={
            **os.environ,
            "PYTHONIOENCODING": "utf-8",
            "NO_COLOR": "1",
            "_TYPER_FORCE_DISABLE_TERMINAL": "1",
            "COLUMNS": "120",
        },
        capture_output=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )


def _require_live_environment() -> None:
    if os.environ.get("PAN_CLI_RUN_E2E") != "1":
        pytest.fail(
            "请准备 PanSou 和已启用的网盘凭证，设置 PAN_CLI_RUN_E2E=1 后手动运行集成测试。",
            pytrace=False,
        )


def _run_json_command(command: str, *args: str) -> CliEnvelope:
    result = _run_cli(command, *args, "--json")
    assert result.stdout.strip(), f"{command} 未输出 JSON，退出码 {result.returncode}"
    envelope = CliEnvelope.model_validate_json(result.stdout)
    assert envelope.command == command
    assert result.returncode == 0 and envelope.ok, envelope.error
    assert envelope.error is None
    return envelope


def test_integration_doctor_live_environment():
    _require_live_environment()
    data = DoctorData.model_validate(_run_json_command("doctor").data)
    assert data.pansou.ok, data.pansou.detail
    assert data.drives, "请至少启用一个网盘适配器以执行实测。"
    failures = [check.name for check in data.drives.values() if not check.ok]
    assert not failures, f"请检查 {', '.join(failures)} 的凭证或本地工具。"


def test_integration_search_movie_live():
    _require_live_environment()
    keyword = "唐人街探案3"
    envelope = _run_json_command("search", keyword, "--limit", "3")
    data = SearchData.model_validate(envelope.data)
    assert data.query == keyword
    assert envelope.meta.session_id
    assert data.summary.inspected <= 3


def test_integration_skill_commands_match_cli_help():
    skill_text = _SKILL.read_text(encoding="utf-8")
    examples = [shlex.split(example) for example in re.findall(r"`pan-cli ([^`\n]+)`", skill_text)]
    documented: dict[tuple[str, ...], set[str]] = {}
    for tokens in examples:
        if tokens[0] == "sources" and len(tokens) > 1 and not tokens[1].startswith("-"):
            cmd_path = ("sources", tokens[1])
            args = tokens[2:]
        else:
            cmd_path = (tokens[0],)
            args = tokens[1:]
        documented.setdefault(cmd_path, set()).update(arg for arg in args if arg.startswith("--"))

    assert {
        ("search",),
        ("inspect",),
        ("save",),
        ("ls",),
        ("doctor",),
        ("sources", "sync"),
    } <= documented.keys()
    root_help = _run_cli("--help")
    assert root_help.returncode == 0, root_help.stderr
    root_help_text = _ANSI_RE.sub("", root_help.stdout)
    for cmd_path, options in documented.items():
        assert re.search(rf"\b{re.escape(cmd_path[0])}\b", root_help_text), cmd_path
        result = _run_cli(*cmd_path, "--help")
        assert result.returncode == 0, result.stderr
        help_options = set(re.findall(r"--[a-z][a-z0-9-]*", _ANSI_RE.sub("", result.stdout)))
        assert options <= help_options, (
            f"{' '.join(cmd_path)} 缺少参数 {sorted(options - help_options)}"
        )
