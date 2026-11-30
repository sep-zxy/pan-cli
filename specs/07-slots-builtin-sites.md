# Spec 07: 三大内置自建站点插槽（`sidhub.py`, `wpzyz.py`, `cinemafan.py`）

- **Wave**: Wave 2（Wave 1 验收通过后，可与 Spec 06、08 完全并行）
- **前置依赖**: Phase 0 骨架 + Spec 04（`extract_links_and_passcodes`）

## 1. 文件所有权边界
- **Owned Files（仅允许修改/创建）**：
  - `src/pan_cli/slots/sidhub.py`
  - `src/pan_cli/slots/wpzyz.py`
  - `src/pan_cli/slots/cinemafan.py`
  - `tests/test_slots_builtin.py`
  - `tests/fixtures/slots/sidhub_*.html`
  - `tests/fixtures/slots/wpzyz_*.html`
  - `tests/fixtures/slots/cinemafan_*.html`
- **Read-Only Dependencies（严禁修改）**：
  - `src/pan_cli/slots/base.py`、`src/pan_cli/core/normalizer.py`、`src/pan_cli/config.py`、`src/pan_cli/errors.py`
  - **注意**：禁止导入 `slots/loader.py`，以免与 Spec 06 产生耦合；未注入 `client` 时直接在各槽内部根据 `self.use_proxy` 与 `config.network` 构造 `httpx.AsyncClient`。

## 2. 精确实现规格
基于 `pan_cli.md` §5.2，三个插槽均继承 `SearchSlot` 并返回 `list[RawCandidate]`（禁止在模块内部吞掉异常——单站请求/解析超时应抛出异常由调度器隔离）：
1. **`SidhubSlot` (`slots/sidhub.py`)**：
   - **域名探测与进程内缓存**：按 `slot_cfg.domains` 顺序探测存活域名并缓存生效域名；首个域名超时/5xx 时自动故障转移到下一个域名；`health_check()` 返回 `(True, active_domain)` 或 `(False, error)`。
   - **抓取流程**：
     - 搜索页 -> 提取前 `max_detail_pages` 个匹配条目详情页 URL。
     - 详情页 -> 收集网盘中转链接（过滤直接标注为磁力/迅雷/UC/阿里的条目），按标题画质关键词优先排序，最多并发解析 `max_redirect_resolves` 条中转页（防止请求风暴）。
     - 中转页解析 -> 跟踪 HTTP 重定向或解析跳转页 HTML 中的真实 `pan.baidu.com` / `pan.quark.cn` 链接与提取码，返回 `source="sidhub"` 的 `RawCandidate`。
2. **`WpzyzSlot` (`slots/wpzyz.py`)**：
   - 单步请求搜索列表页（或搜索接口），解析每个条目标题、链接与提取码；过滤带有“广告/置顶推广/已失效/失效”标记的条目；调用 `extract_links_and_passcodes()` 提取并标记 `source="wpzyz"`。
3. **`CinemafanSlot` (`slots/cinemafan.py`)**：
   - 搜索页 -> 进入前 `max_detail_pages` 个匹配条目详情页 -> 定位 `Movie_Cloud` / `All_Cloud`（兼容对应 class/id）区块 -> 统一调用 `extract_links_and_passcodes()` 处理同一段文本中的多组链接与紧随提取码配对，标记 `source="cinemafan"`。

## 3. 测试白名单（`tests/test_slots_builtin.py`）
**仅允许实现以下 6 个测试函数（全部使用离线 HTML fixtures + `httpx.MockTransport`），严禁额外编写凑数测试**：
1. `test_sidhub_falls_back_to_second_domain_and_caches_it()`: 首个域名返回 502，第二个域名正常，验证自动切换并复用缓存域名不再打失败域名。
2. `test_sidhub_caps_redirect_resolves_and_filters_non_target_drives()`: 详情页含 20 个中转链接及 2 个磁力/阿里链接，验证仅解析 `max_redirect_resolves`（配置设为 3）条且结果仅含百度/夸克。
3. `test_wpzyz_extracts_valid_entries_and_skips_invalid_ads()`: 验证正确提取正常条目并剔除站内标记“已失效”及广告置顶条目。
4. `test_cinemafan_parses_movie_cloud_blocks_with_multi_passcodes()`: 验证从 `Movie_Cloud` / `All_Cloud` 区块正确配对多组百度/夸克链接与提取码。
5. `test_slot_timeout_or_http_error_propagates_for_orchestrator_isolation()`: 模拟站点超时/500，验证插槽向上抛出异常而非静默返回空列表（确保调度器能准确记录 `slot_stats` 错误状态）。
6. `test_builtin_slots_health_check_reports_domain_status()`: 验证三个插槽 `health_check()` 在正常/异常响应下返回准确的 `(bool, str)`。

## 4. 硬性验收门禁
```bash
uv run ruff check src/pan_cli/slots/sidhub.py src/pan_cli/slots/wpzyz.py src/pan_cli/slots/cinemafan.py tests/test_slots_builtin.py
uv run ruff format --check src/pan_cli/slots/sidhub.py src/pan_cli/slots/wpzyz.py src/pan_cli/slots/cinemafan.py tests/test_slots_builtin.py
uv run pytest tests/test_slots_builtin.py -q
```
通过标准：零 lint/format 报错，6 个测试全绿。
