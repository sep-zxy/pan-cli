# Spec 01: SQLite 会话缓存与短 ID 管理（`session_db.py`）

- **Wave**: Wave 1（可与 Spec 02、03、04、05 完全并行）
- **前置依赖**: Phase 0 骨架

## 1. 文件所有权边界
- **Owned Files（仅允许修改/创建）**：
  - `src/pan_cli/session_db.py`
  - `tests/test_session_db.py`
- **Read-Only Dependencies（严禁修改）**：
  - `src/pan_cli/models.py`、`src/pan_cli/errors.py`、`src/pan_cli/config.py`

## 2. 精确实现规格
基于 `pan_cli.md` §6.3，实现 `SessionStore`：
1. **建表（`init_db`）**：
   - 自动 `mkdir(parents=True, exist_ok=True)` 创建父目录，使用 `sqlite3`（WAL 模式或标准连接 + `row_factory = sqlite3.Row`）。
   - `sessions(session_id TEXT PRIMARY KEY, query TEXT NOT NULL, drive_filter TEXT NOT NULL, created_at REAL NOT NULL, fallback_triggered INTEGER NOT NULL, slot_stats_json TEXT NOT NULL)`
   - `candidates(session_id TEXT NOT NULL, short_id TEXT NOT NULL, rank_score INTEGER NOT NULL, drive_type TEXT NOT NULL, share_id TEXT NOT NULL, share_url TEXT NOT NULL, passcode TEXT, sources_json TEXT NOT NULL, source_title TEXT NOT NULL, extra_tags_json TEXT NOT NULL, status TEXT NOT NULL, invalid_reason TEXT, inspection_json TEXT, PRIMARY KEY (session_id, short_id))`
2. **TTL 清理（`purge_expired`）**：
   - 删除 `created_at < now - ttl_hours * 3600` 的 `sessions` 及关联 `candidates`，返回删除的会话数。
   - `create_session`、`get_latest_session_id`、`get_session` 调用时自动顺带执行过期清理，或查询已过期 session 时直接清理并抛 `PanCliError(ErrorCode.SESSION_EXPIRED, ...)`。
3. **会话与短 ID 分配（`create_session`）**：
   - 生成格式为 `sess_<8位hex>` 的 `session_id`。
   - 对传入 `candidates` 按序分配短 ID `c1`, `c2`, ..., `cN`，初始 `status = "pending"`，`inspection_json = NULL`。
4. **队列读取与状态流转**：
   - `get_latest_session_id()`：取未过期的最近一条 `created_at DESC`；无可用会话抛 `PanCliError(ErrorCode.SESSION_EXPIRED, ...)`。
   - `get_session(session_id)`：不存在或已过期抛 `PanCliError(ErrorCode.SESSION_EXPIRED, ...)`；存在则返回含 `session_id`、`query`、`drive_filter`、`created_at`、`fallback_triggered`、`slot_stats` 的 dict。
   - `get_pending_candidates(session_id, limit=8)`：按 `rank_score DESC, CAST(SUBSTR(short_id, 2) AS INTEGER) ASC` 取最多 `limit` 条 `status = 'pending'` 记录，返回 `list[tuple[str, NormalizedCandidate]]`。
   - `count_pending(session_id)`：返回该会话 `status = 'pending'` 数量。
   - `mark_candidate_valid(session_id, short_id, item)`：更新 `status = 'valid'`，写入 `item.model_dump_json()` 到 `inspection_json`。
   - `mark_candidate_invalid(session_id, short_id, reason=None)`：更新 `status = 'invalid'` 与 `invalid_reason`。
   - `get_candidate(short_id, session_id=None)`：`session_id` 为 `None` 时自动取 `get_latest_session_id()`；若 `short_id` 不存在抛 `PanCliError(ErrorCode.CANDIDATE_NOT_FOUND, ...)`；返回 `(resolved_session_id, status, NormalizedCandidate, CandidateItem | None)`。
   - `update_session_meta(session_id, *, fallback_triggered=None, slot_stats=None)`：局部更新 `fallback_triggered` / `slot_stats_json`。

## 3. 测试白名单（`tests/test_session_db.py`）
**仅允许实现以下 7 个测试函数，严禁额外编写凑数测试**：
1. `test_create_session_assigns_sequential_short_ids_and_persists_meta(tmp_path: Path)`: 创建 3 个候选，校验返回 `sess_` 前缀、短 ID 为 `c1,c2,c3`、pending 数量为 3、`get_session` 还原字段准确。
2. `test_get_pending_candidates_respects_rank_order_and_limit(tmp_path: Path)`: 插入不同 `consensus_score` 的 5 个候选，校验 `limit=2` 按分数倒序返回前 2 条。
3. `test_mark_valid_and_invalid_updates_pending_queue_and_get_candidate(tmp_path: Path)`: 将 `c1` 标为 valid（带 `CandidateItem`）、`c2` 标为 invalid，校验 `count_pending` 减 2 且 `get_candidate("c1")` 还原 `CandidateItem`。
4. `test_get_candidate_defaults_to_latest_session(tmp_path: Path)`: 连续创建两个会话，传入 `session_id=None` 时从最新会话解析 `c1`。
5. `test_missing_candidate_raises_candidate_not_found(tmp_path: Path)`: 查询不存在的 `c99` 抛出 `CANDIDATE_NOT_FOUND`。
6. `test_expired_session_is_purged_and_raises_session_expired(tmp_path: Path)`: 写入 `created_at` 超过 `ttl_hours` 的会话（通过构造旧时间戳或 `ttl_hours=0` / 直接修改数据库时间戳），校验 `get_session` 与 `get_latest_session_id` 均抛出 `SESSION_EXPIRED` 且数据被清理。
7. `test_update_session_meta_updates_fallback_and_slot_stats(tmp_path: Path)`: 调用 `update_session_meta(fallback_triggered=True, slot_stats=[...])` 后再次 `get_session` 验证持久化结果。

## 4. 硬性验收门禁
```bash
uv run ruff check src/pan_cli/session_db.py tests/test_session_db.py
uv run ruff format --check src/pan_cli/session_db.py tests/test_session_db.py
uv run pytest tests/test_session_db.py -q
```
通过标准：零 lint/format 报错，7 个测试全绿，无跳过。
