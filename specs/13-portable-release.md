# Spec 13 跨平台单文件发布

## 文件所有权

- 运行时与百度接入：`src/pan_cli/runtime.py`、`src/pan_cli/drives/baidu_bdpan.py`、`tests/test_baidu_adapter.py`。
- CLI 与 PanSou：`src/pan_cli/main.py`、`src/pan_cli/slots/pansou.py`、`src/pan_cli/slots/loader.py`、`src/pan_cli/config.py`、`tests/test_cli.py`。
- 构建和验收：`native/pansou/build.ps1`、`release/*`、`.github/workflows/*`，以及 `pyproject.toml`、`uv.lock` 中的项目版本。
- 文档：`AGENTS.md`、`README.md`、`pan_cli.md`、`skills/pan-media-manager/SKILL.md`、`specs/README.md`、本文件、`.gitignore`。

保留已有命令与公共签名，新增百度授权入口。复用现有 Spec 02、09 的测试白名单。发行包独立冒烟由发布流水线执行。

## 交付约定

- 当前发布范围为 Linux x64、Linux ARM64 和 Windows x64。每个单文件 CLI 内含 Python 运行时、锁定依赖及本地 PanSou。
- 首次需要百度能力时从百度官方地址获取固定版本并核验 SHA-256，原子写入用户缓存。复用明确配置的二进制及已准备好的缓存，保留开发环境本地程序和 PATH 兼容。
- 工作目录变化时按用户配置目录定位配置与插件，保持显式 `--config` 的语义。账号凭据需由用户授权并保存在用户目录。构建和测试不得携带真实凭据。
- PR 与主分支运行离线门禁。版本标签必须通过 GitHub Actions 的各平台制品构建与冒烟才能发布。制品提供 SHA-256。
