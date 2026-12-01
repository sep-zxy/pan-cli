# pan-cli 聚合影视检索与双网盘转存架构规格文档（v1.0）

## 1. 项目概述与设计原则

`pan-cli` 是一个面向 AI Agent 调用的命令行工具，用于聚合检索多个影视网盘资源站，对百度网盘和夸克网盘的分享链接执行真实性验活与目录透视，并在用户确认后云端秒转存至指定影视仓目录，同时完成面向**网易爆米花**的垃圾文件清理与规范重命名。

### 核心设计原则

1. **最大化复用开源**：原版 `fish2018/pansou` 负责内置精选源（`qiwei`、`quarktv`）与全量兜底；百度网盘复用官方 `bdpan` CLI（一次 OAuth 授权，免维护 Cookie）；夸克网盘复用成熟的 Web 端异步转存协议。
2. **双轨插槽式扩展**：支持“声明式 YAML 规则（覆盖 80% 常规站）”与“Python 插件脚本（覆盖中转页、反爬等复杂站）”热插拔，新增站点不改动核心调度代码。
3. **Agent-First 协议**：严禁任何交互式终端菜单（TUI）；所有命令默认向 `stdout` 输出严格 JSON 信封，运行日志统一输出到 `stderr`；通过本地 SQLite 会话缓存发放短 ID（如 `c1`、`c2`），降低上下文消耗。
4. **网络与风控隔离**：资源站抓取按站点独立控制代理开关；百度与夸克网盘接口强制直连；采用“四级漏斗 + 低并发随机抖动”控制验活频次，防止触发网盘限流或 Cookie 失效。

---

## 2. 系统总体架构与数据流

系统自上而下分为四层，各层职责严格解耦：

1. **接入与会话层（CLI & Session Store）**
   * `pan-cli` 是唯一公开入口，基于 `Typer` 提供 `search`、`inspect`、`save`、`ls`、`doctor` 和 `auth`。跨平台制品的使用和校验见 [README](README.md)。
   * 使用本地 `SQLite` 持久化最近 24 小时的检索会话，保存已验活候选与未验活队列，支持 `--more` 增量验活与 `inspect` 子目录钻取。
2. **插槽检索层（Search Slots）**
   * **Tier 1 精选源（默认并发）**：
     * `pansou_primary`：按需启动本地 PanSou，仅查 `qiwei` 和 `quarktv`。
     * 自建 Python 插槽：`sidhub`、`wpzyz`、`cinemafan`。
     * 用户热插拔目录 `plugins/yaml/` 与 `plugins/custom/` 下的启用插件。
   * **Tier 2 兜底源（按需触发）**：
     * `pansou_primary`：精选插件 + 注册表中有效数最高的 10 个 TG 频道（`pansou.tg_channel_limit`），TG 与插件同层聚合。
* `pansou_fallback`：Tier 1 有效验活结果少于阈值（默认 3 条）、显式传 `--fallback`，或 `funnel.aggregate: true` 时与主搜并行执行，放开 PanSou 全量插件与 TG 频道源。
3. **四级漏斗与验活层（Funnel & Inspector）**
   * **聚合与配比**：`funnel.aggregate: true` 时自建精选源与 PanSou（精选插件 + Top 10 TG 频道）并行抓取，按 `funnel.source_mix`（默认 `[5, 5]`）分配验活名额；TG 频道数由 `pansou.tg_channel_limit` 控制。
   * **第 1 级（硬过滤）**：仅保留 `pan.baidu.com` 与 `pan.quark.cn` 链接，丢弃磁力与其他网盘。
   * **第 2 级（标准化去重与共识加权）**：抽取 `(drive_type, share_id)` 合并重复项，多站同时收录的链接获得共识加权分。
   * **第 3 级（标题粗排与批量验活）**：用 `guessit` 叠加中文画质词典粗排，按单网盘最大并发不超过 2、间隔 300~600ms 执行网盘只读验活；默认分批验活直到凑够 `--limit`（默认 10）条有效结果，全部未验活队列耗尽或达到 `funnel.max_inspections`（默认 60）次才停。只含目录的分享会自动下钻（最多两层、每个候选预算 4 次），把真实视频文件、总大小与清晰度写回候选；下钻后仍无视频且无体积的分享标记 `empty_share`。
   * **第 4 级（特征提取与风险标注）**：综合“资源站标题 + 网盘真实文件列表 + 体积”生成画质标签，并标记加密压缩包、广告空包或疑似混淆命名。
