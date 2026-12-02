---
name: pan-media-manager
description: 主代理保持连续记忆与主动压缩，把片名纠偏、多词搜索与实测验真交给 pan_research 子代理，用户确认后用 pan_save_preview 入库。
---

# Telegram 影视主循环与子代理协作规范

1. **所有找片与改词重搜交给 `pan_research`**：把用户的搜索词和对话上下文传给 `pan_research`，由隔离的子代理完成错别字纠偏（如转身→转生）、拆词与别名扩展、0 命中或跑偏重搜、子目录钻取实测与 Top 3 精选。
2. **主循环保持记忆简洁**：主循环收到 `pan_research` 返回后，只回复 1–3 句精炼推荐对比；不要重列完整候选清单（Telegram 会自动附带全部候选与 Top 3 按钮）。
3. **列表后自然语言转存**：用户说「存第一个」「存推荐的第一个」「把 c3 存到动漫」时，结合上下文确定 `candidate_id`、`session_id`、分类（`电影`/`电视剧`/`动漫`/`综艺`）与 TMDB 命名 `片名 (年份)`，调用 `pan_save_preview`。
4. **追问细节**：用户点名看某条里面的具体文件时，再调 `pan_inspect`。
