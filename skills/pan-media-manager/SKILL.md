---
name: pan-media-manager
description: 使用 pan-cli 查找电影、剧集或动漫的百度网盘和夸克网盘资源，对比画质版本，以及按用户确认转存到网易爆米花影视库。
---

# 影视仓检索与转存

业务命令一律带 `--json`，从 `stdout` 解析 JSON，先检查 `ok`，再读取 `data`、`meta` 或 `error`。默认库目录是百度网盘 `/apps/bdpan/影视仓`、夸克网盘 `/影视仓`。百度转存始终受 `/apps/bdpan` 沙箱约束。

## 四步工作流

1. **查重。** 不确定库里是否已有该作品时，按网盘及电影、剧集或动漫分类查询目标目录。例如 `pan-cli ls --drive quark --path "/影视仓/电影" --json`。找到同部作品时，告诉用户现有文件名和版本，确认是否需要洗版。
2. **检索并按需钻取。** 运行 `pan-cli search "<片名>" --drive all --limit 8 --json` 并记录 `meta.session_id`。
   - 剧集候选出现 `SUBDIR_ONLY_NEEDS_INSPECT` 时，优先钻取排名前一两条候选以确认实际集数和画质。用 `pan-cli inspect c1 --session "<会话 ID>" --json` 检查根目录，再按需用 `pan-cli inspect c1 --session "<会话 ID>" --dir "/Season 01" --json` 检查实际存在的子目录。
   - 当前结果不合适且 `summary.remaining_uninspected` 大于零时，询问用户是否继续，用 `pan-cli search --more "<会话 ID>" --limit 8 --json` 取得下一批。
3. **比较候选并确认。** 用紧凑表格列出有效候选的 ID、网盘、清晰度和规格、总大小、文件概览、来源及风险。明确标出 `SUSPECTED_OBFUSCATED_NAME` 和 `ENCRYPTED_ARCHIVE`，优先推荐能直接看到真实视频文件的高分版本。实际转存前确认用户选择的候选、所属网盘和目标目录。
4. **转存并反馈。** 根据确认的作品名和年份采用 TMDB 命名，例如 `唐人街探案3 (2021)`。
   - 需要预演时先运行 `pan-cli save c1 --session "<会话 ID>" --dest "/影视仓/电影" --clean --rename "唐人街探案3 (2021)" --dry-run --json`。用户确认后运行 `pan-cli save c1 --session "<会话 ID>" --dest "/影视仓/电影" --clean --rename "唐人街探案3 (2021)" --json`。
   - 只转存选中的剧集时，使用钻取返回的文件 ID，例如 `pan-cli save c1 --session "<会话 ID>" --dest "/影视仓/剧集" --fsids "11,22" --json`。
   - 以返回的 `saved_root_path`、`saved_files` 和 `post_save` 汇报入库路径、已保留的视频与清理记录。`submitted` 表示任务已提交，确认落盘后再报告完成。

## 异常处理

- 遇到 `QUARK_COOKIE_EXPIRED`，提示用户更新 `.env` 中的 `QUARK_COOKIE`，再用 `pan-cli doctor --json` 核实状态。
- 遇到 `BDPAN_NOT_AUTHENTICATED`，先运行 `pan-cli auth baidu --json`。当 `data.status` 为 `confirmation_required` 时，请用户明确确认启动授权。确认后才运行 `pan-cli auth baidu --confirmed --json`。当状态为 `authorization_required` 时，仅将 `data.auth_url` 交给当前请求授权的用户，日志和其他记录只保留脱敏状态。用户在浏览器批准后再次运行 `pan-cli auth baidu --json` 领取凭据。状态为 `authenticated` 时才继续百度操作。
- 遇到 `PANSOU_UNREACHABLE`，根据 `pan-cli doctor --json` 的诊断检查本地 PanSou 程序或配置的服务地址，继续汇报其余插槽返回的候选。
