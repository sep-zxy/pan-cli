# Spec 02: 百度网盘适配器（`drives/baidu_bdpan.py`）

- **Wave**: Wave 1（可与 Spec 01、03、04、05 完全并行）
- **前置依赖**: Phase 0 骨架

## 1. 文件所有权边界
- **Owned Files（仅允许修改/创建）**：
  - `src/pan_cli/drives/baidu_bdpan.py`
  - `tests/test_baidu_adapter.py`
  - `tests/fixtures/bdpan/*.json`（按需存放模拟 `bdpan --json` 输出样本）
- **Read-Only Dependencies（严禁修改）**：
  - `src/pan_cli/drives/base.py`、`src/pan_cli/config.py`、`src/pan_cli/models.py`、`src/pan_cli/errors.py`

## 2. 精确实现规格
基于 `pan_cli.md` §7.2，实现 `BaiduDriveAdapter`：
1. **子进程抽象（便于测试注入）**：
   - 构造函数签名保持 `BaiduDriveAdapter(config: BaiduDriveConfig, *, runner: SubprocessRunner | None = None)`。
   - 默认 `runner` 使用 `asyncio.create_subprocess_exec(self.config.bdpan_bin, *args, stdout=PIPE, stderr=PIPE)`。
   - 若抛出 `FileNotFoundError`，立即映射为 `PanCliError(ErrorCode.BDPAN_NOT_FOUND, ...)`。
   - 解析 `stdout` JSON；当返回非零退出码或 JSON 含失败状态时，按关键字/错误码映射：
     - 未登录 / token 失效 (`not logged in`, `unauthorized`, `login`, `token expired`, `31045`) -> `BDPAN_NOT_AUTHENTICATED`
     - 分享失效 / 不存在 (`expired`, `not found`, `deleted`, `invalid share`, `-12`, `-9`) -> `SHARE_EXPIRED`
     - 提取码错误 (`passcode`, `password`, `提取码`, `-62`) -> `PASSCODE_INVALID`
     - 空间不足 (`quota`, `space`, `insufficient`) -> `QUOTA_EXCEEDED`
     - 限流 (`rate limit`, `too many`, `429`) -> `RATE_LIMITED`
     - 其余转存异常 -> `TRANSFER_FAILED`
2. **各抽象方法命令契约**：
   - `check_auth()`：执行 `["whoami", "--json"]`；若 `FileNotFoundError` 抛 `BDPAN_NOT_FOUND`；若未认证返回 `AuthStatus(drive="baidu", authenticated=False, message=...)`（注意：`doctor` 需要诊断状态而不是直接崩，但写操作若未登录抛 `BDPAN_NOT_AUTHENTICATED`）。
   - `inspect_share(share_url, passcode=None, sub_dir=None)`：执行 `["transfer", "list", share_url, ...]`，有 `passcode` 加 `["-p", passcode]`，有 `sub_dir` 加 `["--source-dir", sub_dir]`，固定附带 `["--page", "1", "--page-size", "100", "--json"]`。解析条目为 `RemoteFile`（通过扩展名识别 `is_video`），统计 `total_size_bytes`、`video_count`、`has_subdirs`。
   - `transfer(share_url, dest_dir, passcode=None, fsids=None)`：
     - **先调用** `resolve_baidu_sandbox_path(dest_dir, sandbox_root=self.config.sandbox_root, library_root=self.config.library_root)` 规范化并拦截越界路径（越界直接抛 `PATH_OUT_OF_SANDBOX`，不得启动子进程）。
     - 若 `fsids` 为空/None：执行 `["transfer", share_url, "-d", safe_dest, "--json"]`（有 `passcode` 加 `["-p", passcode]`）。
     - 若 `fsids` 非空：执行 `["transfer", "select", share_url, "--fsid", ",".join(fsids), "--dir", safe_dest, "--json"]`（有 `passcode` 加 `["-p", passcode]`）。
     - 支持识别 `status="submitted"` 或 `status="completed"` 并填充 `TransferResult`。
   - `list_dir(path)`：先经 `resolve_baidu_sandbox_path(...)` 校验，执行 `["ls", safe_path, "--json"]`。
   - `rename(path, new_name)`：先经 `resolve_baidu_sandbox_path(...)` 校验，`new_name` 禁止包含 `/` 或 `..`（否则 `INVALID_ARGUMENT`），执行 `["rename", safe_path, new_name, "--json"]`。
   - `delete(paths)`：对每个路径执行 `resolve_baidu_sandbox_path(...)` 校验，**并且禁止删除 `sandbox_root` 或 `library_root` 本身及其直属父级**（即路径层级必须严格深于 `library_root` 且不能为 `sandbox_root`/`library_root`，否则抛 `PATH_OUT_OF_SANDBOX`），执行 `["rm", *safe_paths, "--force", "--json"]`。

## 3. 测试白名单（`tests/test_baidu_adapter.py`）
**仅允许实现以下 7 个测试函数（使用假 `runner` 断言命令参数与返回模型），严禁额外编写凑数测试**：
1. `test_check_auth_handles_success_and_missing_binary()`: 验证 `whoami --json` 成功解析账号，以及 `FileNotFoundError` 映射为 `BDPAN_NOT_FOUND`。
2. `test_inspect_share_parses_files_and_maps_expired_error()`: 验证 `transfer list` 命令参数（含 `-p` 与 `--source-dir`）与 `ShareInspection` 字段聚合，以及失效分享映射为 `SHARE_EXPIRED`。
3. `test_transfer_enforces_sandbox_before_running_subprocess()`: 传入 `/apps/other/hack` 必须抛出 `PATH_OUT_OF_SANDBOX` 且 `runner` 调用次数为 0；传入 `/影视仓/电影` 自动补全为 `/apps/bdpan/影视仓/电影` 后再执行 `transfer`。
4. `test_transfer_select_passes_fsids_and_handles_submitted_status()`: 验证 `fsids=["11","22"]` 调用 `transfer select --fsid 11,22 --dir ...` 并正确返回 `status="submitted"`。
5. `test_list_dir_and_rename_validate_sandbox_and_parse_entries()`: 验证 `ls` 解析目录列表及 `rename` 参数传递。
6. `test_delete_forbids_removing_library_root_or_sandbox_root()`: 尝试删除 `/apps/bdpan/影视仓` 或 `/apps/bdpan` 必须抛出 `PATH_OUT_OF_SANDBOX` 且不调用子进程；删除 `/apps/bdpan/影视仓/电影/唐探/ad.txt` 正常执行 `rm ... --force --json`。
7. `test_error_mapping_covers_auth_passcode_and_quota()`: 参数化测试 3 类 stderr/JSON 错误信息分别映射为 `BDPAN_NOT_AUTHENTICATED`、`PASSCODE_INVALID`、`QUOTA_EXCEEDED`。

## 4. 硬性验收门禁
```bash
uv run ruff check src/pan_cli/drives/baidu_bdpan.py tests/test_baidu_adapter.py
uv run ruff format --check src/pan_cli/drives/baidu_bdpan.py tests/test_baidu_adapter.py
uv run pytest tests/test_baidu_adapter.py -q
```
通过标准：零 lint/format 报错，7 个测试全绿（不含外部真实 `bdpan` 调用）。
