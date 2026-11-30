# Spec 04: 链接规范化、去重打分与画质/风险解析（`normalizer.py` & `media_parser.py`）

- **Wave**: Wave 1（可与 Spec 01、02、03、05 完全并行）
- **前置依赖**: Phase 0 骨架

## 1. 文件所有权边界
- **Owned Files（仅允许修改/创建）**：
  - `src/pan_cli/core/normalizer.py`
  - `src/pan_cli/core/media_parser.py`
  - `tests/test_normalizer.py`
  - `tests/test_media_parser.py`
- **Read-Only Dependencies（严禁修改）**：
  - `src/pan_cli/models.py`、`src/pan_cli/slots/base.py`、`src/pan_cli/errors.py`

## 2. 精确实现规格
### A. `core/normalizer.py`（`pan_cli.md` §6.1）
1. **`normalize_share_url(url, passcode=None)`**：
   - **百度网盘**：匹配 `pan.baidu.com/s/1?<surl>` 或 `pan.baidu.com/share/init?surl=<surl>`：
     - 若路径 `/s/1xxxx` 以 `1` 开头且长度 > 1，标准化 `share_id` 时去除前导 `1`（保留统一 canonical URL：`https://pan.baidu.com/s/1{share_id}`），避免同链接因有无 `1` 前缀或 `?pwd=xxxx` 查询参数导致去重失败。
     - 若 URL 查询参数含 `pwd=`，且传入 `passcode` 为空，自动抽取到 `passcode`（4 位字母数字），输出 URL 剥离多余查询参数。
   - **夸克网盘**：匹配 `pan.quark.cn/s/<pwd_id>`：
     - 抽离 `pwd_id` 作为 `share_id`，canonical URL 为 `https://pan.quark.cn/s/{pwd_id}`；若 URL 查询参数含 `pwd=` 且 `passcode` 为空，抽取之。
   - 非百度/夸克 URL（磁力、迅雷、阿里、UC 等）抛 `ValueError`（在批量去重时直接丢弃）。
2. **`extract_links_and_passcodes(text, *, default_source="unknown", default_title="", page_url=None)`**：
   - 从任意 HTML/纯文本片段中提取所有 `pan.baidu.com` 与 `pan.quark.cn` 链接。
   - 紧随链接后 60 字符窗口内匹配提取码（支持 `提取码[:：\s]*([a-zA-Z0-9]{4})`、`pwd=([a-zA-Z0-9]{4})`、`密码[:：\s]*([a-zA-Z0-9]{4})`）。
   - 支持同一段文本出现多组“链接 + 提取码”独立配对，不串码。
3. **`deduplicate_and_score(candidates, *, query="")`**：
   - 第 1 级硬过滤：丢弃无法标准化为 `baidu`/`quark` 的链接。
   - 第 2 级去重：按 `(drive_type, share_id)` 合并，保留去重后的有序 `sources` 列表（按站点去重）、保留非空 `passcode`、选择信息更完整的 `source_title`（长度/画质词更丰富者优先）、合并 `extra_tags`。
   - 第 3 级粗排打分（`consensus_score` 整数限制在 `0..100`）：
     - 基础分：`sidhub` 55、`pansou:qiwei`/`pansou:quarktv` 50、`wpzyz` 48、`cinemafan` 46、其余 42（多源取最高基础分）。
     - 共识加分：每多 1 个独立站点 `+15`，封顶 `+30`。
     - 标题画质加分：`4k`/`2160p`/`remux`/`原盘`/`蓝光` `+12`；`高码`/`帧享`/`杜比`/`hdr`/`dv` `+6`；`1080p` `+4`；`国粤`/`双语`/`中字`/`特效字幕` `+4`；命中 `query` 关键词 `+5`。
     - 劣质扣分：`枪版`/`tc`/`ts`/`cam`/`hdts`/`抢先版` `-30`。
     - 最终按 `consensus_score` 倒序返回 `list[NormalizedCandidate]`。

### B. `core/media_parser.py`（`pan_cli.md` §6.2）
1. **`format_size_human(size_bytes)`**：`0` 返回 `"0 B"`，按 1024 进位输出 `"15.70 GB"` / `"420.50 MB"` 等（保留两位小数，Bytes 为整数）。
2. **`extract_media_tags(source_title, files=None)`**：
   - 调用 `guessit.guessit(...)` 解析 `source_title` 及首个真实视频文件名（真实文件优先于源站标题），提取 `resolution`（如 `2160p`、`1080p`）、`source`（如 `WEB-DL`、`BluRay`、`REMUX`）、`codec`（如 `HEVC`、`H264`）、`season`、`episode`、`year`。
   - 叠加中文词典提取：`dynamic_range`（`HDR`、`杜比视界`/`DV`）、`audio`（`国语`、`粤语`、`国粤双语`、`杜比全景声`）、`subtitle`（`中字`、`特效字幕`、`简繁中字`）、`extra`（`高码率`、`帧享`、`无删减`、`合集/全集`）。
