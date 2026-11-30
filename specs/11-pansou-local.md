# Spec 11 本地 PanSou 搜索

## 文件所有权

- `specs/11-pansou-local.md`、`specs/README.md`、`pan_cli.md`、`config.example.yaml`
- `specs/10-skill-and-e2e.md`、`skills/pan-media-manager/SKILL.md`
- `src/pan_cli/slots/pansou.py`、`tests/test_slots_pansou_loader.py`
- `native/pansou/main.go`、`native/pansou/build.ps1`、`native/pansou/LICENSE`
- `build/pansou/` 下的生成文件

既有 Phase 0 文件为只读。本 Spec 更新 Spec 06 的 PanSou 传输约定，复用其测试文件与 7 项白名单。

## 运行契约

- 默认用受 `pan-cli` 管理的短生命周期 PanSou 子进程。搜索和健康检查通过标准输入输出交换 JSON，子进程使用限时请求且不得监听端口。
- 省略 `pansou.base_url` 或留空时使用本地模式。显式配置 URL 时用 HTTP 连接对应服务，原有 URL 可继续使用。注入 HTTP 客户端时使用 HTTP 模式。
- 主搜只查配置的插件。兜底同时启用上游插件和上游 Compose 定义的 Telegram 频道。健康检查只初始化并验证本地搜索引擎与插件注册。是否能访问搜索源由搜索操作单独验证。
- 本地二进制由构建脚本从固定上游源码构建，保留 MIT 许可并验证下载校验值。Windows 和 Linux 可用 PowerShell 7 及 Go 1.26 构建。`PAN_CLI_PANSOU_BINARY` 可指定已构建程序的绝对路径。
- 子进程没有网盘凭证和系统代理环境变量。仅在插槽启用代理且配置了 URL 时，向子进程显式传入 `PROXY`。异常应以现有错误码报告，搜索调度继续隔离故障。

## 验收

- 复用 Spec 06 现有三个 PanSou 测试覆盖本地和 HTTP 的主搜、兜底、健康检查及错误处理，总收集数量仍为 7。
- 构建并运行本地健康检查，确认插件注册成功。用禁用所有外部来源的请求核对 JSON 搜索协议。
- 运行 Ruff 检查、格式检查和默认 pytest 套件。真实站点和 Telegram 的连通性单独验证。