4. **存储与爆米花适配层（Drive Adapters & Post-Save Hook）**
   * **百度网盘**：异步调用官方 `bdpan` CLI，操作范围严格约束在 `/apps/bdpan/` 沙箱内（网易爆米花挂载 `我的应用数据/bdpan/影视仓` 即可对齐）。
   * **夸克网盘**：基于 `httpx` 直连 `drive-pc.quark.cn` 的 5 个核心端点，实现验活、目录透视、秒转存、清理与重命名。
   * **转存后钩子**：按配置自动清理推广图片、宣传文本及广告短片，并重命名为标准 TMDB 格式。

---

## 3. 技术栈与项目目录结构

### 推荐技术栈

* **语言与包管理**：Python 3.11+、`uv`
* **CLI 与数据校验**：`typer`、`pydantic` v2、`pydantic-settings`
* **网络与解析**：`httpx`（异步）、`beautifulsoup4`、`lxml`、`guessit`
* **本地辅助程序**：
  * `fish2018/pansou` 搜索核心，编译成短生命周期子进程，通过标准输入输出交换 JSON。
  * `bdpan`（百度网盘官方 CLI），由 `pan-cli` 按需获取固定版本，用户通过 `pan-cli auth` 授权。

### 目录结构

```text
pan-cli/
├── pyproject.toml                  # uv 项目配置与 pan-cli 入口脚本
├── native/pansou/                  # 本地 PanSou 入口及构建脚本
├── native/bdpan/                   # 官方百度网盘程序的项目内准备脚本
├── release/                       # 单文件制品构建与冒烟脚本
├── docker-compose.yml              # 可选的独立 PanSou 部署
├── config.example.yaml             # 核心配置文件模板
├── .env.example                    # 凭证模板，真实 .env 留在本地
├── src/
│   └── pan_cli/
│       ├── __init__.py
│       ├── main.py                 # Typer 入口与全局 JSON 异常拦截
│       ├── runtime.py              # 用户目录与按需获取的官方百度后端
│       ├── config.py               # 配置加载与路径/沙箱校验
│       ├── models.py               # 核心 Pydantic 模型与 Schema
│       ├── errors.py               # 标准错误码枚举与业务异常
│       ├── session_db.py           # SQLite 会话缓存与短 ID 分配
│       ├── core/
│       │   ├── orchestrator.py     # 并发检索、四级漏斗与兜底调度
│       │   ├── normalizer.py       # 链接清洗、提取码抽取、去重与打分
│       │   ├── media_parser.py     # guessit + 中文规则清晰度与风险识别
│       │   └── post_save.py        # 广告文件清理与爆米花规范重命名
│       ├── slots/
│       │   ├── base.py             # SearchSlot 基类与 RawCandidate 定义
│       │   ├── loader.py           # 内置与 plugins/ 目录动态加载器
│       │   ├── yaml_slot.py        # 声明式 YAML 插槽通用执行器
│       │   ├── pansou.py           # PanSou Primary / Fallback 插槽
│       │   ├── sidhub.py           # SeedHub 插槽（域名轮换+中转页解析+Cloudflare 过盾）
│       │   ├── wpzyz.py            # wpzyz.top 插槽
│       │   └── cinemafan.py        # cinemafan.org 插槽
│       └── drives/
│           ├── base.py             # DriveAdapter 抽象基类
│           ├── baidu_bdpan.py      # 官方 bdpan CLI 异步封装
│           └── quark_web.py        # 夸克 Web 接口异步客户端
├── plugins/                        # 热插拔扩展目录
│   ├── yaml/                       # 声明式站点配置 (*.yaml)
│   └── custom/                     # 自定义 Python 插槽 (*.py)
└── tests/
    ├── fixtures/                   # 站点离线 HTML/JSON 快照
    ├── test_normalizer.py
    ├── test_slots.py
    └── test_post_save.py
```

---

## 4. 配置与凭证规范

独立发布包从用户配置目录读取 `config.yaml` 和受信任的 `plugins/`。`--config` 优先指定配置文件。源码开发环境保留项目内配置和插件布局。

### 4.1 `.env`（凭证隔离）

```dotenv
# 夸克网盘 Web Cookie（从 pan.quark.cn 请求头复制）
QUARK_COOKIE="your_quark_cookie_here"

# 可选：若 PanSou 开启鉴权则填写
PANSOU_API_KEY=""
```

### 4.2 `config.yaml`（运行策略）

