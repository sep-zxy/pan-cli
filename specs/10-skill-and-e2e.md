# Spec 10: Agent Skill 模板与端到端实测门禁（`SKILL.md` & `test_e2e_integration.py`）

- **Wave**: Wave 3（Wave 2 验收通过后，可与 Spec 09 并行）
- **前置依赖**: Wave 2 + `.env` / 本地或外部 PanSou（见 Spec 11）/ `bdpan` 环境就绪（实测部分按需手动执行）

## 1. 文件所有权边界
- **Owned Files（仅允许修改/创建）**：
  - `skills/pan-media-manager/SKILL.md`
  - `tests/test_e2e_integration.py`
- **Read-Only Dependencies（严禁修改）**：
  - `pan_cli.md`、`src/pan_cli/*`、`pyproject.toml`

## 2. 精确实现规格
1. **`skills/pan-media-manager/SKILL.md`**：
   - 完整提取并固化 `pan_cli.md` §9 的 `pan-media-manager` Skill 规范（YAML frontmatter + 四步标准工作流 + 异常处理规则），确保命令示例与 Spec 09 实际 CLI 参数完全一致（如 `pan-cli search`、`pan-cli inspect`、`pan-cli save`、`pan-cli ls`、`pan-cli doctor`）。
2. **`tests/test_e2e_integration.py`**：
   - 全部用例必须标记 `@pytest.mark.integration`（`pyproject.toml` 默认 `addopts = "-m 'not integration'"`，确保日常 CI/单测零外部依赖不误跑）。
   - 当环境变量 `PAN_CLI_RUN_E2E=1` 未设置时，使用环境变量守卫清晰报错或跳过说明；仅在人工执行 `uv run pytest -m integration -q` 时运行真实外部探针：
     - 用例 1：调用 `pan-cli doctor --json` 验证真实 PanSou 与网盘凭证状态。
     - 用例 2：针对电影关键词执行 `pan-cli search "<片名>" --limit 3 --json` 验证至少产出可解析 JSON 信封。
     - 用例 3：验证 `skills/pan-media-manager/SKILL.md` 中引用的所有子命令与参数在 `pan-cli <cmd> --help` 中真实存在（此条也可快速检查）。

## 3. 测试白名单（`tests/test_e2e_integration.py`）
**仅允许实现以下 3 个标记 `@pytest.mark.integration` 的测试函数**：
1. `test_integration_doctor_live_environment()`: 真实调用 `doctor` 检查本地环境。
2. `test_integration_search_movie_live()`: 真实检索 1 部电影并返回合规 JSON 信封。
3. `test_integration_skill_commands_match_cli_help()`: 校验 `SKILL.md` 出现的 `pan-cli <subcmd>` 均存在于 CLI 帮助中。

## 4. 硬性验收门禁
```bash
uv run ruff check tests/test_e2e_integration.py
uv run ruff format --check tests/test_e2e_integration.py
uv run pytest --collect-only -m integration -q
```
通过标准：`SKILL.md` 合规，3 个 integration 测试可被正确收集，且默认 `uv run pytest -q` 不运行任何 live 网络测试。
