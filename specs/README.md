# pan-cli 多阶段并行开发 Specs 总览

> 来源规格：[pan_cli.md](../pan_cli.md)
> Phase 0 的公共契约保持兼容。后续变更按各 Spec 的文件所有权执行。

## 并行执行波次（DAG）

```text
Phase 0 (已完成)
   │
   ├──► Wave 1 (5 个 Spec 完全并行，零文件冲突)
   │      ├── Spec 01: session_db.py
   │      ├── Spec 02: drives/baidu_bdpan.py
   │      ├── Spec 03: drives/quark_web.py
   │      ├── Spec 04: core/normalizer.py + core/media_parser.py
   │      └── Spec 05: core/post_save.py
   │
   ├──► Wave 2 (Wave 1 全部验收通过后，3 个 Spec 完全并行)
   │      ├── Spec 06: slots/pansou.py + slots/yaml_slot.py + slots/loader.py
   │      ├── Spec 07: slots/sidhub.py + slots/wpzyz.py + slots/cinemafan.py
   │      └── Spec 08: core/orchestrator.py
   │
   └──► Wave 3 (Wave 2 全部验收通过后，2 个 Spec 完全并行)
          ├── Spec 09: commands.py + 全量集成单测
          └── Spec 10: skills/pan-media-manager/SKILL.md + 端到端实测脚本
```

## Specs 清单与测试预算

| 波次 | Spec 文档 | 负责模块 | 测试文件 | 规定测试函数数（严禁超额） |
|---|---|---|---|---|
| Wave 1 | [01-session-db.md](01-session-db.md) | `src/pan_cli/session_db.py` | `tests/test_session_db.py` | 7 个 |
| Wave 1 | [02-baidu-adapter.md](02-baidu-adapter.md) | `src/pan_cli/drives/baidu_bdpan.py` | `tests/test_baidu_adapter.py` | 7 个 |
| Wave 1 | [03-quark-adapter.md](03-quark-adapter.md) | `src/pan_cli/drives/quark_web.py` | `tests/test_quark_adapter.py` | 7 个 |
| Wave 1 | [04-normalizer-media.md](04-normalizer-media.md) | `src/pan_cli/core/{normalizer,media_parser}.py` | `tests/test_normalizer.py`, `tests/test_media_parser.py` | 5 + 5 = 10 个 |
| Wave 1 | [05-post-save.md](05-post-save.md) | `src/pan_cli/core/post_save.py` | `tests/test_post_save.py` | 6 个 |
| Wave 2 | [06-slots-pansou-loader.md](06-slots-pansou-loader.md) | `src/pan_cli/slots/{pansou,yaml_slot,loader}.py` | `tests/test_slots_pansou_loader.py` | 7 个 |
| Wave 2 | [07-slots-builtin-sites.md](07-slots-builtin-sites.md) | `src/pan_cli/slots/{sidhub,wpzyz,cinemafan}.py` | `tests/test_slots_builtin.py` | 6 个 |
| Wave 2 | [08-orchestrator.md](08-orchestrator.md) | `src/pan_cli/core/orchestrator.py` | `tests/test_orchestrator.py` | 7 个 |
| Wave 3 | [09-cli-commands.md](09-cli-commands.md) | `src/pan_cli/commands.py` | `tests/test_cli.py` | 7 个 |
| Wave 3 | [10-skill-and-e2e.md](10-skill-and-e2e.md) | `skills/pan-media-manager/SKILL.md` | `tests/test_e2e_integration.py` | 3 个 (`@pytest.mark.integration`) |
| Wave 3 后续 | [11-pansou-local.md](11-pansou-local.md) | 本地 PanSou 构建与插槽接入 | `tests/test_slots_pansou_loader.py` | 复用 Spec 06 的 7 个 |
| Wave 3 后续 | [12-bdpan-local.md](12-bdpan-local.md) | 项目内定位官方 bdpan | `tests/test_baidu_adapter.py` | 复用 Spec 02 的 7 个 |
| Wave 3 后续 | [13-portable-release.md](13-portable-release.md) | 跨平台制品、百度按需获取与授权、发布门禁 | `tests/test_baidu_adapter.py`、`tests/test_cli.py` | 复用 Spec 02、09 各 7 个，制品另行冒烟 |
| Wave 4 | [14-sidhub-cf-bypass.md](14-sidhub-cf-bypass.md) | SeedHub 插槽 Cloudflare 过盾与配置扩展 | `tests/test_slots_sidhub_cf.py` | 5 个 |

## 给执行 Agent 的统一指令模板

分配任一 Spec 给子 Agent 时，只需附带一句：
> 请严格按照 `AGENTS.md` 和 `specs/<spec-file>.md` 实现并验收，禁止修改 `Owned Files` 之外的任何文件，测试用例必须严格与 Spec 白名单一致（不多写也不少写），完成后贴出 `ruff` 与 `pytest` 实际输出。
