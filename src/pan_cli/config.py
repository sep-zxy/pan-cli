"""Configuration loading, .env secrets, and Baidu sandbox path validation."""

from __future__ import annotations

import os
import posixpath
from contextlib import suppress
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from pan_cli.errors import ErrorCode, PanCliError

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
)


class NetworkConfig(BaseModel):
    proxy_url: str | None = "http://127.0.0.1:7897"
    default_timeout_sec: float = 8.0
    user_agent: str = DEFAULT_USER_AGENT


class PanSouConfig(BaseModel):
    base_url: str = "http://127.0.0.1:8888"
    primary_plugins: list[str] = Field(default_factory=lambda: ["qiwei", "quarktv"])
    fallback_min_valid: int = 3
    fallback_timeout_sec: float = 12.0
    sources_registry_path: str = "sources_registry.json"
    tg_channel_limit: int = 10


class FunnelConfig(BaseModel):
    default_inspect_limit: int = 10
    per_drive_concurrency: int = 2
    jitter_ms: tuple[int, int] = (300, 600)
    # 每次检索是否都并行拉取 Tier 2 聚合源（PanSou 插件 + TG 频道），而不只在有效数不足时兜底。
    aggregate: bool = False
    # 验活配比：自建精选源（sidhub/cinemafan/wpzyz） : 聚合源（pansou:*），如 5:5。
    source_mix: tuple[int, int] = (5, 5)
    # 单次检索最多验活请求数：为保证凑够 --limit 条有效结果，会分批继续验活，超过此上限才停。
    max_inspections: int = 60


class SessionConfig(BaseModel):
    db_path: str = "~/.local/share/pan-cli/sessions.db"
    ttl_hours: int = 24


class CfBypassConfig(BaseModel):
    """Cloudflare clearance settings for a site slot (Spec 14).

    `enabled` turns on browser-minted `cf_clearance` reuse; `clearance`/`user_agent`
    keep a manual escape hatch for machines without Playwright.
    """

    enabled: bool = False
    clearance: str = ""
    user_agent: str = ""
    browser: str = ""
    headless: bool = False
    timeout_sec: float = 90.0


class SlotConfig(BaseModel):
    enabled: bool = True
    priority: int = 50
    use_proxy: bool = False
    domains: list[str] = Field(default_factory=list)
    max_detail_pages: int = 3
    max_redirect_resolves: int = 12
    cf: CfBypassConfig = Field(default_factory=CfBypassConfig)


class BaiduDriveConfig(BaseModel):
    enabled: bool = True
    bdpan_bin: str = "bdpan"
    sandbox_root: str = "/apps/bdpan"
    library_root: str = "/apps/bdpan/影视仓"


class QuarkDriveConfig(BaseModel):
    enabled: bool = True
    cookie_env: str = "QUARK_COOKIE"
    library_root: str = "/影视仓"
    use_proxy: bool = False


class DrivesConfig(BaseModel):
    baidu: BaiduDriveConfig = Field(default_factory=BaiduDriveConfig)
    quark: QuarkDriveConfig = Field(default_factory=QuarkDriveConfig)


