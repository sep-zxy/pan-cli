# Spec 08: 聚合检索调度器与四级漏斗（`core/orchestrator.py`）

- **Wave**: Wave 2（Wave 1 验收通过后，可与 Spec 06、07 完全并行）
- **前置依赖**: Phase 0 骨架 + Spec 01（`SessionStore`）+ Spec 04（`normalizer`, `media_parser`）

## 1. 文件所有权边界
- **Owned Files（仅允许修改/创建）**：
  - `src/pan_cli/core/orchestrator.py`
  - `tests/test_orchestrator.py`
- **Read-Only Dependencies（严禁修改）**：
  - `src/pan_cli/session_db.py`、`src/pan_cli/core/normalizer.py`、`src/pan_cli/core/media_parser.py`、`src/pan_cli/slots/base.py`、`src/pan_cli/drives/base.py`、`src/pan_cli/models.py`、`src/pan_cli/errors.py`、`tests/conftest.py`

## 2. 精确实现规格
基于 `pan_cli.md` §2、§6、§8.3，实现 `SearchOrchestrator`：
1. **Tier 1 并发检索与插槽隔离（`search`）**：
   - 筛选待执行 Tier 1 插槽（`tier == "primary"`；若传 `slot_names`，仅保留命中的插槽）。
   - 并发执行 `slot.search(query, limit=20)`，为每个插槽记录 `SlotStat(slot=..., status=..., count=..., ms=..., error=...)`：
     - 成功：`status="ok"`
     - `TimeoutError` / `httpx.TimeoutException`：`status="timeout"`, `count=0`
     - `PanCliError` / 其它 `Exception`：`status="error"`, `count=0`, `error=str(exc)`（单站失败绝不阻断其余插槽）
   - 若指定 `drive_filter`（`"baidu"` 或 `"quark"`），过滤仅保留该网盘候选。
2. **四级漏斗与限量验活**：
   - 第 1~2~3 级粗排：调用 `normalizer.deduplicate_and_score(raw_candidates, query=query)`，记录 `raw_found` 与 `after_dedup`。
   - 调用 `session_store.create_session(...)` 存入全部 `pending` 候选并获得 `session_id` 与短 ID（`c1..cN`）。
   - 限量验活（默认取前 `limit or config.funnel.default_inspect_limit` 条）：
     - 按网盘维度各自维护 `asyncio.Semaphore(config.funnel.per_drive_concurrency)`（默认最大并发 2）。
     - 每次验活前按 `config.funnel.jitter_ms` 随机休眠（通过注入 `self.sleep_fn or asyncio.sleep` 执行，区间 `[0, 0]` 时跳过休眠）。
     - 调用 `adapters[drive].inspect_share(cand.share_url, passcode=cand.passcode)`：
       - 若成功且有效：调用 `media_parser.extract_media_tags(...)` 与 `detect_warnings(...)`，构造 `CandidateItem`（`files_preview` 取前 10 项），调用 `session_store.mark_candidate_valid(...)`。
       - 若抛 `SHARE_EXPIRED` / `PASSCODE_INVALID`：调用 `session_store.mark_candidate_invalid(...)`，继续验活其余候选。
       - 若抛 `RATE_LIMITED` / `QUARK_COOKIE_EXPIRED` / `BDPAN_NOT_AUTHENTICATED`：立即终止该网盘后续验活（注意：`RATE_LIMITED` 时保留已验活有效结果不整体崩盘，或按状态返回当前已得候选；若完全没有有效结果且全部因认证/限流失败则可记录或上抛）。具体约定：遇到 `RATE_LIMITED` 停止继续请求该网盘剩余待检项，保留已获得的 `valid` 结果返回！
3. **Tier 2 自动兜底触发**：
   - 仅当满足 `(use_fallback is True) or (valid_count < config.pansou.fallback_min_valid)` 且传入的 `slots` 中存在 `tier == "fallback"` 插槽时触发。
   - 运行 fallback 插槽，把新增去重候选追加/合并进会话，补足验活至 `limit` 上限，置 `fallback_triggered = True` 并更新 `session_store.update_session_meta(...)`。
4. **增量分页验活（`search_more`）**：
   - 校验会话存在（`session_store.get_session(session_id)`）。
   - 取 `get_pending_candidates(session_id, limit=limit)`，执行同款信号量+抖动验活逻辑，更新 `valid`/`invalid` 状态并返回 `SearchData`（`remaining_uninspected` 取最新 `count_pending(session_id)`）。

## 3. 测试白名单（`tests/test_orchestrator.py`）
**仅允许实现以下 7 个测试函数（使用 `FakeSearchSlot` 与 `FakeDriveAdapter`），严禁额外编写凑数测试**：
1. `test_search_isolates_slot_errors_and_records_slot_stats()`: 1 个插槽正常、1 个插槽抛 `TimeoutError`、1 个插槽抛 `PANSOU_UNREACHABLE`，验证正常插槽结果仍顺利返回且 `slot_stats` 准确记录 `ok`/`timeout`/`error`。
2. `test_search_respects_inspect_limit_and_remaining_count()`: 传入 10 个去重候选、`limit=3`，验证仅验活 3 条且 `summary.remaining_uninspected == 7`。
3. `test_search_triggers_fallback_when_valid_below_threshold()`: Tier 1 仅返回 1 条有效结果（小于默认阈值 3），验证自动触发 `tier="fallback"` 插槽且 `fallback_triggered is True`；当 Tier 1 已有 >=3 条有效结果时不触发 fallback。
4. `test_search_more_inspects_next_pending_batch_without_rescrape()`: 创建含 6 条候选的会话并先验活 2 条，调用 `search_more(..., limit=2)` 验证不再调用任何 `slot.search` 且产出 `c3, c4` 有效结果。
5. `test_drive_filter_limits_candidates_to_selected_drive()`: 传入 `--drive quark`，验证只保留夸克候选且不调用百度适配器。
6. `test_per_drive_concurrency_semaphore_never_exceeds_limit()`: 设置 `per_drive_concurrency=2`、并发验活 6 条夸克候选，验证适配器观测到的最大并发数 `<= 2`。
7. `test_rate_limited_stops_further_inspection_and_keeps_valid_results()`: 第 1 条验活成功、第 2 条抛 `RATE_LIMITED`、第 3 条不再被调用，最终保留第 1 条有效候选返回。

## 4. 硬性验收门禁
```bash
uv run ruff check src/pan_cli/core/orchestrator.py tests/test_orchestrator.py
uv run ruff format --check src/pan_cli/core/orchestrator.py tests/test_orchestrator.py
uv run pytest tests/test_orchestrator.py -q
```
通过标准：零 lint/format 报错，7 个测试全绿。
