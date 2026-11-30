# Spec 03: 夸克网盘 Web 异步适配器（`drives/quark_web.py`）

- **Wave**: Wave 1（可与 Spec 01、02、04、05 完全并行）
- **前置依赖**: Phase 0 骨架

## 1. 文件所有权边界
- **Owned Files（仅允许修改/创建）**：
  - `src/pan_cli/drives/quark_web.py`
  - `tests/test_quark_adapter.py`
  - `tests/fixtures/quark/*.json`（按需存放夸克 API 响应样本）
- **Read-Only Dependencies（严禁修改）**：
  - `src/pan_cli/drives/base.py`、`src/pan_cli/config.py`、`src/pan_cli/models.py`、`src/pan_cli/errors.py`

## 2. 精确实现规格
基于 `pan_cli.md` §7.3，实现 `QuarkDriveAdapter`：
1. **HTTP 客户端与直连铁律**：
   - 当未注入 `client` 时，必须构造 `httpx.AsyncClient(base_url=self.BASE_URL, trust_env=False, headers=...)`（强制直连，严禁走代理）。
   - 请求头携带 `Cookie: self.cookie`、`Referer: https://pan.quark.cn/`、`User-Agent`；若 `self.cookie` 为空且执行需登录操作或遇到 HTTP 401 / 业务登录态错误码（如 `status=401` 或 `code in {31001, 41001, 41002}`），立即抛 `PanCliError(ErrorCode.QUARK_COOKIE_EXPIRED, ..., retryable=False)`，不做无意义重试。
   - 遇到 HTTP 429 或风控码（如 `code in {42900, 41020}`）抛 `RATE_LIMITED`；空间不足（`code in {23006, 41016}`）抛 `QUOTA_EXCEEDED`；分享失效（`41004, 41008, 41010`）抛 `SHARE_EXPIRED`；提取码错误（`41011, 41012`）抛 `PASSCODE_INVALID`。
2. **5 个核心端点流程**：
   - 从 `share_url` 提取 `pwd_id`（支持 `/s/<pwd_id>` 路径）。
   - **换取 `stoken`**：`POST /1/clouddrive/share/sharepage/token`，JSON `{"pwd_id": pwd_id, "passcode": passcode or ""}`，取 `data.stoken`。
   - **列分享文件**：`GET /1/clouddrive/share/sharepage/detail`，Query 含 `pwd_id`, `stoken`, `pdir_fid`（根目录为 `"0"`，若传 `sub_dir` 则先从根或逐级匹配目录名拿目标 `fid` 传入 `pdir_fid`），`pr="ucpro"`, `fr="pc"`, `_page=1`, `_size=100`。解析 `data.list` 为 `RemoteFile`（`fid`->`fsid`, `file_name`->`name`, `size`->`size_bytes`, `dir`->`is_dir`）。
   - **目录定位与自动创建（`ensure_dir`）**：按 `/` 分割目标路径，从 `pdir_fid="0"` 逐级调 `GET /1/clouddrive/file/sort?pdir_fid=...`，找同名目录 `fid`；缺失则调 `POST /1/clouddrive/file` (`{"pdir_fid": cur_fid, "file_name": part, "dir_init_lock": False, "dir_path": ""}`) 创建并取回新 `fid`。
   - **转存与任务轮询**：
     - 若未指定 `fsids`，先 `detail` 获取根目录全量 `fid_list` 与 `fid_token_list`；若指定 `fsids`，过滤出对应项（支持附带 `share_fid_token`）。
     - `POST /1/clouddrive/share/sharepage/save` 提交 `pwd_id`, `stoken`, `fid_list`, `fid_token_list`, `to_pdir_fid`, `pdir_fid`。
     - 取 `data.task_id` 后轮询 `GET /1/clouddrive/task?task_id=...&retry_index=0`（使用 `self._sleep_fn or asyncio.sleep`），当 `data.status == 2` 时完成并返回 `TransferResult`；超时上限 30 秒，超时仍未完成则返回 `status="submitted"` 或按超时处理（测试注入 `sleep_fn` 避免真实等待）。
   - **`list_dir` / `rename` / `delete` / `check_auth`**：
     - `check_auth()`：若 `cookie` 为空直接返回 `AuthStatus(drive="quark", authenticated=False, message="QUARK_COOKIE 未配置")`；否则请求 `GET /1/clouddrive/file/sort?pdir_fid=0&_size=1`，200 返回 `authenticated=True`，401 返回 `authenticated=False`。
     - `list_dir(path)`：逐级定位目录 `fid` 后列目录返回 `list[RemoteFile]`（填充 `path`）。
     - `rename(path, new_name)`：定位目标 `fid` 后 `POST /1/clouddrive/file/rename` (`{"fid": fid, "file_name": new_name}`)。
     - `delete(paths)`：逐一解析 `fid` 后 `POST /1/clouddrive/file/delete` (`{"action_type": 2, "filelist": fids, "exclude_fids": []}`)。

## 3. 测试白名单（`tests/test_quark_adapter.py`）
**仅允许实现以下 7 个测试函数（使用 `httpx.MockTransport` + 注入 `client` 与 `sleep_fn`），严禁额外编写凑数测试**：
1. `test_default_client_disables_env_proxy()`: 验证未注入 `client` 时内部创建的 `AsyncClient` 满足 `trust_env is False`（即使环境变量存在 `HTTP_PROXY`）。
2. `test_check_auth_reports_missing_cookie_and_401()`: 验证空 cookie 返回 `authenticated=False`（不发请求），HTTP 401 返回 `authenticated=False`。
3. `test_inspect_share_exchanges_token_and_drills_subdir()`: 串联 `token` -> `detail(root)` -> `detail(sub_dir)`，验证提取码传递与 `ShareInspection` 聚合结果。
4. `test_transfer_creates_missing_dirs_and_polls_task_until_done()`: 验证 `/影视仓/电影` 自动逐级查/建目录、`save` 请求携带 `fid_list`/`fid_token_list`、以及轮询 `task` 状态由 0->2 完成。
5. `test_list_dir_rename_and_delete_use_resolved_fids()`: 验证 `list_dir`、`rename`、`delete` 正确定位 `fid` 并调用对应端点。
6. `test_http_401_fails_fast_with_quark_cookie_expired()`: 在 `inspect_share`/`transfer` 遇到 401 时立即抛出 `QUARK_COOKIE_EXPIRED` 且不重复请求。
7. `test_error_codes_for_expired_passcode_quota_and_rate_limit()`: 参数化验证 4 种服务端错误码分别映射为 `SHARE_EXPIRED`、`PASSCODE_INVALID`、`QUOTA_EXCEEDED`、`RATE_LIMITED`。

## 4. 硬性验收门禁
```bash
uv run ruff check src/pan_cli/drives/quark_web.py tests/test_quark_adapter.py
uv run ruff format --check src/pan_cli/drives/quark_web.py tests/test_quark_adapter.py
uv run pytest tests/test_quark_adapter.py -q
```
通过标准：零 lint/format 报错，7 个测试全绿，测试耗时 < 2s。