3. **`detect_warnings(query, files, *, clean_video_max_mb=50)`**：
   - `ENCRYPTED_ARCHIVE`：存在 `.zip`/`.rar`/`.7z`/`.001` 压缩文件且无直接视频文件。
   - `CONTAINS_AD_FILES`：存在推广扩展名（`.txt`/`.url`/`.htm`/`.html`/`.jpg`/`.png`/`.apk`/`.exe`）或存在小于 `clean_video_max_mb` MB 的视频文件（且同时存在更大视频或非纯短片集）。
   - `SUBDIR_ONLY_NEEDS_INSPECT`：`files` 非空、全部为目录（`all(f.is_dir for f in files)`）且 `video_count == 0`。
   - `SUSPECTED_OBFUSCATED_NAME`：存在视频/文件，但 `query`（去除空白与标点后）与所有非广告文件名无任何 2 字以上连续子串或首尾字符重合，且文件名呈纯随机串/乱码或过短异常（注意：单数字母/汉字重合测试需明确，避免对正常片名误报）。

## 3. 测试白名单
### `tests/test_normalizer.py`（严格 5 个测试函数）
1. `test_normalize_share_url_strips_prefix_and_extracts_pwd()`: 校验百度 `/s/1abc?pwd=1234` 与 `/share/init?surl=abc` 归并为同一 `share_id="abc"`、夸克 `/s/xyz?pwd=9999` 提取 `pwd_id="xyz"`、非目标网盘抛出 `ValueError`。
2. `test_extract_links_and_passcodes_pairs_multiple_links_accurately()`: 一段文本包含 1 个百度+提取码、1 个夸克无提取码、1 个磁力链接，验证仅返回 2 条且提取码不串位。
3. `test_deduplicate_merges_cross_site_sources_and_keeps_passcode()`: 同一夸克链接分别来自 `sidhub`（无提取码）和 `pansou:quarktv`（有提取码），验证合并为 1 条、`sources` 含两者且保留 `passcode`。
4. `test_consensus_scoring_rewards_multi_source_and_4k_penalizes_cam()`: 验证跨站 4K 高码率得分显著高于单站 `TC` 枪版，且分数钳位在 `0..100`。
5. `test_deduplicate_sorts_descending_by_score()`: 验证返回列表严格按 `consensus_score` 降序排列。

### `tests/test_media_parser.py`（严格 5 个测试函数）
1. `test_format_size_human_scales()`: 参数化测试 `0`、`512`、`1048576`、`16857746636` 输出格式。
2. `test_extract_media_tags_combines_guessit_and_chinese_dict()`: 验证英文 `2160p.WEB-DL.HEVC.HDR` 与中文 `高码率 杜比视界 国粤双语 特效字幕 无删减` 同时被准确填充到 `MediaTags`。
3. `test_detect_warnings_encrypted_archive_and_subdir_only()`: 验证纯 `.rar/.7z` 返回 `ENCRYPTED_ARCHIVE`；纯目录列表返回 `SUBDIR_ONLY_NEEDS_INSPECT`。
4. `test_detect_warnings_ad_files_and_small_ad_video()`: 验证同时含大视频与 `关注.jpg` / 12MB 广告短片时触发 `CONTAINS_AD_FILES`。
5. `test_detect_warnings_obfuscated_vs_normal_filename()`: 验证完全不相关的随机混淆名（如 `ax99k2m1p.mkv` 对比 `唐人街探案3`）触发 `SUSPECTED_OBFUSCATED_NAME`，而正常文件名 `唐人街探案3.2021.2160p.mkv` 不误报。

## 4. 硬性验收门禁
```bash
uv run ruff check src/pan_cli/core/normalizer.py src/pan_cli/core/media_parser.py tests/test_normalizer.py tests/test_media_parser.py
uv run ruff format --check src/pan_cli/core/normalizer.py src/pan_cli/core/media_parser.py tests/test_normalizer.py tests/test_media_parser.py
uv run pytest tests/test_normalizer.py tests/test_media_parser.py -q
```
通过标准：零 lint/format 报错，10 个测试全绿。
