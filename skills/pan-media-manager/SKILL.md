---
name: pan-media-manager
description: 使用 pan-cli 查找电影、剧集、动漫或综艺的百度网盘和夸克网盘资源，对比画质版本，以及按用户确认转存到网易爆米花影视库。
---

# 影视仓检索与转存

业务命令一律带 `--json`，从 `stdout` 解析 JSON，先检查 `ok`，再读取 `data`、`meta` 或 `error`。库目录按分类存放：夸克 `/aaa影视资源/{电影|电视剧|动漫|综艺}`，百度镜像 `/apps/bdpan/aaa影视资源/{电影|电视剧|动漫|综艺}`。百度转存始终受 `/apps/bdpan` 沙箱约束。

## 第 0 步：启动自检与源刷新

- 每次对话首次执行检索前，先运行 `pan-cli sources sync --if-stale --json` 检查精选源清单是否过期（7 天内已同步会秒级跳过，超期会自动从上游拉取并筛选高质量网站源与 TG 频道）。
- 如需查看当前启用源，可运行 `pan-cli sources list --json`。用户新增站点/插件/频道时，优先调用 `pan-cli sources add` 完成去重与验活收录。

## 四步工作流

1. **检索前分诊与别名纠偏（先理解再搜索）。**
   - **明确简称/别名/错字自动纠正**：如用户说“唐探”，自动规范为“唐人街探案”并通过 `--alias` 附带关联片名（如 `pan-cli search "唐人街探案" --alias "唐探1900" --drive all --limit 10 --json`），在回复中简明告知已按完整片名及关联片名聚合检索。
   - **类型歧义先追问一轮**：若片名同时存在**电影、电视剧、动漫或综艺**多种形态（例如《唐人街探案》既有电影系列又有网剧、《三体》有剧版与动画），或片名不完整时，先用一句话向用户确认想找的类型（电影 / 电视剧 / 动漫 / 综艺），再带上 `--type movie|series|anime|variety` 精确检索。
   - **查重（可选但推荐）**：不确定库里是否已有该作品时，先按网盘及分类查目标目录，例如 `pan-cli ls --drive quark --path "/aaa影视资源/电影" --json`。找到同部作品时告知现有版本并确认是否洗版。
2. **检索并按需钻取。** 运行 `pan-cli search "<规范片名>" --type <类型> --drive all --limit 10 --json` 并记录 `meta.session_id`。
   - 剧集候选出现 `SUBDIR_ONLY_NEEDS_INSPECT` 时，优先钻取排名前一两条候选以确认实际集数和画质。用 `pan-cli inspect c1 --session "<会话 ID>" --json` 检查根目录，再按需用 `pan-cli inspect c1 --session "<会话 ID>" --dir "/Season 01" --json` 检查实际存在的子目录。
   - 当前结果不合适且 `summary.remaining_uninspected` 大于零时，询问用户是否继续，用 `pan-cli search --more "<会话 ID>" --limit 10 --json` 取得下一批。
3. **比较候选并确认。** 用紧凑表格列出有效候选的 ID、网盘、**数据源**、清晰度和规格、总大小、文件概览、来源及风险（4K 优先于 1080P 原盘，已自动过滤文本/有声书杂音）。
   - **数据源必须逐条可见**：取 `data.candidates[].sources` 原值（如 `sidhub`、`cinemafan`、`pansou:tg`、`pansou:qiwei`），多个来源用 `/` 连接，表格里不得省略该列；同时报出 `data.slot_stats` 中各插槽的命中数，说明每个来源贡献了几条候选、有没有 0 命中的插槽。
   - 明确标出 `SUSPECTED_OBFUSCATED_NAME` 和 `ENCRYPTED_ARCHIVE`，优先推荐能直接看到真实视频文件的高分版本。实际转存前确认用户选择的候选、所属网盘和目标目录。
4. **转存并反馈（按分类入库）。**
   - **库结构**：夸克 `/aaa影视资源/{电影|电视剧|动漫|综艺}`；百度镜像 `/apps/bdpan/aaa影视资源/{电影|电视剧|动漫|综艺}`。转存必须落到对应分类子目录，禁止直接放在库根。分类判定：电影→`电影`，剧集→`电视剧`，动画/番剧→`动漫`，综艺→`综艺`。
   - **百度目录对齐**：首次向百度转存前，先按夸克现有分类建好同名目录（pan-cli 暂无 mkdir 命令，用官方 `bdpan`）：`bdpan mkdir "/apps/bdpan/aaa影视资源/电影" --json`，每个分类各执行一次；再用 `bdpan ls "/apps/bdpan/aaa影视资源" --json` 核对与夸克分类一致。所有百度路径必须位于 `/apps/bdpan` 沙箱内。
   - **命名**：按 TMDB 规范 `片名 (年份)`，例如 `金手指 (2023)`；单文件平铺转存会自动保留扩展名。
   - **预演与执行**：先 `pan-cli save c7 --session "<会话 ID>" --dest "/aaa影视资源/电影" --clean --rename "金手指 (2023)" --dry-run --json`，确认后去掉 `--dry-run` 执行；`--clean` 必带，用于清理广告/垃圾文件。
   - **跨网盘限制**：一条分享只属于一个网盘，夸克分享不能直接转存进百度；要在百度入库，必须选 `--drive baidu` 的候选再存。
   - **落盘校验**：`save` 返回 `completed` 后，用 `pan-cli ls --drive <网盘> --path "<目标目录>/<名称>" --json` 复核文件真实存在；整目录转存时 `save` 的 `saved_files` 可能为空数组（已知上报缺陷），以 `ls` 结果为准，汇报实际文件数与大小。
   - 只转存选中的剧集时使用钻取返回的文件 ID，例如 `pan-cli save c1 --session "<会话 ID>" --dest "/aaa影视资源/电视剧" --fsids "11,22" --json`。

## 异常处理

- 遇到 `QUARK_COOKIE_EXPIRED`，先运行 `pan-cli auth quark --json` 获取扫码登录链接 `data.qr_url` 与 `data.token`（也可让用户在终端执行 `pan-cli auth quark --wait --json`），用户手机夸克扫码确认后运行 `pan-cli auth quark --token "<token>" --request-id "<request_id>" --json` 持久化保存 Cookie，再用 `pan-cli doctor --json` 核实状态。
- 遇到 `BDPAN_NOT_AUTHENTICATED`，先运行 `pan-cli auth baidu --json`。当 `data.status` 为 `confirmation_required` 时，请用户明确确认启动授权。确认后才运行 `pan-cli auth baidu --confirmed --json`。当状态为 `authorization_required` 时，仅将 `data.auth_url` 交给当前请求授权的用户，日志和其他记录只保留脱敏状态。用户在浏览器批准后再次运行 `pan-cli auth baidu --json` 领取凭据。状态为 `authenticated` 时才继续百度操作。
- 遇到 `PANSOU_UNREACHABLE`，根据 `pan-cli doctor --json` 的诊断检查本地 PanSou 程序或配置的服务地址，继续汇报其余插槽返回的候选。
