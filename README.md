# pan-cli

`pan-cli` 聚合检索影视资源、验证百度网盘和夸克网盘分享，并在用户确认后转存到网易爆米花影视仓。`search`、`inspect`、`save`、`ls`、`doctor` 和 `auth` 共用一个 CLI。业务命令使用 `--json`，从标准输出读取结果。

## 下载与运行

首个发布标签为 `v0.1.0`。发布后，在仓库的 Releases 中选择当前系统和架构对应的制品，先核对同页 `SHA256SUMS`。

| 系统 | 制品 |
|---|---|
| Linux | `pan-cli-linux-amd64`、`pan-cli-linux-arm64` |
| macOS | `pan-cli-darwin-amd64`、`pan-cli-darwin-arm64` |
| Windows | `pan-cli-windows-amd64.exe` |

发布包包含 Python 运行时、锁定依赖和本地 PanSou。PanSou 随请求启动、退出，无需 Docker 或常驻服务。首次调用需要百度后端的操作时，`pan-cli` 会按需获取并校验官方 `bdpan` 3.9.0，保存到用户缓存。也可通过 `drives.baidu.bdpan_bin` 显式指定已准备的程序。

在 Windows PowerShell 中以 `Get-FileHash -Algorithm SHA256` 核对下载文件，随后运行 `./pan-cli-windows-amd64.exe doctor --json`。在 Linux 或 macOS 核对哈希后，用 `chmod +x` 授予下载文件执行权限，再从当前目录直接运行。下文以 `pan-cli` 为命令名，可替换为制品的实际路径。

## 配置与授权

从模板复制所需配置。发布制品默认在 Windows 的 `%APPDATA%\pan-cli`，以及 Linux 和 macOS 的 `$XDG_CONFIG_HOME/pan-cli`（未设置时为 `~/.config/pan-cli`）查找 `config.yaml`、`.env` 和 `plugins/`。用户也可用 `--config` 显式指定配置文件。夸克需要设置 `QUARK_COOKIE` 环境变量，或写入私有 `.env`。`pan-cli doctor --json` 在 `data` 中分别报告 PanSou、启用网盘和插槽的状态。[配置模板](config.example.yaml)

首次使用百度时，在同一用户与配置环境中完成授权：

1. 运行 `pan-cli auth baidu --json` 查询状态。`data.status` 为 `authenticated` 时可开始使用。为 `confirmation_required` 时，请用户明确确认启动授权。
2. 用户确认后运行 `pan-cli auth baidu --confirmed --json`。当状态为 `authorization_required` 时，只在当前会话把 `data.auth_url` 交给该用户打开。日志、工单和 CI 产物只记录脱敏状态。
3. 用户在浏览器批准后再次运行 `pan-cli auth baidu --json` 领取凭据。状态为 `authenticated` 后，再运行 `pan-cli doctor --json` 核对。

## 检索与转存

```powershell
pan-cli search '唐人街探案3' --drive all --limit 8 --json
pan-cli inspect c1 --session '<会话 ID>' --json
pan-cli save c1 --session '<会话 ID>' --dest '/影视仓/电影' --clean --rename '唐人街探案3 (2021)' --dry-run --json
```

会话 ID 取自 `meta.session_id`。确认候选和目标目录后移除 `--dry-run` 才会执行写入。百度目标始终受 `/apps/bdpan` 沙箱限制。出现 `submitted` 时，确认落盘后再报告完成。Agent 工作流参见 [pan-media-manager Skill](skills/pan-media-manager/SKILL.md)。

## 开发与发布

```powershell
uv sync --locked
uv run ruff check src tests
uv run ruff format --check src tests
uv run pytest -q
pwsh -File release/build.ps1
```

构建默认使用本机系统和架构。也可显式选择与运行器相符的 `-TargetOs` 和 `-TargetArch`，例如 `-TargetOs windows -TargetArch amd64`。PR 和主分支执行离线检查。维护者推送版本标签后，GitHub Actions 构建上述制品，并在通过对应平台冒烟后发布 `SHA256SUMS`。以该标签的实际工作流结果核对各平台状态。

修改前查看文件所有权和验收范围。架构与 CLI 契约见 [pan_cli.md](pan_cli.md)，变更入口见 [Specs](specs/README.md)，贡献规则见 [AGENTS.md](AGENTS.md)。
