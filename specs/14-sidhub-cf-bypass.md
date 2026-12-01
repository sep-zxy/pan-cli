# Spec 14: SeedHub 插槽 Cloudflare 过盾（`sidhub.py` + 配置扩展）

- **Wave**: Wave 4（独立增量，可与任意后续 Spec 并行）
- **前置依赖**: Spec 07（`SidhubSlot`）、Spec 09（配置装载）
- **背景**: SeedHub 三个入口域名（`www.seedhub.cc`、`sidhub.cc`、`seedog.cc`）对全部路径返回
  `HTTP 403` + `cf-mitigated: challenge`（Cloudflare Managed Challenge）。仅靠 `httpx` 或
  `cloudscraper`/`curl_cffi`（参考 `CaliCastle/seedhub-cli` 的 `create_scraper()`）均无法拿到
  页面正文；实测只有真实浏览器完成 JS/Turnstile 校验后签发的 `cf_clearance` Cookie 可被
  `httpx` 复用（Cookie 与签发时的 `User-Agent`、出口 IP 绑定）。

## 1. 文件所有权边界

- **Owned Files（仅允许修改/创建）**：
  - `src/pan_cli/slots/sidhub.py`
  - `src/pan_cli/config.py`（仅新增 `CfBypassConfig` 与 `SlotConfig.cf` 字段，不得改动既有字段语义）
  - `tests/test_slots_sidhub_cf.py`
  - `config.example.yaml`、`pyproject.toml`（仅新增 `cf` 可选依赖）、`pan_cli.md`、`specs/README.md`
- **Read-Only Dependencies（严禁修改）**：
  - `src/pan_cli/slots/base.py`、`src/pan_cli/core/normalizer.py`、`src/pan_cli/errors.py`、
    `src/pan_cli/slots/loader.py`、`src/pan_cli/core/orchestrator.py`、`tests/test_slots_builtin.py`

## 2. 精确实现规格

### 2.1 配置契约（`config.py`）
```yaml
slots:
  sidhub:
    cf:
      enabled: false          # 开启后自动获取并复用 Cloudflare 放行 Cookie
      clearance: ""           # 可选：手动粘贴浏览器 cf_clearance（优先于自动获取）
      user_agent: ""          # 手动 Cookie 必须配套的 UA；留空回落到 network.user_agent
      browser: ""             # 空=Playwright 自带 Chromium；"chrome"/"msedge"=本机渠道；也可填可执行文件绝对路径
      headless: false         # 实测无头模式会被判定为机器人，默认有头
      timeout_sec: 90.0       # 浏览器等待校验通过的上限
```
- 新增 `CfBypassConfig`（Pydantic BaseModel）并挂到 `SlotConfig.cf`，默认值如上；既有 YAML 无需改动即可加载。
- 未开启 `cf.enabled` 时插槽行为与 Spec 07 完全一致（不依赖 Playwright）。

### 2.2 放行 Cookie 生命周期（`sidhub.py`）
1. **来源优先级**：`cf.clearance` 手动 Cookie → 本地缓存 → 浏览器自动获取。
2. **本地缓存**：`user_config_dir()/sidhub_cf.json`，按 host 保存
   `{cookie, domain, user_agent, expires_at}`，写入用临时文件 + `replace` 原子替换并尽力 `chmod 0600`；
   过期（提前 60 秒）或缺失时才重新获取。
3. **浏览器获取**：在 `asyncio.to_thread` 中调用 Playwright 同步 API（延迟导入，缺失时抛出带
   `hint` 的 `PanCliError(SLOT_ERROR)`），打开目标域名、等待标题脱离挑战页
   （`Just a moment...`/`请稍候…` 等），读取 `cf_clearance` Cookie 与真实 `navigator.userAgent`。
   插槽声明 `use_proxy: true` 且 `network.proxy_url` 非空时，浏览器同样走该代理，保证出口 IP 与
   `httpx` 一致。浏览器必须 `finally` 关闭，不得残留子进程。
