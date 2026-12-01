from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from pan_cli.config import QuarkDriveConfig
from pan_cli.drives.quark_web import QuarkDriveAdapter
from pan_cli.errors import ErrorCode, PanCliError

SHARE_URL = "https://pan.quark.cn/s/share123"
API = "/1/clouddrive"
SHARE = f"{API}/share/sharepage"


def _success(**data: object) -> httpx.Response:
    return httpx.Response(200, json={"status": 200, "code": 0, "data": data})


def _file(fid: str, name: str, *, directory: bool = False, size: int = 0) -> dict:
    return {
        "fid": fid,
        "file_name": name,
        "dir": directory,
        "size": size,
        "share_fid_token": f"token_{fid}",
    }


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)


async def test_default_client_disables_env_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://env-proxy.example:9999")
    monkeypatch.setenv("HTTP_PROXY", "http://env-proxy.example:9999")
    original = httpx.AsyncClient

    def serve(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "drive-pc.quark.cn"
        assert request.headers["Cookie"] == "session=test"
        assert request.headers["Referer"] == "https://pan.quark.cn/"
        assert request.headers["User-Agent"].startswith("Mozilla/")
        return _success(list=[])

    def build(**kwargs: object) -> httpx.AsyncClient:
        client = original(transport=httpx.MockTransport(serve), **kwargs)
        assert client.trust_env is False
        return client

    monkeypatch.setattr(httpx, "AsyncClient", build)
    adapter = QuarkDriveAdapter(QuarkDriveConfig(), "session=test")
    assert (await adapter.check_auth()).authenticated


async def test_check_auth_reports_missing_cookie_and_401(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_request(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"Unexpected auth request: {request.method} {request.url.path}")

    def unauthorized(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == f"{API}/file/sort"
        assert request.url.params["pdir_fid"] == "0"
        assert request.url.params["_size"] == "1"
        return httpx.Response(401)

    async with _client(no_request) as client:
        missing = await QuarkDriveAdapter(QuarkDriveConfig(), "", client=client).check_auth()
    async with _client(unauthorized) as client:
        expired = await QuarkDriveAdapter(QuarkDriveConfig(), "old", client=client).check_auth()
    assert not missing.authenticated
    assert missing.message == "QUARK_COOKIE 未配置"
    assert not expired.authenticated
    assert "QUARK_COOKIE" in expired.message

    # Verify QR login flow + persistent cookie storage
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("QUARK_COOKIE", raising=False)

    def qr_flow(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/cas/ajax/getTokenForQrcodeLogin":
            return httpx.Response(
                200, json={"status": 2000000, "data": {"members": {"token": "qr_tok"}}}
            )
        if request.url.path == "/cas/ajax/getServiceTicketByQrcodeToken":
            return httpx.Response(
                200, json={"status": 2000000, "data": {"members": {"service_ticket": "st_123"}}}
            )
        if request.url.path == "/account/info":
            return httpx.Response(
                200,
                json={"success": True},
                headers={"set-cookie": "__pus=pus_val; Path=/"},
            )
        assert request.url.path == f"{API}/file/sort"
        return httpx.Response(
            200,
            json={"status": 200, "code": 0, "data": {"list": []}},
            headers={"set-cookie": "__puus=puus_val; Path=/"},
        )

    async with _client(qr_flow) as client:
        adapter = QuarkDriveAdapter(QuarkDriveConfig(), "", client=client)
        step1 = await adapter.authorize()
        assert step1["status"] == "authorization_required"
        assert step1["qr_url"].startswith("https://su.quark.cn/4_eMHBJ?")
        assert "token=qr_tok" in step1["qr_url"]
        assert "ssb=weblogin" in step1["qr_url"]
        step2 = await adapter.authorize(token="qr_tok", request_id=step1["request_id"])
        assert step2["status"] == "authenticated"
        assert "__pus=pus_val" in adapter.cookie
        assert "__puus=puus_val" in adapter.cookie

    from pan_cli.config import AppConfig

    reloaded = AppConfig()
    assert "__pus=pus_val" in reloaded.get_quark_cookie()


async def test_inspect_share_exchanges_token_and_drills_subdir() -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"{SHARE}/token":
            assert request.method == "POST"
            assert json.loads(request.content) == {"pwd_id": "share123", "passcode": "p4ss"}
            return _success(stoken="share_token")
        assert request.method == "GET"
        assert request.url.path == f"{SHARE}/detail"
        params = dict(request.url.params)
        fid = params.pop("pdir_fid")
        assert params == {
            "pr": "ucpro",
            "fr": "pc",
            "pwd_id": "share123",
            "stoken": "share_token",
            "_page": "1",
            "_size": "100",
        }
        return _success(
            list={
                "0": [_file("season", "Season 01", directory=True)],
                "season": [_file("episode", "Show.S01E01.mkv", size=1024)],
            }[fid]
        )

    async with _client(serve) as client:
        adapter = QuarkDriveAdapter(QuarkDriveConfig(), "test", client=client)
        inspection = await adapter.inspect_share(SHARE_URL, "p4ss", "/Season 01")

    assert inspection.share_url == SHARE_URL
    assert inspection.root_name == "Season 01"
    assert inspection.sub_dir == "/Season 01"
    assert inspection.total_size_bytes == 1024
    assert inspection.video_count == 1
    assert inspection.has_subdirs is False
    assert [(file.fsid, file.path) for file in inspection.files] == [
        ("episode", "/Season 01/Show.S01E01.mkv")
    ]


async def test_transfer_creates_missing_dirs_and_polls_task_until_done() -> None:
    saved_dir = "/影视仓/电影"

    async def no_sleep(seconds: float) -> None:
        pass

    def serve(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"{SHARE}/token":
            return _success(stoken="share_token")
        if path == f"{SHARE}/detail":
            assert request.url.params["pdir_fid"] == "0"
            return _success(
                list=[
                    _file("f1", "movie.mkv"),
                    _file("f2", "宣传.txt"),
                    _file("f3", "同名目录", directory=True),
                ]
            )
        if path == f"{API}/file/sort":
            assert request.method == "GET"
            target = request.url.params["pdir_fid"]
            if target == "movies":
                items = [_file("existing", "同名目录", directory=True)]
                return _success(list=[*items, *landed])
            assert target in {"0", "library"}
            return _success(list=[])
        if path == f"{API}/file":
            assert request.method == "POST"
            body = json.loads(request.content)
            parent, name = body.pop("pdir_fid"), body.pop("file_name")
            assert body == {"dir_init_lock": False, "dir_path": ""}
            return _success(
                fid={("0", "影视仓"): "library", ("library", "电影"): "movies"}[(parent, name)]
            )
        if path == f"{SHARE}/save":
            assert request.method == "POST"
            assert json.loads(request.content) == {
                "fid_list": [selected],
                "fid_token_list": [f"token_{selected}"],
                "pdir_fid": "0",
                "to_pdir_fid": "movies",
                "pwd_id": "share123",
                "stoken": "share_token",
            }
            return _success(task_id="task_1")
        assert path == f"{API}/task"
        assert request.method == "GET"
        assert request.url.params["task_id"] == "task_1"
        status = next(statuses)
        assert request.url.params["retry_index"] == ("0" if status == 0 else "1")
        if status == 2:
            landed.extend(new_entries)
        return _success(status=status)

    async with _client(serve) as client:
        adapter = QuarkDriveAdapter(QuarkDriveConfig(), "test", client=client, sleep_fn=no_sleep)
        for selected, task_results, saved_files in (
            ("f1", [_file("saved_f1", "movie.mkv")], [f"{saved_dir}/movie.mkv"]),
            ("f3", [], []),
        ):
            statuses = iter((0, 2))
            landed: list[dict] = []
            new_entries = task_results
            result = await adapter.transfer(SHARE_URL, saved_dir, fsids=[selected])
            assert result.status == "completed"
            assert result.task_id == "task_1"
            assert result.saved_root_path == saved_dir
            assert result.saved_files == saved_files


async def test_list_dir_rename_and_delete_use_resolved_fids() -> None:
    entries = {
        "0": [_file("library", "影视仓", directory=True)],
        "library": [_file("movies", "电影", directory=True)],
        "movies": [_file("movie", "old.mkv", size=2048), _file("junk", "推广.txt")],
    }

    def serve(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"{API}/file/sort":
            assert request.method == "GET"
            return _success(list=entries[request.url.params["pdir_fid"]])
        assert request.method == "POST"
        if path == f"{API}/file/rename":
            assert json.loads(request.content) == {"fid": "movie", "file_name": "new.mkv"}
            entries["movies"][0]["file_name"] = "new.mkv"
            return _success()
        assert path == f"{API}/file/delete"
        assert json.loads(request.content) == {
            "action_type": 2,
            "filelist": ["junk"],
            "exclude_fids": [],
        }
        entries["movies"].pop()
        return _success()

    path = "/影视仓/电影"
    async with _client(serve) as client:
        adapter = QuarkDriveAdapter(QuarkDriveConfig(), "test", client=client)
        assert [(file.fsid, file.path) for file in await adapter.list_dir(path)] == [
            ("movie", f"{path}/old.mkv"),
            ("junk", f"{path}/推广.txt"),
        ]
        assert await adapter.rename(f"{path}/old.mkv", "new.mkv")
        assert await adapter.delete([f"{path}/推广.txt"])
        assert [file.name for file in await adapter.list_dir(path)] == ["new.mkv"]


async def test_http_401_fails_fast_with_quark_cookie_expired() -> None:
    for call_name in ("inspect_share", "transfer"):
        requests = 0

        def unauthorized(request: httpx.Request) -> httpx.Response:
            nonlocal requests
            requests += 1
            assert request.url.path == f"{SHARE}/token"
            return httpx.Response(401)

        async with _client(unauthorized) as client:
            adapter = QuarkDriveAdapter(QuarkDriveConfig(), "old", client=client)
            with pytest.raises(PanCliError) as caught:
                if call_name == "inspect_share":
                    await adapter.inspect_share(SHARE_URL)
                else:
                    await adapter.transfer(SHARE_URL, "/影视仓/电影")
        assert caught.value.code == ErrorCode.QUARK_COOKIE_EXPIRED
        assert not caught.value.retryable
        assert requests == 1


async def test_error_codes_for_expired_passcode_quota_and_rate_limit() -> None:
    cases = {
        41008: ErrorCode.SHARE_EXPIRED,
        41011: ErrorCode.PASSCODE_INVALID,
        23006: ErrorCode.QUOTA_EXCEEDED,
        42900: ErrorCode.RATE_LIMITED,
    }
    for code, expected in cases.items():

        def serve(request: httpx.Request, code: int = code) -> httpx.Response:
            return httpx.Response(200, json={"status": 400, "code": code})

        async with _client(serve) as client:
            adapter = QuarkDriveAdapter(QuarkDriveConfig(), "test", client=client)
            with pytest.raises(PanCliError) as caught:
                await adapter.inspect_share(SHARE_URL)
        assert caught.value.code == expected
