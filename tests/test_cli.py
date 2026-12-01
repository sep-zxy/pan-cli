import json
from collections.abc import Sequence

import pytest
from typer.testing import CliRunner

from conftest import FakeDriveAdapter, FakeSearchSlot
from pan_cli import commands, main
from pan_cli.config import AppConfig
from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.models import RemoteFile, ShareInspection, TransferResult
from pan_cli.session_db import SessionStore
from pan_cli.slots.base import RawCandidate, SearchSlot

URL = "https://pan.quark.cn/s/movie1"
DEST = "/影视仓/电影"
ROOT = f"{DEST}/Initial Name"
TITLE = "唐人街探案3"
VIDEO = RemoteFile(
    fsid="vid", name=f"{TITLE}.2021.2160p.mkv", is_video=True, size_bytes=8 * 1024**3
)
JUNK = RemoteFile(fsid="ad", name="请关注.txt", size_bytes=20)


def _setup(
    monkeypatch: pytest.MonkeyPatch,
    config: AppConfig,
    adapter: FakeDriveAdapter,
    *,
    slots: Sequence[SearchSlot] = (),
    baidu: FakeDriveAdapter | None = None,
) -> None:
    monkeypatch.setattr(main, "load_config", lambda _: config)
    drives = {"quark": adapter}
    if baidu is not None:
        drives["baidu"] = baidu
    monkeypatch.setattr(commands, "build_default_adapters", lambda _: drives)
    monkeypatch.setattr(commands, "load_slots", lambda *args, **kwargs: slots)


def _invoke(*args: str, ok: bool = True) -> dict:
    result = CliRunner().invoke(main.app, [*args, "--json"])
    assert result.exit_code == (0 if ok else 1), result.output
    body = json.loads(result.stdout)
    assert set(body) == {"ok", "command", "data", "error", "meta"}
    assert body["ok"] is ok and body["command"] == args[0]
    return body


def _seed(config: AppConfig) -> str:
    from pan_cli.core.normalizer import deduplicate_and_score

    raw = RawCandidate(source="sidhub", source_title=TITLE, share_url=URL, drive_type="quark")
    store = SessionStore(config.resolved_db_path())
    return store.create_session(
        query=TITLE, drive_filter="quark", candidates=deduplicate_and_score([raw], query=TITLE)
    )


def test_cli_search_and_search_more_json_envelope(tmp_config: AppConfig, monkeypatch):
    raw = [
        RawCandidate(
            source="sidhub",
            source_title=TITLE,
            drive_type="quark",
            share_url=f"https://pan.quark.cn/s/movie{index}",
        )
        for index in (1, 2)
    ]
    _setup(
        monkeypatch, tmp_config, FakeDriveAdapter(), slots=[FakeSearchSlot("sidhub", results=raw)]
    )

    result = _invoke("search", TITLE, "--limit", "1")
    session_id = result["meta"]["session_id"]
    assert session_id.startswith("sess_")
    assert result["data"]["candidates"][0]["id"] == "c1"
    assert result["data"]["summary"]["remaining_uninspected"] == 1

    def unexpected_load(*args, **kwargs):
        raise AssertionError("--more must reuse the existing queue")

    monkeypatch.setattr(commands, "load_slots", unexpected_load)
    result = _invoke("search", "--more", session_id)
    assert result["meta"]["session_id"] == session_id
    assert result["data"]["candidates"][0]["id"] == "c2"


def test_cli_search_rejects_missing_or_conflicting_args(tmp_config: AppConfig, monkeypatch):
    _setup(monkeypatch, tmp_config, FakeDriveAdapter())
    for args in [(), (TITLE, "--more", "sess_example"), (TITLE, "--more", " ")]:
        result = _invoke("search", *args, ok=False)
        assert result["error"]["code"] == "INVALID_ARGUMENT"
        assert result["data"] is None


def test_cli_inspect_drills_subdir_from_latest_session(tmp_config: AppConfig, monkeypatch):
    session_id = _seed(tmp_config)
    adapter = FakeDriveAdapter(
        inspections={
            f"{URL}|/Season 01": ShareInspection(
                share_url=URL,
                drive="quark",
                sub_dir="/Season 01",
                files=[VIDEO],
                total_size_bytes=VIDEO.size_bytes,
                video_count=1,
            )
        }
    )
    _setup(monkeypatch, tmp_config, adapter)

    result = _invoke("inspect", "c1", "--dir", "/Season 01")
    assert result["meta"]["session_id"] == session_id
    assert result["data"]["sub_dir"] == "/Season 01"
    assert result["data"]["files"] == [VIDEO.model_dump()]