```yaml
network:
  proxy_url: "http://127.0.0.1:7897"   # 仅对声明 use_proxy: true 的插槽生效
  default_timeout_sec: 8.0
  user_agent: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"

pansou:
  base_url: ""                       # 本地运行。填入 URL 可连接独立部署。
  # primary_plugins 省略时使用精选源注册表评分最高的 12 个插件
  fallback_min_valid: 3                # Tier 1 有效验活数低于此值自动触发兜底
  fallback_timeout_sec: 12.0
  tg_channel_limit: 10                 # 主搜与兜底使用注册表中有效数最高的 10 个 TG 频道

funnel:
  default_inspect_limit: 10            # 单次默认验活数量上限
  per_drive_concurrency: 2             # 单网盘最大并发验活数
  jitter_ms: [300, 600]                # 验活请求随机休眠区间
  aggregate: true                      # 每次检索并行拉取聚合源（Tier 2），不再只在有效数不足时兜底
  source_mix: [5, 5]                   # 验活配比：自建精选源 : 聚合源（pansou:*）
  max_inspections: 60                  # 为凑够 --limit 自动续验，最多发起的验活请求数

session:
  db_path: "~/.local/share/pan-cli/sessions.db"
  ttl_hours: 24

slots:
  sidhub:
    enabled: true
    priority: 100
    use_proxy: false
    domains: ["https://sidhub.cc", "https://seedog.cc"]
    max_detail_pages: 3
    max_redirect_resolves: 8           # 限制中转页最大解析次数，防止请求风暴
    cf:                                # Cloudflare 过盾，见 §5.2.1
      enabled: true
      clearance: ""
      user_agent: ""
      browser: ""                      # 空=Playwright Chromium；chrome/msedge=本机渠道；或可执行文件路径
      headless: false
      timeout_sec: 90.0
  wpzyz:
    enabled: true
    priority: 85
    use_proxy: false
    domains: ["https://www.wpzyz.top"]
  cinemafan:
    enabled: true
    priority: 80
    use_proxy: false
    domains: ["https://www.cinemafan.org"]
    max_detail_pages: 3
  pansou_primary:
    enabled: true
    priority: 90
    use_proxy: false

drives:
  baidu:
    enabled: true
    bdpan_bin: "bdpan"                # 默认按需获取 3.9.0，也可指定官方程序的绝对路径
    sandbox_root: "/apps/bdpan"        # 官方 bdpan 强制沙箱前缀
    library_root: "/apps/bdpan/影视仓" # 与网易爆米花挂载目录保持一致
  quark:
    enabled: true
    cookie_env: "QUARK_COOKIE"
    library_root: "/影视仓"
    use_proxy: false                   # 强制直连，严禁走代理

post_save:
  clean_extensions: [".txt", ".url", ".htm", ".html", ".jpg", ".jpeg", ".png", ".gif", ".apk", ".exe"]
  clean_video_max_mb: 50               # 清理小于 50MB 的疑似广告短片
  keep_extensions: [".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".nfo"]
```

### 4.3 本地 PanSou

在源码目录用 PowerShell 7 和 Go 1.26 构建一次。构建脚本锁定 PanSou 上游提交并校验源码压缩包。

```powershell
pwsh -NoProfile -File native/pansou/build.ps1
uv run pan-cli doctor --json
```

本地程序位于 `build/pansou/`，由 `pan-cli` 按需启动，无监听端口，也无需启动 Docker。复制到其他环境时，可把程序放在 Python 解释器旁，或将 `PAN_CLI_PANSOU_BINARY` 设为程序的绝对路径。Go 只在构建时使用。

省略 `pansou.base_url` 或留空时使用本地程序。已有独立 PanSou 服务时，填入对应的 URL 即使用 HTTP 模式。`docker-compose.yml` 可用于独立部署。

### 4.4 百度后端与授权

`pan-cli` 优先使用显式配置的 `drives.baidu.bdpan_bin`。默认模式兼容项目内 `build/bdpan/`、已核验的用户缓存和 `PATH`。缺少可用后端时，从百度官方地址获取对应平台的 `bdpan` 3.9.0，核验 SHA-256 后原子写入用户缓存，可用 `PAN_CLI_CACHE_DIR` 覆盖缓存目录。