class PostSaveConfig(BaseModel):
    clean_extensions: list[str] = Field(
        default_factory=lambda: [
            ".txt",
            ".url",
            ".htm",
            ".html",
            ".jpg",
            ".jpeg",
            ".png",
            ".gif",
            ".apk",
            ".exe",
        ]
    )
    clean_video_max_mb: int = 50
    keep_extensions: list[str] = Field(
        default_factory=lambda: [".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".nfo"]
    )


class EnvSecrets(BaseSettings):
    """Sensitive credentials loaded exclusively from environment / .env."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    quark_cookie: str = Field(default="", alias="QUARK_COOKIE")
    pansou_api_key: str = Field(default="", alias="PANSOU_API_KEY")


def bundled_sources_registry_path() -> Path:
    """Return path to the package-bundled curated sources registry."""
    return Path(__file__).resolve().parent / "sources_registry.json"


def _default_slots() -> dict[str, SlotConfig]:
    return {
        "sidhub": SlotConfig(
            enabled=True,
            priority=100,
            use_proxy=False,
            domains=["https://sidhub.cc", "https://seedog.cc"],
            max_detail_pages=3,
            max_redirect_resolves=8,
        ),
        "wpzyz": SlotConfig(
            enabled=False,
            priority=85,
            use_proxy=False,
            domains=["https://www.wpzyz.top"],
        ),
        "cinemafan": SlotConfig(
            enabled=True,
            priority=80,
            use_proxy=False,
            domains=["https://www.cinemafan.org"],
            max_detail_pages=3,
        ),
        "pansou_primary": SlotConfig(
            enabled=True,
            priority=90,
            use_proxy=False,
        ),
    }


class AppConfig(BaseModel):
    """Complete runtime configuration for pan-cli."""

    network: NetworkConfig = Field(default_factory=NetworkConfig)
    pansou: PanSouConfig = Field(default_factory=PanSouConfig)
    funnel: FunnelConfig = Field(default_factory=FunnelConfig)
    session: SessionConfig = Field(default_factory=SessionConfig)
    slots: dict[str, SlotConfig] = Field(default_factory=_default_slots)
    drives: DrivesConfig = Field(default_factory=DrivesConfig)
    post_save: PostSaveConfig = Field(default_factory=PostSaveConfig)
    secrets: EnvSecrets = Field(default_factory=EnvSecrets)

    @model_validator(mode="before")
    @classmethod
    def _merge_default_slots(cls, data: Any) -> Any:
        if not isinstance(data, dict) or not isinstance(data.get("slots"), dict):
            return data
        merged = {name: cfg.model_dump() for name, cfg in _default_slots().items()}
        for name, value in data["slots"].items():
            if isinstance(value, dict) and isinstance(merged.get(name), dict):
                merged[name] = {**merged[name], **value}
            else:
                merged[name] = value
        return {**data, "slots": merged}

    def resolved_db_path(self) -> Path:
        return Path(self.session.db_path).expanduser()

    def resolved_sources_registry_path(self, *, for_write: bool = False) -> Path:
        candidate = Path(self.pansou.sources_registry_path).expanduser()
        if candidate.is_absolute() or candidate.exists():
            return candidate
        if os.environ.get("PAN_CLI_RELEASE") == "1":
            user_file = user_config_dir() / candidate.name
            if user_file.exists():
                return user_file
            if for_write:
                bundled = bundled_sources_registry_path()
                if bundled.is_file():
                    user_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    user_file.write_bytes(bundled.read_bytes())
                return user_file
        if not for_write:
            bundled = bundled_sources_registry_path()
            if bundled.is_file():
                return bundled
        return candidate

    def get_quark_cookie(self) -> str:
        env_key = self.drives.quark.cookie_env
        if env_key == "QUARK_COOKIE" and self.secrets.quark_cookie:
            return self.secrets.quark_cookie
        if env_val := os.environ.get(env_key, ""):
            return env_val
        cookie_file = quark_cookie_path()
        if cookie_file.is_file():
            return cookie_file.read_text(encoding="utf-8").strip()
        return ""


def resolve_baidu_sandbox_path(
    raw_path: str,
    *,
    sandbox_root: str = "/apps/bdpan",
    library_root: str = "/apps/bdpan/影视仓",
) -> str:
    """Validate and normalize a Baidu Netdisk path inside `sandbox_root`.

    Rules:
    - Reject empty paths, backslashes normalized to '/', and any '..' traversal.
    - Paths already under `sandbox_root` (exact match or prefix + '/') are normalized and allowed.
    - Relative paths (not starting with '/') are rooted under `sandbox_root`.
    - Library-relative shortcuts (e.g. '/影视仓/电影' under '/apps/bdpan/影视仓')
      are automatically prefixed with `sandbox_root`.
    - Any other root-anchored path (e.g. '/apps/other', '/我的资源') raises PATH_OUT_OF_SANDBOX.
    """
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned:
        raise PanCliError(
            ErrorCode.PATH_OUT_OF_SANDBOX,
            "百度网盘目标路径不能为空。",
            hint=f"请使用位于 {sandbox_root} 内的路径，例如 {library_root}",
        )

    parts = [part for part in cleaned.split("/") if part and part != "."]
    if ".." in parts:
        raise PanCliError(
            ErrorCode.PATH_OUT_OF_SANDBOX,
            f"路径 {raw_path!r} 包含非法上级目录跳转 '..'，超出沙箱 {sandbox_root}。",
            hint=f"请改用 {library_root} 下的路径",
        )

    norm_sandbox = posixpath.normpath(sandbox_root.strip().replace("\\", "/") or "/apps/bdpan")
    norm_library = posixpath.normpath(
        library_root.strip().replace("\\", "/") or "/apps/bdpan/影视仓"
    )

    library_subpath = ""
    if norm_library.startswith(norm_sandbox + "/"):
        library_subpath = "/" + norm_library[len(norm_sandbox) + 1 :]

    if cleaned.startswith("/"):
        norm_input = posixpath.normpath(cleaned)
        if norm_input == norm_sandbox or norm_input.startswith(norm_sandbox + "/"):
            return norm_input
        if library_subpath and (
            norm_input == library_subpath or norm_input.startswith(library_subpath + "/")
        ):
            return posixpath.normpath(norm_sandbox + norm_input)
        raise PanCliError(
            ErrorCode.PATH_OUT_OF_SANDBOX,
            f"百度网盘路径 {raw_path!r} 超出沙箱目录 {norm_sandbox}。",
            hint=f"请将路径修正为 {norm_sandbox}/... 后重试",
        )

    return posixpath.normpath(f"{norm_sandbox}/{'/'.join(parts)}")


def user_config_dir() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "pan-cli"


def quark_cookie_path() -> Path:
    """Return persistent local file path for saved Quark Web Cookie."""
    return user_config_dir() / "quark_cookie"


def save_quark_cookie(cookie: str) -> Path:
    """Persist Quark Web Cookie atomically with owner-only permissions."""
    target = quark_cookie_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(cookie.strip(), encoding="utf-8")
    with suppress(OSError):
        tmp.chmod(0o600)
    tmp.replace(target)
    return target


def load_config(
    config_path: str | Path | None = None,
    *,
    env_file: str | Path | None = None,
) -> AppConfig:
    """Load AppConfig from YAML file (if present) and .env secrets."""
    if os.environ.get("PAN_CLI_RELEASE") == "1":
        default_path = user_config_dir() / "config.yaml"
        if env_file is None:
            env_file = user_config_dir() / ".env"
    else:
        default_path = Path("config.yaml")
    resolved_path = Path(
        config_path or os.environ.get("PAN_CLI_CONFIG") or default_path
    ).expanduser()

    data: dict = {}
    if config_path is not None and not resolved_path.exists():
        raise PanCliError(
            ErrorCode.CONFIG_ERROR,
            f"配置文件不存在: {resolved_path}",
            hint="请复制 config.example.yaml 为 config.yaml 或检查 --config 路径",
        )

    if resolved_path.exists():
        try:
            loaded = yaml.safe_load(resolved_path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise PanCliError(
                ErrorCode.CONFIG_ERROR,
                f"配置文件 YAML 解析失败: {exc}",
            ) from exc
        if loaded is None:
            data = {}
        elif isinstance(loaded, dict):
            data = loaded
        else:
            raise PanCliError(
                ErrorCode.CONFIG_ERROR,
                "配置文件根节点必须是 YAML 对象映射。",
            )

    try:
        secrets = EnvSecrets(_env_file=env_file) if env_file is not None else EnvSecrets()
        return AppConfig(**data, secrets=secrets)
    except Exception as exc:
        raise PanCliError(
            ErrorCode.CONFIG_ERROR,
            f"配置校验失败: {exc}",
        ) from exc
