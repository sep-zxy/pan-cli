---
name: pan-media-manager
description: 使用 pan_* 工具查找电影、剧集、动漫或综艺的百度和夸克网盘资源、生成 AI 推荐 Top3 卡片并在用户口头或点击确认后转存入库。
---

# Telegram 影视检索与转存规范

1. **找片即搜（不反问、不先查重）**：用户提到想看的片名、简称或找资源时，自动补全标准片名及 `aliases`，直接调 `pan_search(keyword, aliases, type, limit=5)`。未指明类型时传 `type="all"`，直接出结果。
2. **AI 推荐 Top 3 卡片**：拿到 `pan_search` 候选后，优先选出真实视频、高画质（4K/HDR/杜比视界/高码率优先）、无混淆/加密风险的 Top 3，调用 `pan_recommend_card(session_id, picks)` 写入每条推荐理由和推断分类（`电影`/`电视剧`/`动漫`/`综艺`），随后仅输出 1–3 句精炼推荐对比。
3. **按需钻取与续查**：用户指定看某条文件（如「看 c2」「看第一个」）时调 `pan_inspect`；要求继续找下一批时用原 `session_id` 调 `pan_search(session_id)`。
4. **列表后自然语言转存**：用户说「存第一个」「存推荐的那个」「把 c3 存到电影」等任意自然语言确认时，确定 `candidate_id`、`session_id`、分类和 TMDB 格式 `rename`（如 `沙丘2 (2024)`），调用 `pan_save_preview` 预演，Telegram 会自动完成转存和目录核验。
