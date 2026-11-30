# Spec 09: CLI 子命令接入与端到端单测（`commands.py`）

- **Wave**: Wave 3（Wave 2 验收通过后，可与 Spec 10 并行）
- **前置依赖**: Wave 1 + Wave 2 全部模块

## 1. 文件所有权边界
- **Owned Files（仅允许修改/创建）**：
  - `src/pan_cli/commands.py`
  - `tests/test_cli.py`
- **Read-Only Dependencies（严禁修改）**：
  - `src/pan_cli/main.py`（除非发现签名缺失，否则严禁修改）
  - 所有 `core/*`、`slots/*`、`drives/*`、`session_db.py`、`models.py`、`errors.py`、`config.py`、`tests/conftest.py`

## 2. 精确实现规格
实现 `src/pan_cli/commands.py` 中的工厂与 5 个子命令处理器：
1. **`build_default_adapters(config)`**：
   - 根据 `config.drives.baidu.enabled` 构造 `BaiduDriveAdapter(config.drives.baidu)`。
   - 根据 `config.drives.quark.enabled` 构造 `QuarkDriveAdapter(config.drives.quark, config.get_quark_cookie())`。
2. **`handle_search(...)`**：
   - 参数互斥校验：`keyword` 与 `more_session_id` 不能同时为空，也不能同时提供（否则抛 `PanCliError(ErrorCode.INVALID_ARGUMENT, ...)`）。
   - 初始化 `SessionStore(config.resolved_db_path(), ttl_hours=config.session.ttl_hours)`，若未注入 `slots` 则调用 `load_slots(config, include_fallback=True)`。
   - 调用 `SearchOrchestrator.search(...)` 或 `search_more(...)`，返回 `(SearchData, EnvelopeMeta(session_id=session_id, fallback_triggered=fallback_triggered))`。
3. **`handle_inspect(...)`**：
   - 从 `SessionStore.get_candidate(candidate_id, session_id)` 取候选与所属 `session_id`。
   - 调用对应网盘适配器 `inspect_share(cand.share_url, passcode=cand.passcode, sub_dir=sub_dir)`。
   - 计算 `MediaTags` 与 `warnings`，返回 `(InspectData, EnvelopeMeta(session_id=resolved_session_id))`。
4. **`handle_save(...)`**：
   - 校验 `dest` 非空（为空抛 `INVALID_ARGUMENT`）。
   - 从 `SessionStore.get_candidate(candidate_id, session_id)` 获取候选。
   - 若 `dry_run=True`：只做沙箱校验（百度）及基于 `inspect_share` 模拟 `TransferResult` + `run_post_save(..., dry_run=True)`，返回 `status="dry_run"`，**绝不调用** `adapter.transfer()`。
   - 若 `dry_run=False`：调用 `adapter.transfer(cand.share_url, dest, passcode=cand.passcode, fsids=fsids)`，再按 `clean` / `rename` 调用 `run_post_save(...)`，返回 `SaveData` 与 `EnvelopeMeta(session_id=resolved_session_id)`。
5. **`handle_ls(...)`**：
   - 校验 `drive in ("baidu", "quark")` 且 `path` 非空（否则抛 `INVALID_ARGUMENT`）。
   - 调用对应适配器 `list_dir(path)`，返回 `(LsData, EnvelopeMeta())`。
6. **`handle_doctor(...)`**：
   - 检查 PanSou 健康状态、各启用网盘 `check_auth()`、各加载插槽 `health_check()`，聚合为 `DoctorData`。

## 3. 测试白名单（`tests/test_cli.py`）
**仅允许实现以下 7 个测试函数（通过 `CliRunner` 调用 `app` 并 monkeypatch `commands` 的工厂/依赖注入，验证严格 JSON 信封端到端契约），严禁额外编写凑数测试**：
1. `test_cli_search_and_search_more_json_envelope(tmp_config: AppConfig)`: 校验 `pan-cli search "唐人街探案3" --json` 返回 `ok=true`、`meta.session_id`、`candidates[0].id == "c1"`，随后 `pan-cli search --more <session_id> --json` 正常返回。
2. `test_cli_search_rejects_missing_or_conflicting_args()`: 既不传关键词也不传 `--more` 时输出 `ok=false` 且 `error.code == "INVALID_ARGUMENT"`。
3. `test_cli_inspect_drills_subdir_from_latest_session(tmp_config: AppConfig)`: 先建会话再调用 `pan-cli inspect c1 --dir "/Season 01" --json`，校验返回子目录文件清单与 `meta.session_id`。
4. `test_cli_save_dry_run_skips_transfer_and_reports_post_save_plan(tmp_config: AppConfig)`: 调用 `pan-cli save c1 --dest "/影视仓/电影" --clean --rename "Test (2024)" --dry-run --json`，校验 `data.status == "dry_run"` 且 `FakeDriveAdapter.transfer_calls` 为空。
5. `test_cli_save_executes_transfer_and_post_save(tmp_config: AppConfig)`: 调用不带 `--dry-run` 的 `pan-cli save c1 --dest "/影视仓/电影" --clean --rename "Test (2024)" --json`，校验 `data.status == "completed"` 与 `post_save` 字段完整。
6. `test_cli_ls_outputs_directory_entries(tmp_config: AppConfig)`: 调用 `pan-cli ls --drive quark --path "/影视仓/电影" --json`，校验 `data.files` 输出。
7. `test_cli_doctor_aggregates_pansou_drives_and_slots(tmp_config: AppConfig)`: 调用 `pan-cli doctor --json`，校验 `data.pansou`、`data.drives`、`data.slots` 结构与健康状态字段。

## 4. 硬性验收门禁
```bash
uv run ruff check src/pan_cli/commands.py tests/test_cli.py
uv run ruff format --check src/pan_cli/commands.py tests/test_cli.py
uv run pytest tests/test_cli.py -q
uv run pytest -q
```
通过标准：零 lint/format 报错，7 个 CLI 测试及全仓全部单元测试全绿。