4. **注入**：`_session()` 建立 `httpx.AsyncClient` 后写入 `User-Agent` 与 Cookie，再交给搜索流程；
   中转页解析沿用同一 client，因此同样携带放行 Cookie。
5. **挑战重试**：收到 Cloudflare 挑战时（`cf-mitigated: challenge` 或 403/503 的挑战页）丢弃缓存、
   重新获取一次并对同一域名重试；手动 Cookie 失效时不再自动获取，直接抛出带更新提示的错误。
   同一域名只重试一次，避免无限循环。`health_check()` 采用相同的一次性重试语义。
6. **限流退避**：SeedHub 对同一 IP 的突发并发会返回 `429`（实测 12 并发大量 429、1 秒间隔偶发）。
   所有站点请求串行排队、相邻请求至少间隔 0.8 秒；中转页并发上限 3；万一仍收到 `429`，按
   `Retry-After`（缺省 2/4 秒 + 0–1 秒抖动，封顶 10 秒）最多重试 2 次。
   默认 `max_redirect_resolves: 4`，一次检索 8 个请求（1 搜索页 + 3 详情页 + 4 中转页），
   实测约 6 秒、无 `429`。
7. **错误提示**：未开启过盾时挑战错误须提示在 `slots.sidhub.cf` 中开启 `enabled` 或填写 `clearance`。

### 2.3 依赖与文档
- `pyproject.toml` 新增可选依赖组 `cf = ["playwright>=1.40"]`；默认安装不引入浏览器依赖。
- `config.example.yaml`、`pan_cli.md`（§5.2 与配置示例）说明开启方式、浏览器渠道与手动 Cookie 用法。
- **禁止**记录或输出 Cookie 值到 `stdout`、日志与测试夹具。

## 3. 测试白名单（`tests/test_slots_sidhub_cf.py`）
**仅允许实现以下 5 个测试函数**（全部离线：`httpx.MockTransport` + 注入假 `cf_solver`，禁止真实浏览器与网络）：
1. `test_sidhub_cf_reuses_cached_clearance_cookie_and_user_agent()`: 缓存中有未过期 Cookie 时，
   所有请求都带该 Cookie 与配套 UA，且不调用求解器。
2. `test_sidhub_cf_refreshes_clearance_once_after_challenge()`: 缓存 Cookie 被判挑战（403 +
   `cf-mitigated: challenge`），求解器只被调用一次，用新 Cookie 重试成功并落盘缓存。
3. `test_sidhub_cf_disabled_keeps_original_challenge_error()`: 未开启 `cf.enabled` 时仍抛出
   挑战错误，消息提示 `cf.enabled`/`cf.clearance` 配置位置，且不调用求解器。
4. `test_sidhub_cf_solver_failure_reports_actionable_hint()`: 求解器抛错时向上抛出
   `PanCliError(SLOT_ERROR)`，`hint` 同时包含 Playwright 安装方式与手动 Cookie 兜底。
5. `test_sidhub_cf_rate_limit_backs_off_then_retries()`: 搜索页首次返回 `429` + `Retry-After: 0`
   时自动重试一次并成功，手动 Cookie 不被替换。

## 4. 硬性验收门禁
```bash
uv run ruff check src/pan_cli/slots/sidhub.py src/pan_cli/config.py tests/test_slots_sidhub_cf.py
uv run ruff format --check src/pan_cli/slots/sidhub.py src/pan_cli/config.py tests/test_slots_sidhub_cf.py
uv run pytest tests/test_slots_sidhub_cf.py tests/test_slots_builtin.py -q
```
通过标准：零 lint/format 报错；新增 5 个测试全绿且 Spec 07 的 6 个测试不回归。
真实网络验证单独人工执行：开启 `cf.enabled` 后 `pan-cli doctor` 应显示 `sidhub` 健康，
`pan-cli search <片名> --slots sidhub` 返回夸克/百度候选。
