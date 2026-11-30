from __future__ import annotations

import hashlib
import io
import json
import os
import zipfile
from pathlib import Path

import httpx
import pytest

from pan_cli import runtime
from pan_cli.config import BaiduDriveConfig
from pan_cli.drives import baidu_bdpan
from pan_cli.drives.baidu_bdpan import BaiduDriveAdapter
from pan_cli.errors import ErrorCode, PanCliError

_SHARE = "https://pan.baidu.com/s/1sample"
_LIBRARY = "/apps/bdpan/影视仓"
_DEST = f"{_LIBRARY}/电影"


class FakeRunner:
    def __init__(self, *responses: object) -> None:
        self.responses = iter(responses)
        self.commands: list[tuple[str, ...]] = []

    async def __call__(self, *command: str) -> tuple[int, str, str]:
        self.commands.append(command)
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, tuple):
            return response
        return 0, json.dumps(response, ensure_ascii=False), ""


async def test_check_auth_handles_success_and_missing_binary(tmp_path: Path, monkeypatch):
    runner = FakeRunner(
        {"authenticated": True, "has_valid_token": True, "username": "tester"},
        (1, "", "not logged in"),
        FileNotFoundError("bdpan"),
    )
    adapter = BaiduDriveAdapter(BaiduDriveConfig(bdpan_bin="custom-bdpan"), runner=runner)

    auth = await adapter.check_auth()
    assert runner.commands[0] == ("custom-bdpan", "whoami", "--json")
    assert auth.authenticated is True
    assert auth.account == "tester"
    assert (await adapter.check_auth()).authenticated is False
    with pytest.raises(PanCliError) as exc:
        await adapter.check_auth()
    assert exc.value.code == ErrorCode.BDPAN_NOT_FOUND

    project_bin = tmp_path / "build" / "bdpan"
    project_bin.mkdir(parents=True)
    executable = project_bin / ("bdpan.exe" if os.name == "nt" else "bdpan")
    executable.touch()
    executable.chmod(0o700)
    monkeypatch.setattr(baidu_bdpan, "_PROJECT_ROOT", tmp_path)
    commands = FakeRunner(
        {"authenticated": True},
        {"authenticated": True},
        {"authenticated": True},
        {"authenticated": True},
        {"authenticated": True},
        {"authenticated": True},
        FileNotFoundError("bdpan"),
    )

    class SuccessfulProcess:
        returncode = 0

        def __init__(self, stdout: str, stderr: str) -> None:
            self.stdout = stdout
            self.stderr = stderr

        async def communicate(self):
            return self.stdout.encode(), self.stderr.encode()

    async def launch(*command, **options):
        _, stdout, stderr = await commands(*command)
        return SuccessfulProcess(stdout, stderr)

    monkeypatch.setattr("asyncio.create_subprocess_exec", launch)
    monkeypatch.setenv("PAN_CLI_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(runtime.platform, "system", lambda: "Windows")
    monkeypatch.setattr(runtime.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(runtime.shutil, "which", lambda program: str(tmp_path / "on-path-bdpan"))

    binary = b"fake-bdpan"
    binary_sha256 = hashlib.sha256(binary).hexdigest()
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("bdpan/bdpan.exe", binary)
        archive.writestr("bdpan/checksums.txt", f"{binary_sha256}  bdpan.exe\n")
    package_bytes = package.getvalue()
    archive_sha256 = hashlib.sha256(package_bytes).hexdigest()
    monkeypatch.setitem(
        runtime._BDPAN_PACKAGES, ("windows", "amd64"), ("win", archive_sha256, binary_sha256)
    )

    response_bytes = b"unexpected archive"
    archive_path = "/issue/netdisk/ai-bdpan/win/3.9.0/bdpan-3.9.0-windows-amd64.zip"
    redirect = "https://unapproved.test/artifact.zip"

    def official_download(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if request.url == f"https://issuecdn.baidupcs.com{archive_path}":
            return httpx.Response(302, headers={"Location": redirect})
        assert request.url == redirect
        assert request.url.host == "9ed0106b2938aa9f-3e7b593ec15acf94.jomoxc.com"
        return httpx.Response(200, content=response_bytes)

    real_client = httpx.Client

    def mock_client(**kwargs):
        return real_client(transport=httpx.MockTransport(official_download), **kwargs)

    monkeypatch.setattr(httpx, "Client", mock_client)
    default = BaiduDriveAdapter(BaiduDriveConfig())
    assert (await default.check_auth()).authenticated
    explicit = BaiduDriveAdapter(BaiduDriveConfig(bdpan_bin="other-bdpan"))
    assert (await explicit.check_auth()).authenticated
    executable.unlink()
    assert (await default.check_auth()).authenticated
    monkeypatch.setattr(runtime.shutil, "which", lambda program: None)
    portable = tmp_path / "cache" / "bdpan" / "3.9.0" / "windows-amd64" / "bdpan.exe"
    with pytest.raises(PanCliError) as missing:
        await default.check_auth()
    assert missing.value.code == ErrorCode.BDPAN_NOT_FOUND
    assert not portable.exists()
    redirect = "http://issuecdn.baidupcs.com" + archive_path
    with pytest.raises(PanCliError) as insecure:
        await default.check_auth()
    assert insecure.value.code == ErrorCode.BDPAN_NOT_FOUND
    assert not portable.exists()
    redirect = f"https://issuecdn.baidupcs.com{archive_path}"
    with pytest.raises(PanCliError) as loop:
        await default.check_auth()
    assert loop.value.code == ErrorCode.BDPAN_NOT_FOUND
    assert not portable.exists()
    redirect = "https://9ed0106b2938aa9f-3e7b593ec15acf94.jomoxc.com:9082/artifact.zip"
    with pytest.raises(PanCliError) as bad_checksum:
        await default.check_auth()
    assert bad_checksum.value.code == ErrorCode.BDPAN_NOT_FOUND
    assert not portable.exists()
    response_bytes = package_bytes
    assert (await default.check_auth()).authenticated
    assert portable.read_bytes() == binary
    response_bytes = b"download not available"
    assert (await default.check_auth()).authenticated
    portable.write_bytes(b"corrupted runtime cached binary")
    response_bytes = package_bytes
    assert (await default.check_auth()).authenticated
    assert portable.read_bytes() == binary
    with pytest.raises(PanCliError) as missing_explicit:
        await BaiduDriveAdapter(BaiduDriveConfig(bdpan_bin="missing")).check_auth()
    assert missing_explicit.value.code == ErrorCode.BDPAN_NOT_FOUND
    assert commands.commands == [
        (binary, "whoami", "--json", "--no-check-update")
        for binary in (
            str(executable),
            "other-bdpan",
            str(tmp_path / "on-path-bdpan"),
            str(portable),
            str(portable),
            str(portable),
            "missing",
        )
    ]

    auth_url = "https://pan.baidu.com/oauth/example?key=placeholder"
    authorization = FakeRunner(
        (2, json.dumps({"code": 2, "data": {"status": "confirmation_required"}}), ""),
        (
            2,
            json.dumps(
                {
                    "code": 2,
                    "data": {
                        "status": "authorization_required",
                        "auth_url": auth_url,
                        "message": "Open the authorization page",
                        "token": "not-for-output",
                    },
                }
            ),
            "",
        ),
        {"code": 0, "data": {"status": "authenticated", "refresh_token": "not-for-output"}},
    )
    cli = BaiduDriveAdapter(BaiduDriveConfig(), runner=authorization)
    assert await cli.authorize() == {"status": "confirmation_required"}
    assert await cli.authorize(confirmed=True) == {
        "status": "authorization_required",
        "auth_url": auth_url,
        "message": "Open the authorization page",
    }
    assert await cli.authorize() == {"status": "authenticated"}
    command = (
        "bdpan",
        "login",
        "--json",
        "--skill-name",
        "baidu-drive",
        "--skill-version",
        "v1.7.8",
        "--auth-flow",
        "cli",
    )
    assert authorization.commands == [command, (*command, "--auth-confirmed"), command]


async def test_inspect_share_parses_files_and_maps_expired_error():
    runner = FakeRunner(
        {
            "code": 0,
            "data": {
                "root_name": "Season 01",
                "files": [
                    {
                        "fs_id": "9223372036854775808",
                        "filename": "Episode 01.MKV",
                        "size": 1000,
                        "isdir": 0,
                        "path": "/Season 01/Episode 01.MKV",
                    },
                    {"fsid": 2, "filename": "Subtitles", "size": 0, "isdir": 1},
                ],
            },
        },
        {"errno": -12, "message": "invalid share"},
    )
    adapter = BaiduDriveAdapter(BaiduDriveConfig(), runner=runner)

    inspection = await adapter.inspect_share(_SHARE, passcode="ab12", sub_dir="/Season 01")
    assert runner.commands[0] == (
        "bdpan",
        "transfer",
        "list",
        _SHARE,
        "-p",
        "ab12",
        "--source-dir",
        "/Season 01",
        "--page",
        "1",
        "--page-size",
        "100",
        "--json",
    )
    assert inspection.root_name == "Season 01"
    assert inspection.sub_dir == "/Season 01"
    assert inspection.total_size_bytes == 1000
    assert inspection.video_count == 1
    assert inspection.has_subdirs is True
    video, directory = inspection.files
    assert video.fsid == "9223372036854775808"
    assert video.path == "/Season 01/Episode 01.MKV"
    assert video.is_video is True
    assert directory.is_dir is True
    with pytest.raises(PanCliError) as exc:
        await adapter.inspect_share(_SHARE)
    assert exc.value.code == ErrorCode.SHARE_EXPIRED


async def test_transfer_enforces_sandbox_before_running_subprocess():
    existing = [
        {"fs_id": 1, "server_filename": "已有目录", "isdir": True},
        {"fs_id": 2, "server_filename": "existing.txt", "isdir": False},
    ]
    runner = FakeRunner(
        existing,
        {
            "status": "completed",
            "saved_path": "我的应用数据/bdpan/影视仓/电影",
            "files": [
                {
                    "name": "电影.mkv",
                    "path": f"{_DEST}/电影.mkv",
                    "saved_path": "我的应用数据/bdpan/影视仓/电影/电影.mkv",
                    "is_dir": False,
                },
                {"name": "docs.txt", "path": f"{_DEST}/docs.txt", "is_dir": True},
                {"path": f"{_DEST}/existing.txt", "is_dir": False},
            ],
        },
        existing,
        {
            "saved_path": "我的应用数据/bdpan/影视仓/电影",
            "files": [{"name": "电影包", "path": f"{_DEST}/电影包", "is_dir": True}],
        },
        existing,
        {
            "status": "completed",
            "saved_root_path": f"{_DEST}/已有目录",
            "saved_files": [f"{_DEST}/已有目录/old.txt"],
        },
        (1, "", "destination not found"),
        {"status": "completed", "saved_files": [f"{_DEST}/unknown.txt"]},
    )
    adapter = BaiduDriveAdapter(BaiduDriveConfig(), runner=runner)

    for unsafe_path in ("/apps/other/hack", "/apps/bdpan/../other/hack"):
        with pytest.raises(PanCliError) as exc:
            await adapter.transfer(_SHARE, unsafe_path)
        assert exc.value.code == ErrorCode.PATH_OUT_OF_SANDBOX
    assert runner.commands == []
    outside = BaiduDriveAdapter(
        BaiduDriveConfig(sandbox_root="/apps/other", library_root="/apps/other/影视仓"),
        runner=runner,
    )
    with pytest.raises(PanCliError) as exc:
        await outside.transfer(_SHARE, "/apps/other/影视仓")
    assert exc.value.code == ErrorCode.PATH_OUT_OF_SANDBOX
    assert runner.commands == []

    result = await adapter.transfer(_SHARE, "/影视仓/电影")
    assert runner.commands[:2] == [
        ("bdpan", "ls", _DEST, "--json"),
        ("bdpan", "transfer", _SHARE, "-d", _DEST, "--json"),
    ]
    assert result.status == "completed"
    assert result.dest_dir == result.saved_root_path == _DEST
    assert result.saved_files == [f"{_DEST}/电影.mkv"]
    directory_result = await adapter.transfer(_SHARE, _DEST)
    assert directory_result.saved_root_path == f"{_DEST}/电影包"
    for _ in range(2):
        unverified = await adapter.transfer(_SHARE, _DEST)
        assert unverified.status == "completed"
        assert unverified.saved_root_path == _DEST
        assert not unverified.saved_files


async def test_transfer_select_passes_fsids_and_handles_submitted_status():
    runner = FakeRunner([], {"status": "submitted", "task_id": 123, "saved_path": _DEST})
    adapter = BaiduDriveAdapter(BaiduDriveConfig(), runner=runner)

    result = await adapter.transfer(_SHARE, _DEST, passcode="ab12", fsids=["11", "22"])

    assert runner.commands == [
        ("bdpan", "ls", _DEST, "--json"),
        (
            "bdpan",
            "transfer",
            "select",
            _SHARE,
            "--fsid",
            "11,22",
            "-d",
            _DEST,
            "--json",
            "-p",
            "ab12",
        ),
    ]
    assert result.status == "submitted"
    assert result.task_id == "123"
    assert result.saved_root_path == _DEST
    assert result.saved_files == []


async def test_list_dir_and_rename_validate_sandbox_and_parse_entries():
    runner = FakeRunner(
        [
            {"fs_id": 123, "server_filename": "movie.mp4", "size": 500, "isdir": False},
            {"fs_id": 456, "server_filename": "Archive.mkv", "size": 0, "isdir": True},
        ],
        {"status": "ok"},
    )
    adapter = BaiduDriveAdapter(BaiduDriveConfig(), runner=runner)

    with pytest.raises(PanCliError) as outside:
        await adapter.list_dir("/apps/other")
    assert outside.value.code == ErrorCode.PATH_OUT_OF_SANDBOX
    with pytest.raises(PanCliError) as outside:
        await adapter.rename("/apps/other", "电影")
    assert outside.value.code == ErrorCode.PATH_OUT_OF_SANDBOX
    for invalid_name in ("next/name", "next\\name", "other..name"):
        with pytest.raises(PanCliError) as invalid:
            await adapter.rename(_DEST, invalid_name)
        assert invalid.value.code == ErrorCode.INVALID_ARGUMENT

    video, archive = await adapter.list_dir("/影视仓/电影")
    assert (video.fsid, video.name, video.size_bytes, video.is_video) == (
        "123",
        "movie.mp4",
        500,
        True,
    )
    assert archive.is_dir is True
    assert archive.is_video is False
    assert await adapter.rename("/影视仓/电影", "电影 (2024)") is True
    assert runner.commands == [
        ("bdpan", "ls", _DEST, "--json"),
        ("bdpan", "rename", _DEST, "电影 (2024)", "--json"),
    ]


async def test_delete_forbids_removing_library_root_or_sandbox_root():
    runner = FakeRunner({"success": True})
    adapter = BaiduDriveAdapter(BaiduDriveConfig(), runner=runner)
    safe_path = f"{_DEST}/唐探/ad.txt"

    for protected in (_LIBRARY, "/apps/bdpan", "/apps", f"{_LIBRARY}-旁路/other.txt"):
        with pytest.raises(PanCliError) as exc:
            await adapter.delete([safe_path, protected])
        assert exc.value.code == ErrorCode.PATH_OUT_OF_SANDBOX

    assert runner.commands == []
    assert await adapter.delete([safe_path]) is True
    assert runner.commands == [("bdpan", "rm", safe_path, "--force", "--json")]


async def test_error_mapping_covers_auth_passcode_and_quota():
    # The spec caps collection at seven tests, so iterate within this test case.
    cases = (
        ((1, "", "token expired (31045)"), ErrorCode.BDPAN_NOT_AUTHENTICATED),
        ({"code": 0, "data": {"errno": -62}}, ErrorCode.PASSCODE_INVALID),
        ({"status": "failed", "error": "Insufficient space"}, ErrorCode.QUOTA_EXCEEDED),
    )
    for response, expected in cases:
        adapter = BaiduDriveAdapter(BaiduDriveConfig(), runner=FakeRunner([], response))
        with pytest.raises(PanCliError) as exc:
            await adapter.transfer(_SHARE, _DEST)
        assert exc.value.code == expected
