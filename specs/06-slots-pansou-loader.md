# Spec 06: PanSou 插槽、声明式 YAML 插槽与插件加载器（`slots/pansou.py`, `yaml_slot.py`, `loader.py`）

- **Wave**: Wave 2（Wave 1 验收通过后，可与 Spec 07、08 完全并行）
- **前置依赖**: Phase 0 骨架 + Spec 04（`extract_links_and_passcodes`）

## 1. 文件所有权边界
- **Owned Files（仅允许修改/创建）**：
  - `src/pan_cli/slots/pansou.py`
  - `src/pan_cli/slots/yaml_slot.py`
  - `src/pan_cli/slots/loader.py`
  - `tests/test_slots_pansou_loader.py`
  - `tests/fixtures/slots/pansou_*.json`
  - `tests/fixtures/slots/yaml_*.html`
- **Read-Only Dependencies（严禁修改）**：
  - `src/pan_cli/slots/base.py`、`src/pan_cli/slots/sidhub.py`、`wpzyz.py`、`cinemafan.py`、`src/pan_cli/core/normalizer.py`、`src/pan_cli/config.py`、`src/pan_cli/errors.py`

## 2. 精确实现规格
1. **`slots/pansou.py`**（`pan_cli.md` §5.2）：
   - `PanSouPrimarySlot`：`POST {pansou.base_url}/api/search`，JSON body `{"kw": keyword, "cloud_types": ["baidu", "quark"], "plugins": config.pansou.primary_plugins}`；若 `secrets.pansou_api_key` 非空，请求头加 `Authorization: Bearer <key>`。
   - `PanSouFallbackSlot`：`POST {pansou.base_url}/api/search`，JSON body `{"kw": keyword, "cloud_types": ["baidu", "quark"]}`（不限制 `plugins`，放开全量与 TG），使用 `config.pansou.fallback_timeout_sec`。
   - 解析 PanSou 响应 `data.merged_by_type`（兼容 `{ "baidu": [...], "quark": [...] }` 列表项含 `url`/`password`/`note`/`source`）：
     - 若原条目 `source` 如 `"plugin:qiwei"` 或 `"qiwei"`，保留来源为 `pansou:qiwei` / `pansou:quarktv`；Fallback 中 TG 源记为 `pansou:tg` 或 `pansou:<source>`。
   - 连接拒绝/超时时，抛出 `PanCliError(ErrorCode.PANSOU_UNREACHABLE, ..., retryable=True)`，供调度器隔离处理或 `doctor` 汇报。
   - `health_check()`：探测 `GET {base_url}/api/health`（或轻量请求），连通返回 `(True, base_url)`，否则 `(False, error_msg)`。
2. **`slots/yaml_slot.py`**（`pan_cli.md` §5.3）：
   - 加载 YAML 定义：`name`、`enabled`、`priority`、`use_proxy`、`domains`、`search.{url, method, item_selector, title_selector, detail_url_selector, max_details}`、`detail.{content_selector, custom_link_regex}`。
   - 支持 CSS selector 尾部伪属性语法：`::text` 与 `::attr(<name>)`（基于 BeautifulSoup4 解析）。
   - 执行步骤：按 `domains` 取首个可用域替换 `{domain}` 与 `{keyword}`（URL 编码）-> 请求列表页 -> 提取前 `max_details` 条详情链接（相对路径自动 `urljoin`）-> 并发抓取详情页抽取 `content_selector` 区域 -> 若 `custom_link_regex` 为空，调用 `normalizer.extract_links_and_passcodes()` 提取并归属当前插件 `name`；若提供 `custom_link_regex`，用该正则提取后同样标准化为 `RawCandidate`。
3. **`slots/loader.py`**：
   - `build_slot_http_client(config, *, use_proxy=False, timeout_sec=None, transport=None)`：
     - 若 `use_proxy=True` 且 `config.network.proxy_url` 非空，传 `proxy=config.network.proxy_url`；否则不传代理且设置 `trust_env=False`（避免受宿主机代理环境变量污染）。
   - `load_slots(config, *, plugins_dir="plugins", include_fallback=False)`：
     - 根据 `config.slots` 加载已启用的内置插槽（`SidhubSlot`、`WpzyzSlot`、`CinemafanSlot`、`PanSouPrimarySlot`）；`include_fallback=True` 时附加 `PanSouFallbackSlot`。
     - 扫描 `{plugins_dir}/yaml/*.yaml` 加载 `enabled: true` 的 `YamlSearchSlot`（忽略 `*.yaml.example`）。
     - 扫描 `{plugins_dir}/custom/*.py` 动态导入 `SearchSlot` 子类实例。
     - 按 `priority` 降序返回。

## 3. 测试白名单（`tests/test_slots_pansou_loader.py`）
**仅允许实现以下 7 个测试函数（使用 `httpx.MockTransport` 与 `tmp_path`），严禁额外编写凑数测试**：
1. `test_pansou_primary_sends_restricted_plugins_and_tags_sources()`: 校验请求 body 仅含 `primary_plugins` 与 `["baidu","quark"]`，且输出 `RawCandidate.source` 为 `pansou:qiwei` 与 `pansou:quarktv`。
2. `test_pansou_fallback_omits_plugin_filter()`: 校验 `PanSouFallbackSlot` 请求 body 不传 `plugins` 字段。
3. `test_pansou_connection_error_raises_pansou_unreachable()`: 模拟 `httpx.ConnectError`，校验抛出 `PANSOU_UNREACHABLE`。
4. `test_yaml_slot_parses_list_and_detail_with_builtin_extractor(tmp_path: Path)`: 用离线列表+详情 HTML 夹具验证 `::text`/`::attr(href)` 解析与 `RawCandidate` 抽取。
5. `test_yaml_slot_supports_custom_link_regex(tmp_path: Path)`: 验证配置了 `custom_link_regex` 时按自定义正则提取链接。
6. `test_build_slot_http_client_respects_use_proxy_isolation()`: 验证 `use_proxy=False` 不启用代理且 `trust_env=False`；`use_proxy=True` 读取 `config.network.proxy_url`。
7. `test_load_slots_loads_yaml_and_custom_py_sorted_by_priority(tmp_path: Path)`: 在 `tmp_path/yaml` 放 1 个启用 + 1 个禁用 YAML、在 `tmp_path/custom` 放 1 个自定义 `SearchSlot`，验证过滤禁用项并按 `priority` 降序加载。

## 4. 硬性验收门禁
```bash
uv run ruff check src/pan_cli/slots/pansou.py src/pan_cli/slots/yaml_slot.py src/pan_cli/slots/loader.py tests/test_slots_pansou_loader.py
uv run ruff format --check src/pan_cli/slots/pansou.py src/pan_cli/slots/yaml_slot.py src/pan_cli/slots/loader.py tests/test_slots_pansou_loader.py
uv run pytest tests/test_slots_pansou_loader.py -q
```
通过标准：零 lint/format 报错，7 个测试全绿。
