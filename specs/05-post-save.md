# Spec 05: 网易爆米花转存后处理钩子（`core/post_save.py`）

- **Wave**: Wave 1（可与 Spec 01、02、03、04 完全并行）
- **前置依赖**: Phase 0 骨架

## 1. 文件所有权边界
- **Owned Files（仅允许修改/创建）**：
  - `src/pan_cli/core/post_save.py`
  - `tests/test_post_save.py`
- **Read-Only Dependencies（严禁修改）**：
  - `src/pan_cli/drives/base.py`、`src/pan_cli/config.py`、`src/pan_cli/models.py`、`tests/conftest.py`

## 2. 精确实现规格
基于 `pan_cli.md` §7.4，实现 `run_post_save(adapter, transfer_result, config, *, clean=False, rename_to=None, dry_run=False)`：
1. **安全清理边界（`clean=True`）**：
   - 仅扫描本次转存产物 `transfer_result.saved_root_path` 内部（通过 `adapter.list_dir(saved_root_path)`；若是单文件平铺且与 `dest_dir` 同级，则仅检查 `transfer_result.saved_files` 命中的刚转存文件，**严禁**扫描并删除 `dest_dir` 父目录下原有的其他文件）。
   - 始终保护 `config.keep_extensions`（`.srt/.ass/.ssa/.vtt/.sub/.idx/.nfo`），绝不加入待删列表。
   - 命中 `config.clean_extensions`（大小写不敏感）的垃圾文件直接加入待删列表。
   - **短片集误删保护**：收集所有视频文件，若同时存在 `>= clean_video_max_mb * 1024 * 1024` 的正片视频，才把 `< clean_video_max_mb * 1024 * 1024` 的疑似广告短片加入待删列表；若**所有**视频文件都小于 `clean_video_max_mb` MB，则跳过小视频体积清理，并在 `PostSaveInfo.skipped_clean_reason` 记录原因（但推广图片/txt 仍可清理）。
   - 若 `dry_run=True`：只计算 `cleaned_files` 与重命名预览，**绝不调用** `adapter.delete()` 或 `adapter.rename()`。
   - 若 `dry_run=False` 且待删列表非空：调用 `await adapter.delete(target_paths)`，将文件名写入 `PostSaveInfo.cleaned_files`。
2. **规范重命名（`rename_to` 非空）**：
   - `rename_to` 去除首尾空白与非法斜杠。
   - 取 `saved_root_path` 的原末端名称 `orig_name`（`posixpath.basename(saved_root_path)`）。
   - 若 `orig_name != rename_to`：
     - `dry_run=False` 时调用 `await adapter.rename(saved_root_path, rename_to)`，并同步更新返回的 `TransferResult.saved_root_path`（以及 `saved_files` 中对应的旧根路径前缀）！
     - 填充 `PostSaveInfo.renamed_from = orig_name`、`PostSaveInfo.renamed_to = rename_to`。
3. **返回约定**：
   - 返回 `(updated_transfer_result, post_save_info)`；若 `transfer_result.status == "submitted"`（异步未落盘），跳过远端清理/重命名并在 `skipped_clean_reason` 标注 `"transfer_still_submitted"`。

## 3. 测试白名单（`tests/test_post_save.py`）
**仅允许实现以下 6 个测试函数（使用 `tests/conftest.py` 中的 `FakeDriveAdapter`），严禁额外编写凑数测试**：
1. `test_clean_deletes_junk_and_small_ad_video_while_protecting_subtitles()`: 目录内含正片 `12GB.mkv`、广告 `10MB.mp4`、`关注.jpg`、`防失联.txt` 和字幕 `movie.ass`，验证仅删除广告图/txt/小视频，字幕 `.ass` 完整保留且 `delete` 路径仅在 `saved_root_path` 内。
2. `test_clean_skips_video_size_rule_when_all_videos_are_small()`: 目录内只有 3 个 20MB 短片和 1 个 `.txt`，验证不删除任何短片视频（保护短片集），仅清理 `.txt` 并填写 `skipped_clean_reason`。
3. `test_clean_never_scans_parent_dest_dir_for_single_file_transfer()`: 当 `saved_root_path == dest_dir`（平铺场景）且 `saved_files` 仅含 1 个文件时，父目录中已有他人 `.txt`/`.jpg` 绝不被扫描删除。
4. `test_rename_updates_folder_name_and_rewrites_saved_paths()`: 验证 `rename_to="唐人街探案3 (2021)"` 调用 `adapter.rename` 并把 `saved_root_path` 与 `saved_files` 前缀同步更新。
5. `test_dry_run_computes_plan_without_calling_delete_or_rename()`: 开启 `clean=True, rename_to="NewName", dry_run=True`，验证 `cleaned_files`/`renamed_to` 正常返回但 `adapter.deleted_paths` 与 `adapter.renamed_calls` 均为空。
6. `test_submitted_status_skips_remote_post_save()`: `TransferResult(status="submitted", ...)` 时不调用 `list_dir`/`delete`/`rename`。

## 4. 硬性验收门禁
```bash
uv run ruff check src/pan_cli/core/post_save.py tests/test_post_save.py
uv run ruff format --check src/pan_cli/core/post_save.py tests/test_post_save.py
uv run pytest tests/test_post_save.py -q
```
通过标准：零 lint/format 报错，6 个测试全绿。