`pan-cli auth baidu --json` 返回授权状态。收到 `confirmation_required` 后由用户明确确认，Agent 才可传 `--confirmed` 申请授权链接。授权能力链接仅通过 `data.auth_url` 交给该用户，日志、工单和构建产物只保留脱敏状态。用户批准后再次运行不带 `--confirmed` 的命令领取凭据。凭据由百度后端保存在用户目录。同一流程需保持运行用户和配置一致。[授权步骤](README.md#配置与授权)

---

## 5. 插件插槽层设计（Search Slots）

### 5.1 统一数据模型与基类（`slots/base.py`）

```python
from abc import ABC, abstractmethod
from typing import Literal
from pydantic import BaseModel, Field

DriveType = Literal["baidu", "quark"]

class RawCandidate(BaseModel):
    source: str                      # 如 "sidhub" / "pansou:qiwei" / "pansou:fallback"
    source_title: str                # 资源站原始标题
    share_url: str                   # 原始分享链接
    passcode: str | None = None      # 提取码（可为空）
    drive_type: DriveType
    page_url: str | None = None      # 溯源详情页
    extra_tags: list[str] = Field(default_factory=list)

class SearchSlot(ABC):
    name: str
    tier: Literal["primary", "fallback"] = "primary"
    priority: int = 50
    use_proxy: bool = False

    @abstractmethod
    async def search(self, keyword: str, limit: int = 20) -> list[RawCandidate]:
        """执行检索并返回原始候选；单站超时或解析异常应抛出错误由调度器隔离，不得影响其他插槽。"""

    async def health_check(self) -> tuple[bool, str]:
        """返回 (是否健康, 诊断信息，如当前生效域名)。"""
        return True, "ok"
```

### 5.2 五大精选源与兜底源适配规范

| 插槽名 | 承载方式 | 抓取与解析策略 | 关键边界处理 |
|---|---|---|---|
| `sidhub` | Python 自建 | 搜索页 → 进入前 `max_detail_pages` 个匹配条目详情页 → 筛选百度/夸克中转链接 → 并发解析中转页拿真实网盘 URL 与提取码 | 1. 按 `domains` 顺序探测存活域名并在进程内缓存；2. 按链接标题画质优先排序，最多解析 `max_redirect_resolves` 条；3. 直接忽略磁力/迅雷/UC/阿里链接；4. 按 §5.2.1 复用 Cloudflare 放行 Cookie。 |
| `wpzyz` | Python 自建 | 搜索列表页/搜索接口单步请求 → 提取百度与夸克分享链接及提取码 | 过滤广告置顶或站内明确标记失效的条目。 |
| `cinemafan` | Python 自建 | 搜索页 → 进入匹配条目详情页 → 抽取 `Movie_Cloud` / `All_Cloud` 区块内的网盘链接与紧随其后的提取码 | 统一调用 `normalizer.extract_links_and_passcodes()` 处理同一段文本中的多组链接与提取码配对。 |
| `pansou_primary` | 本地 PanSou 或可选 HTTP | `src=plugin` 只查配置的插件，默认 `qiwei`、`quarktv` | 保留来源插件名，记为 `pansou:qiwei` 与 `pansou:quarktv`。 |
| `pansou_fallback` | 本地 PanSou 或可选 HTTP | 使用上游插件与 Telegram 频道，仅返回百度和夸克结果 | Tier 1 有效验活数低于阈值或显式传 `--fallback` 时触发。 |

### 5.2.1 SeedHub 的 Cloudflare 过盾

SeedHub 的三个入口域名对全部路径返回 `403` + `cf-mitigated: challenge`（Managed Challenge），
`httpx`、`cloudscraper`、`curl_cffi` 都拿不到正文；只有真实浏览器完成校验后签发的 `cf_clearance`
才能被 `httpx` 复用（Cookie 与签发时的 User-Agent、出口 IP 绑定）。

开启 `slots.sidhub.cf.enabled: true` 后：

1. 优先使用 `cf.clearance` 手动 Cookie，其次读本地缓存（用户配置目录 `sidhub_cf.json`，按域名保存 Cookie、UA 与过期时间），都没有时由 Playwright 打开浏览器通过校验并写入缓存。
2. 浏览器与 `httpx` 使用同一份 UA；`use_proxy: true` 时浏览器也走同一代理，避免出口 IP 不一致导致 Cookie 失效。
3. 请求被再次挑战时，丢弃缓存、重新获取一次并对同一域名重试；手动 Cookie 失效会直接提示更新，不再启动浏览器。
4. SeedHub 对同一 IP 的突发并发返回 `429`，因此所有站点请求串行排队、相邻间隔 0.8 秒；默认只解析 4 条中转链接，一次检索约 6 秒。

依赖与兜底：

```powershell
uv sync --extra cf                                  # 安装可选依赖 playwright
uv run playwright install chromium                  # 下载 Playwright 管理的 Chromium（约 130MB）
```

已有本机 Chrome/Edge 时无需下载浏览器，设置 `cf.browser: "chrome"`（或 `"msedge"`，也可填可执行文件绝对路径）。
无头模式会被 Cloudflare 判定为机器人，保持 `cf.headless: false`；无法装 Playwright 的环境可把浏览器
DevTools 里的 `cf_clearance` 与对应 UA 填进 `cf.clearance` / `cf.user_agent`。Cookie 属敏感凭据，
不得写入日志、测试夹具或提交仓库。

### 5.3 声明式 YAML 插槽规范（`plugins/yaml/*.yaml`）

新增常规静态或模板影视站时，只需在 `plugins/yaml/` 放入配置文件，无需编写 Python 代码：

```yaml
name: "example_movie_site"
enabled: true
priority: 70
use_proxy: false
domains:
  - "https://example-pan.com"

search:
  url: "{domain}/search?q={keyword}"
  method: "GET"
  item_selector: ".movie-list .item"
  title_selector: "h3 a::text"
  detail_url_selector: "h3 a::attr(href)"
  max_details: 3

detail:
  content_selector: ".download-box"
  # 留空则使用引擎内置的百度/夸克 URL + 4 位提取码通用正则提取器
  custom_link_regex: null
```

---

## 6. 四级漏斗、验活与会话缓存设计

### 6.1 标准化去重与评分规则（`core/normalizer.py`）

1. **URL 标准化**：
   * 百度网盘：统一提取 `/s/1xxxx` 中的 `surl`（去除 `1` 前缀差异及多余查询参数 `pwd=`，将 `pwd` 抽离到 `passcode` 字段）。
   * 夸克网盘：统一提取 `/s/{pwd_id}` 中的 `pwd_id`，抽离 URL 参数或邻近文本中的提取码。
2. **去重键**：以 `(drive_type, share_id)` 为主键合并跨站重复结果，合并 `sources` 列表并保留信息最完整的 `source_title` 与 `passcode`。
3. **粗排打分（`consensus_score` 0~100）**：
   * 来源权重基础分（如 `sidhub` 高于一般源）+ 跨站共识加分（每多 1 个独立站点收录加 15 分，封顶 30 分）+ 标题画质加分（`2160p/4K/REMUX`、原盘、高码、杜比视界、国粤双语/中字加分；枪版/`TC`/`TS`/`CAM` 扣分）。

### 6.2 风险检测与画质提取（`core/media_parser.py`）

* 先使用 `guessit` 解析真实视频文件名与资源站标题中的英文规格（分辨率、片源、编码、音轨、剧集季集）。
* 叠加中文影视词典补齐 `高码率`、`帧享`、`杜比视界`、`国语`、`粤语`、`中字`、`特效字幕`、`无删减`、`合集/全集`。
* 自动生成 `warnings` 枚举：
  * `ENCRYPTED_ARCHIVE`：文件列表以 `.zip`、`.rar`、`.7z`、`.001` 为主且缺少直接视频文件。
  * `SUSPECTED_OBFUSCATED_NAME`：网盘内文件名与搜索关键词完全无字符重合且长度异常，提示 Agent 结合体积与源站标题人工把关。
  * `CONTAINS_AD_FILES`：检测到二维码图片、`.url`、`.txt` 或小于 50MB 的疑似推广视频。
  * `SUBDIR_ONLY_NEEDS_INSPECT`：分享根目录仅有文件夹，尚未透视到实际视频文件，建议 Agent 调 `pan-cli inspect`。

### 6.3 SQLite 会话缓存表结构（`session_db.py`）

* `sessions(session_id PK, query, drive_filter, created_at, fallback_triggered, slot_stats_json)`
* `candidates(session_id, short_id, rank_score, drive_type, share_id, share_url, passcode, sources_json, source_title, status, inspection_json)`
  * `status` 取值：`pending`（待验活队列）、`valid`（验活有效）、`invalid`（已失效/空包）。
  * 当 Agent 调用 `pan-cli search --more <session_id> --limit 10` 时，直接从未验活的 `pending` 记录中按 `rank_score` 倒序取下一批执行验活，无需重新抓取资源站。

---

## 7. 双网盘存储适配器与爆米花后处理

### 7.1 统一适配器接口（`drives/base.py`）

```python
class DriveAdapter(ABC):
    drive_type: DriveType

    @abstractmethod
    async def inspect_share(
        self, share_url: str, passcode: str | None = None, sub_dir: str | None = None
    ) -> ShareInspection: ...

    @abstractmethod
    async def transfer(
        self,
        share_url: str,
        dest_dir: str,
        passcode: str | None = None,
        fsids: list[str] | None = None,
    ) -> TransferResult: ...

    @abstractmethod
    async def list_dir(self, path: str) -> list[RemoteFile]: ...

    @abstractmethod
    async def rename(self, path: str, new_name: str) -> bool: ...

    @abstractmethod
    async def delete(self, paths: list[str]) -> bool: ...

    @abstractmethod
    async def check_auth(self) -> AuthStatus: ...
```

### 7.2 百度适配器：`BaiduDriveAdapter`（封装官方 `bdpan`）

通过 `asyncio.create_subprocess_exec` 调用解析得到的官方 `bdpan` 程序并解析其 `--json` 输出。

| 抽象方法 | 底层 `bdpan` 命令 | 关键处理逻辑 |
|---|---|---|
| `check_auth` | `bdpan whoami --json`（或列出 `/apps/bdpan`） | 检测二进制是否存在及 OAuth 令牌是否有效，异常分别映射为 `BDPAN_NOT_FOUND` / `BDPAN_NOT_AUTHENTICATED`。 |
| `inspect_share` | `bdpan transfer list "<url>" [-p <pwd>] [--source-dir "<sub_dir>"] --page 1 --page-size 100 --json` | 解析分享内文件 `fsid`、`filename`、`size`、`isdir`；失效链接映射为 `SHARE_EXPIRED`。 |
| `transfer`（全量） | `bdpan transfer "<url>" [-p <pwd>] -d "<dest_dir>" --json` | 调用前校验目标路径必须位于 `sandbox_root`（`/apps/bdpan`）内，支持将相对路径（如 `/影视仓/电影`）自动补全为 `/apps/bdpan/影视仓/电影`；越界抛 `PATH_OUT_OF_SANDBOX`。 |
| `transfer`（选文件） | `bdpan transfer select "<url>" [-p <pwd>] --fsid "<id1,id2>" -d "<dest_dir>" --json` | 支持跳过广告文件直接选择性转存。返回 `submitted` 时保留任务状态。 |
| `list_dir` | `bdpan ls "<path>" --json` | 供 Agent 查重与后处理扫描。 |
| `rename` / `delete` | `bdpan rename "<path>" "<new_name>" --json` / `bdpan rm <paths...> --force --json` | `delete` 仅允许删除刚转存子目录内命中的垃圾文件，严禁对库根目录执行删除。 |

### 7.3 夸克适配器：`QuarkDriveAdapter`（Web 异步客户端）

创建独立 `httpx.AsyncClient(trust_env=False)`，强制不读取系统代理环境变量，直连 `https://drive-pc.quark.cn`：

1. **换取 `stoken`**：`POST /1/clouddrive/share/sharepage/token`（提交 `pwd_id`、`passcode`）。
2. **列分享文件**：`GET /1/clouddrive/share/sharepage/detail`（传入 `pwd_id`、`stoken`、`pdir_fid`）。
3. **转存与轮询**：`POST /1/clouddrive/share/sharepage/save` 获取 `task_id`，轮询 `GET /1/clouddrive/task` 直至任务完成（设超时上限 30 秒）。
4. **目录定位与创建**：`GET /1/clouddrive/file/sort` 逐级解析目标目录 `fid`，缺失层级通过 `POST /1/clouddrive/file` 自动创建。
5. **后处理**：`POST /1/clouddrive/file/rename` 与 `POST /1/clouddrive/file/delete`。
6. **失效快速失败**：遇到 HTTP 401 或登录态错误码，立即抛 `QUARK_COOKIE_EXPIRED`，不做无意义重试。

### 7.4 网易爆米花后处理规范（`core/post_save.py`）

* **安全清理边界（`--clean`）**：
  * 仅扫描**本次转存新产生的目标文件或文件夹内部**，绝不扫描父级影视仓目录。
  * 命中的扩展名（`.txt`/`.url`/`.jpg`/`.png`/`.apk` 等）或小于 `clean_video_max_mb` 的视频文件加入待删列表；**始终保护** `keep_extensions` 中的字幕文件（`.srt`/`.ass`/`.ssa`/`.vtt`）与 `.nfo` 文件。
  * 若整个分享包内只有小于 50MB 的视频文件（如本身是短片集），则跳过视频体积清理防止误删。
* **规范重命名（`--rename`）**：
  * 电影推荐格式：`片名 (年份)`（如 `唐人街探案3 (2021)`）。
  * 剧集推荐格式：`剧名 (年份)`，季目录保持 `Season 01` 或保留原始剧集结构以便爆米花识别。
  * 单视频文件转存时，可先自动建同名文件夹再移入或直接按规范重命名文件，避免根目录平铺杂乱。

---

## 8. CLI 子命令协议与 JSON Schema

### 8.1 子命令一览

| 命令 | 关键参数 | 说明 |
|---|---|---|
| `pan-cli search <keyword>` | `--drive [all\|baidu\|quark]`、`--limit 10`、`--fallback`、`--slots sidhub,wpzyz`、`--json` | 并发检索精选源、走四级漏斗验活并创建会话缓存。 |
| `pan-cli search --more <session_id>` | `--limit 10`、`--json` | 对现有会话剩余未验活队列继续验活下一批。 |
| `pan-cli inspect <candidate_id>` | `--session <session_id>`（默认取最近会话）、`--dir "<sub_dir>"`、`--json` | 钻取指定候选资源的子目录，确认剧集集数或外挂字幕。 |
| `pan-cli save <candidate_id>` | `--dest "<path>"`、`--fsids "id1,id2"`、`--clean`、`--rename "<name>"`、`--dry-run`、`--json` | 执行云端秒转存与爆米花后处理。 |
| `pan-cli ls` | `--drive [baidu\|quark]`、`--path "<path>"`、`--json` | 列出网盘指定目录，供 Agent 查重和确认目录规范。 |
| `pan-cli doctor` | `--json` | 一次性检查 PanSou 连通性、`bdpan` 授权、夸克 Cookie 有效性及各插槽健康状态。 |
| `pan-cli auth baidu` | `--confirmed`、`--json` | 查询状态。用户明确确认后可申请网页授权链接。批准后省略 `--confirmed` 领取凭据。 |

### 8.2 统一 JSON 响应信封

```json
{
  "ok": true,
  "command": "search",
  "data": {},
  "error": null,
  "meta": {
    "elapsed_ms": 2380,
    "session_id": "sess_9f8e7d",
    "fallback_triggered": false
  }
}
```

`auth` 的 `data.status` 为 `authenticated`、`confirmation_required` 或 `authorization_required`。需要用户在浏览器批准时，`data.auth_url` 提供官方授权链接。

### 8.3 `search` 的 `data` Schema 示例

```json
{
  "query": "唐人街探案3",
  "summary": {
    "raw_found": 26,
    "after_dedup": 14,
    "inspected": 8,
    "valid": 6,
    "remaining_uninspected": 6
  },
  "slot_stats": [
    { "slot": "sidhub", "status": "ok", "count": 14, "ms": 1120 },
    { "slot": "pansou:qiwei", "status": "ok", "count": 4, "ms": 380 },
    { "slot": "pansou:quarktv", "status": "ok", "count": 5, "ms": 390 },
    { "slot": "wpzyz", "status": "ok", "count": 2, "ms": 640 },
    { "slot": "cinemafan", "status": "timeout", "count": 0, "ms": 8000 }
  ],
  "candidates": [
    {
      "id": "c1",
      "drive": "quark",
      "sources": ["sidhub", "pansou:quarktv"],
      "consensus_score": 96,
      "source_title": "唐人街探案3 2021 4K HDR 高码率 国语中字",
      "share_url": "https://pan.quark.cn/s/xxxxxxxxxxxx",
      "passcode": null,
      "total_size_bytes": 16857746636,
      "total_size_human": "15.70 GB",
      "video_count": 1,
      "has_subdirs": false,
      "media_tags": {
        "resolution": "2160p",
        "source": "WEB-DL",
        "codec": "HEVC",
        "dynamic_range": ["HDR"],
        "audio": ["国语"],
        "subtitle": ["中字"]
      },
      "files_preview": [
        {
          "fsid": "fid_001",
          "name": "唐人街探案3.2021.2160p.HDR.mkv",
          "size_bytes": 16857746636,
          "is_dir": false,
          "is_video": true
        }
      ],
      "warnings": []
    }
  ]
}
```

### 8.4 `save` 的 `data` Schema 示例

```json
{
  "candidate_id": "c1",
  "drive": "quark",
  "status": "completed",
  "dest_dir": "/影视仓/电影",
  "saved_root_path": "/影视仓/电影/唐人街探案3 (2021)",
  "saved_files": [
    "/影视仓/电影/唐人街探案3 (2021)/唐人街探案3.2021.2160p.HDR.mkv"
  ],
  "post_save": {
    "cleaned_files": ["关注公众号.jpg", "防失联.txt"],
    "renamed_from": "唐探3-4K分享包",
    "renamed_to": "唐人街探案3 (2021)"
  }
}
```

### 8.5 错误响应对象与标准错误码

```json
{
  "ok": false,
  "command": "save",
  "data": null,
  "error": {
    "code": "QUARK_COOKIE_EXPIRED",
    "message": "夸克网盘 Cookie 已失效（HTTP 401），请更新 .env 中的 QUARK_COOKIE。",
    "retryable": false,
    "hint": "更新后运行 pan-cli doctor 验证状态"
  },
  "meta": {
    "elapsed_ms": 215
  }
}
```

| 错误码 | 触发场景 | Agent 应对策略 |
|---|---|---|
| `PANSOU_UNREACHABLE` | 本地程序启动失败、超时，或远程 PanSou 无法连接 | 查看 `doctor` 诊断并继续展示其他插槽结果。 |
| `BDPAN_NOT_FOUND` | 无可用官方程序，且自动获取未成功 | 查看错误提示，核对网络、缓存权限或 `drives.baidu.bdpan_bin`。 |
| `BDPAN_NOT_AUTHENTICATED` | `bdpan` 缺少有效授权 | 使用 `pan-cli auth baidu --json`，待用户确认后进入浏览器授权流程。 |
| `PATH_OUT_OF_SANDBOX` | 百度目标目录超出 `/apps/bdpan/` | 自动修正为 `/apps/bdpan/...` 路径后重试。 |
| `QUARK_COOKIE_EXPIRED` | 夸克 Cookie 失效 | 暂停夸克操作，明确提醒用户更新 `.env` 中的 `QUARK_COOKIE`。 |
| `SESSION_EXPIRED` | 短 ID 所属会话超期或不存在 | 自动重新执行一次 `search`。 |
| `SHARE_EXPIRED` / `PASSCODE_INVALID` | 链接在搜索后失效或提取码错 | 向用户说明并推荐列表中的次优候选。 |
| `QUOTA_EXCEEDED` | 目标网盘剩余空间不足 | 提醒用户清理空间或改存另一网盘的同片候选。 |
| `RATE_LIMITED` | 网盘短时风控限流 | 停止继续 `--more` 验活，基于现有有效结果让用户选择。 |

---

## 9. 配套 Agent 调用规范

[pan-media-manager Skill](skills/pan-media-manager/SKILL.md) 维护查重、检索与钻取、候选确认、转存反馈四步，并说明授权及异常处理。交付给 Agent 时使用该目录中的 `SKILL.md`。

---

## 10. 分阶段实施路线与验收清单

### 阶段 1：底座与双网盘 MVP
* [ ] 构建本地 PanSou，确认精选搜索只调用 `qiwei` 和 `quarktv`。
* [ ] 完成 `pyproject.toml`、`config.py`、`models.py`、`errors.py`、`session_db.py`。
* [ ] 实现 `BaiduDriveAdapter`（接 `bdpan`）与 `QuarkDriveAdapter`（Web 5 接口）。
* [ ] 跑通 `pan-cli doctor`、`pan-cli ls` 以及仅靠 `PanSouPrimarySlot` 的 `search -> save` 全链路。

### 阶段 2：三大自建插槽与四级漏斗
* [ ] 实现 `sidhub.py`（域名探测 + 限量中转页解析）、`wpzyz.py`、`cinemafan.py`，并为每个站点保存离线 HTML/JSON Fixture 单元测试。
* [ ] 实现 `normalizer.py`（标准化去重与共识加权）、`media_parser.py`（`guessit` + 中文画质词典及风险标注）。
* [ ] 接入 `PanSouFallbackSlot` 自动兜底触发逻辑与 `search --more` 分页验活。

### 阶段 3：网易爆米花后处理与声明式插槽
* [ ] 实现 `inspect` 子目录钻取与 `save --fsids` 选择性转存。
* [ ] 实现 `post_save.py` 的 `--clean` 垃圾清理（带安全目录边界与字幕保护）与 `--rename` 规范重命名。
* [ ] 完成 `yaml_slot.py` 加载器，编写 1 个示例 YAML 插槽验证热插拔生效。

### 阶段 4：Agent 集成与端到端实测
* [ ] 部署 `SKILL.md` 至本地 Agent 环境。
* [ ] 实测 1 部电影（如《唐人街探案3》）与 1 部多季剧集的“查重 → 检索 → 验活 → 转存清理重命名 → 网易爆米花扫库刮削”完整闭环。
