# pan-cli 工程规范与 Agent 开发守则

开发前先读对应 [Spec](specs/README.md)。[README.md](README.md) 维护安装、授权和发布说明，[pan_cli.md](pan_cli.md) 维护架构与 CLI 契约。

## 1. 硬性边界（不可突破）
1. **文件所有权隔离**：仅编辑当前 Spec 明确授权的 `Owned Files`。Phase 0 文件默认只读，后续 Spec 可明确分配新增能力所需的文件。
2. **保持公开契约**：保留既有公共类、方法签名和 CLI 参数。新增命令、状态或错误码时，在同一变更更新消费方、Skill 与测试。`pan-cli` 是受支持的公开入口，Python 运行时和网盘、搜索辅助进程由它管理。
3. **Agent-First 输出协议**：
   - 业务命令的 `stdout` 仅允许输出严格 JSON（由 `main.py` 统一序列化 `CliEnvelope`），禁止 `print()`、进度条或 ANSI 颜色输出到 `stdout`。
   - 日志统一使用 `logging.getLogger("pan_cli")`，输出到 `stderr`。
4. **网络与风控铁律**：
   - 夸克网盘适配器必须使用 `httpx.AsyncClient(trust_env=False)`，严禁读取系统代理环境变量。
   - 百度网盘操作必须经过 `resolve_baidu_sandbox_path()` 校验，禁止越出 `/apps/bdpan`。
   - 站点插槽仅当配置 `use_proxy: true` 且 `network.proxy_url` 非空时使用代理。
   - 百度首次授权必须得到用户明确确认才可使用 `--confirmed`。授权能力链接只交给请求授权的用户，日志、工单和 CI 产物仅保留脱敏状态。凭据、私有配置、本地缓存与构建产物不得提交。

## 2. 防过度测试与验收红线（强制执行）
1. **白名单测试用例制**：每个 Spec 已给出**精确的测试函数清单与精确数量上限**。仅实现 Spec 指定的测试函数，**禁止**自行脑补、凑数或拆分子测试刷数量。
2. **禁止低价值测试**：
   - 禁止测试 Pydantic 模型字段赋值、默认值、枚举值存在性（已在 `test_skeleton_contracts.py` 覆盖）。
   - 禁止直接测试私有函数（`_helper`）；所有测试只通过公开契约方法/函数验证可观测行为。
   - 禁止断言内部 mock 调用次数或内部私有参数顺序，除非该调用本身就是外部协议契约（如传给 `bdpan` 的 CLI 参数、发给 Quark API 的 URL/JSON body）。
   - 禁止在单元测试中访问真实外网、启动真实 Docker 或真实 `asyncio.sleep`（必须通过注入 `httpx.MockTransport`、`runner`、`sleep_fn` 或 fixture 完成）。
   - 禁止使用 `@pytest.mark.skip`、`xfail` 或注释掉失败断言。
3. **验收门禁（每完成一个 Spec 必须全绿）**：
   - `uv run ruff check <owned_files>`
   - `uv run ruff format --check <owned_files>`
   - `uv run pytest <owned_test_files> -q`
   - 收集到的测试数必须严格等于 Spec 规定的数量（允许 `@pytest.mark.parametrize` 展开，但测试函数名清单必须 1:1 匹配）。

## 3. 贡献与发布

- 把独立改动拆成可审查的提交，提交信息用中文。问题报告给出平台、版本、脱敏复现命令、预期结果和实际结果。搜索站点优先通过既有插槽扩展。
- 源码检查与制品冒烟各自提供证据。PR 和主分支运行离线门禁。版本标签在对应平台构建并冒烟后才发布。真实网盘测试单独人工启用。汇报时列明实际运行的平台和检查。
- 这些约定参考 DeepSeek Harness 的单入口、按变更范围选择验证、插件扩展及源码与制品分层。贡献流程借鉴其问题报告和插件贡献路径。发布流水线采用独立制品验证及真实 API 测试隔离。[AGENTS.md](https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/AGENTS.md) · [CONTRIBUTING.zh.md](https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/CONTRIBUTING.zh.md) · [CI](https://github.com/deepseek-ai/deepseek-harness/tree/841f76d3c51966375ebed9b25512ebce4ac02079/.github/workflows)
