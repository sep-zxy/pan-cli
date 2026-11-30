# Spec 12 项目内使用官方 bdpan

## 文件所有权

- `specs/12-bdpan-local.md`、`specs/README.md`、`pan_cli.md`、`config.example.yaml`
- `src/pan_cli/drives/baidu_bdpan.py`、`tests/test_baidu_adapter.py`
- `native/bdpan/prepare.ps1` 和 `build/bdpan/` 下的生成文件

本 Spec 更新 Spec 02 的二进制查找顺序和选择性转存的目标目录参数，复用原来的 7 项测试白名单。

## 运行契约

- `drives.baidu.bdpan_bin` 保持默认值 `bdpan` 时，优先查找项目 `build/bdpan/` 下的 `bdpan.exe` 或 `bdpan`，再使用系统 `PATH`。显式配置的路径或命令优先。百度操作仍由官方 CLI 执行，保留原有账号授权和目录沙箱。
- 禁用业务调用中的自动版本检查。选择性转存使用官方记录的 `-d`，保持已有异步任务状态处理。
- PowerShell 准备脚本下载和校验 Windows x64 官方安装器。安装器使用 `-dir` 可指定项目目录，并可能修改用户 `PATH`。运行安装器应属于显式的设置操作，业务命令只查找已存在的程序。
- 官方安装器及其交付的程序作为本机生成文件保存。更新安装器时同步核对官方下载地址、SHA256 和命令帮助。

## 验收

- 复用现有的认证测试验证项目内可执行文件优先、找不到项目内文件时使用 `PATH`、显式配置保留优先级。使用假子进程验证 `whoami --json` 的处理。
- 离线测试核对 `transfer select` 的参数和异步响应。执行 Ruff、格式检查和 `pytest`。验证官方安装器哈希及帮助输出。