def test_cli_save_dry_run_skips_transfer_and_reports_post_save_plan(
    tmp_config: AppConfig, monkeypatch
):
    session_id = _seed(tmp_config)
    folder = RemoteFile(fsid="folder", name="Initial Name", is_dir=True)
    adapter = FakeDriveAdapter(
        inspections={
            URL: ShareInspection(share_url=URL, drive="quark", files=[folder], has_subdirs=True),
            f"{URL}|/Initial Name": ShareInspection(
                share_url=URL, drive="quark", files=[VIDEO, JUNK], sub_dir="/Initial Name"
            ),
        },
        dirs={ROOT: [RemoteFile(fsid="old", name="existing.txt")]},
    )
    _setup(monkeypatch, tmp_config, adapter)

    result = _invoke(
        "save", "c1", "--dest", DEST, "--clean", "--rename", "Test (2024)", "--dry-run"
    )
    assert result["meta"]["session_id"] == session_id
    assert result["data"]["status"] == "dry_run"
    assert result["data"]["post_save"]["cleaned_files"] == [JUNK.name]
    assert result["data"]["post_save"]["renamed_to"] == "Test (2024)"
    assert adapter.transfer_calls == adapter.deleted_paths == adapter.renamed_calls == []


def test_cli_save_executes_transfer_and_post_save(tmp_config: AppConfig, monkeypatch):
    _seed(tmp_config)
    transfer = TransferResult(
        status="completed",
        drive="quark",
        dest_dir=DEST,
        saved_root_path=ROOT,
        saved_files=[f"{ROOT}/{file.name}" for file in (VIDEO, JUNK)],
    )
    adapter = FakeDriveAdapter(transfer_result=transfer, dirs={ROOT: [VIDEO, JUNK]})
    _setup(monkeypatch, tmp_config, adapter)

    result = _invoke("save", "c1", "--dest", DEST, "--clean", "--rename", "Test (2024)")
    data = result["data"]
    assert data["status"] == "completed"
    assert data["saved_root_path"] == f"{DEST}/Test (2024)"
    assert data["saved_files"] == [f"{DEST}/Test (2024)/{VIDEO.name}"]
    assert data["post_save"] == {
        "cleaned_files": [JUNK.name],
        "skipped_clean_reason": None,
        "renamed_from": "Initial Name",
        "renamed_to": "Test (2024)",
    }


def test_cli_ls_outputs_directory_entries(tmp_config: AppConfig, monkeypatch):
    _setup(monkeypatch, tmp_config, FakeDriveAdapter(dirs={DEST: [VIDEO]}))

    result = _invoke("ls", "--drive", "quark", "--path", DEST)
    assert result["data"] == {"drive": "quark", "path": DEST, "files": [VIDEO.model_dump()]}


def test_cli_doctor_aggregates_pansou_drives_and_slots(tmp_config: AppConfig, monkeypatch):
    class DownSlot(FakeSearchSlot):
        async def health_check(self) -> tuple[bool, str]:
            return False, "host unavailable"

    class MissingDrive(FakeDriveAdapter):
        async def check_auth(self):
            raise PanCliError(ErrorCode.BDPAN_NOT_FOUND, "bdpan missing")

    slots = [FakeSearchSlot("pansou_primary"), DownSlot("sidhub")]
    _setup(monkeypatch, tmp_config, FakeDriveAdapter(), slots=slots, baidu=MissingDrive("baidu"))

    result = _invoke("doctor")["data"]
    assert result["pansou"] == {"name": "pansou_primary", "ok": True, "detail": "ok"}
    assert result["drives"]["quark"]["ok"] is True
    assert result["drives"]["baidu"]["ok"] is False
    assert "BDPAN_NOT_FOUND" in result["drives"]["baidu"]["detail"]
    assert {item["name"]: item["ok"] for item in result["slots"]} == {
        "pansou_primary": True,
        "sidhub": False,
    }

    class AuthDrive:
        def __init__(self, config):
            pass

        async def authorize(self, confirmed: bool):
            if not confirmed:
                return {"status": "confirmation_required"}
            return {
                "status": "authorization_required",
                "auth_url": "https://pan.baidu.com/union/oauth/authorize?state=example",
            }

    class QuarkAuthDrive:
        def __init__(self, config, cookie):
            pass

        async def authorize(self, **kwargs):
            return {
                "status": "authorization_required",
                "token": "qr_tok",
                "qr_url": "https://su.quark.cn/4_eMHBJ?token=qr_tok",
            }

    monkeypatch.setattr(main, "BaiduDriveAdapter", AuthDrive)
    monkeypatch.setattr(main, "QuarkDriveAdapter", QuarkAuthDrive)
    assert _invoke("auth", "baidu")["data"] == {"status": "confirmation_required"}
    authorization = _invoke("auth", "baidu", "--confirmed")["data"]
    assert authorization["status"] == "authorization_required"
    assert authorization["auth_url"].startswith("https://pan.baidu.com/")
    assert _invoke("auth", "quark")["data"]["status"] == "authorization_required"
    assert _invoke("auth", "other", ok=False)["error"]["code"] == "INVALID_ARGUMENT"
