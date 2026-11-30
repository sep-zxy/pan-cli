"""Media tag parsing via guessit + Chinese dictionary and risk warning detection (Spec 04)."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any
from unicodedata import normalize

from guessit import guessit

from pan_cli.models import MediaTags, RemoteFile, WarningCode

_VIDEO_EXTENSIONS = {
    ".mkv",
    ".mp4",
    ".avi",
    ".mov",
    ".wmv",
    ".flv",
    ".m4v",
    ".ts",
    ".m2ts",
    ".webm",
    ".rmvb",
}
_ARCHIVE_EXTENSIONS = {".zip", ".rar", ".7z", ".001"}
_AD_EXTENSIONS = {".txt", ".url", ".htm", ".html", ".jpg", ".png", ".apk", ".exe"}
_LANGUAGES = ("国粤双语", "国语", "粤语", "杜比全景声")
_SUBTITLES = ("特效字幕", "简繁中字", "中字")
_EXTRA = ("高码率", "帧享", "无删减", "合集", "全集")
_CODECS = {"H.265": "HEVC", "H.264": "H264"}


def _suffix(file: RemoteFile) -> str:
    return PurePosixPath(file.name).suffix.casefold()


def _is_video(file: RemoteFile) -> bool:
    return not file.is_dir and (file.is_video or _suffix(file) in _VIDEO_EXTENSIONS)


def _first(value: Any) -> Any:
    return next(iter(value), None) if isinstance(value, list) else value


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _parsed_source(parsed: dict[str, Any]) -> str | None:
    other = _as_list(parsed.get("other"))
    if "Remux" in other:
        return "REMUX"
    source = _first(parsed.get("source"))
    if source == "Web":
        return "WEBRip" if "Rip" in other else "WEB-DL"
    if source == "Blu-ray":
        return "BluRay"
    return source


def _compact(text: str) -> str:
    return "".join(char for char in normalize("NFKC", text).casefold() if char.isalnum())


def _looks_obfuscated(stem: str, compact: str) -> bool:
    if "\ufffd" in stem or len(compact) <= 3:
        return True
    if not re.fullmatch(r"[a-zA-Z0-9]+", stem):
        return False
    # Names such as Se7en and M3GAN contain a single number within a word.
    has_interleaved_digits = len(re.findall(r"(?<=[a-zA-Z])\d+(?=[a-zA-Z])", stem)) > 1
    is_hex_identifier = (
        len(stem) >= 8
        and any(char.isdigit() for char in stem)
        and re.fullmatch(r"[a-fA-F0-9]+", stem) is not None
    )
    return has_interleaved_digits or is_hex_identifier


def format_size_human(size_bytes: int) -> str:
    """Format byte size into human-readable string like '15.70 GB'."""
    if abs(size_bytes) < 1024:
        return f"{size_bytes} B"
    size = size_bytes / 1024
    for unit in ("KB", "MB", "GB", "TB", "PB", "EB"):
        if abs(size) < 1024 or unit == "EB":
            return f"{size:.2f} {unit}"
        size /= 1024
    raise AssertionError("No byte size unit selected")


def extract_media_tags(
    source_title: str,
    files: list[RemoteFile] | None = None,
) -> MediaTags:
    """Combine guessit output with Chinese quality/audio/subtitle keyword dictionary."""
    video = next((file for file in files or [] if _is_video(file)), None)
    labels = [video.name, source_title] if video else [source_title]
    parsed = [guessit(label) for label in labels if label]

    def first_parsed(key: str) -> Any:
        return next(
            (value for data in parsed if (value := _first(data.get(key))) is not None), None
        )

    label_text = " ".join(labels)
    other = [tag for data in parsed for tag in _as_list(data.get("other"))]
    dynamic_range = []
    if any(tag.startswith("HDR") for tag in other):
        dynamic_range.append("HDR")
    if "杜比视界" in label_text or "Dolby Vision" in other:
        dynamic_range.append("杜比视界")
    audio = [tag for tag in _LANGUAGES if tag in label_text]
    if "杜比全景声" not in audio and any(
        "Dolby Atmos" in _as_list(data.get("audio_codec")) for data in parsed
    ):
        audio.append("杜比全景声")
    subtitle_text = label_text.replace("简繁中字", "")
    subtitle = [
        tag for tag in _SUBTITLES if tag in (subtitle_text if tag == "中字" else label_text)
    ]
    codec = first_parsed("video_codec")
    return MediaTags(
        resolution=first_parsed("screen_size"),
        source=next((source for data in parsed if (source := _parsed_source(data))), None),
        codec=_CODECS.get(codec, codec),
        dynamic_range=dynamic_range,
        audio=audio,
        subtitle=subtitle,
        season=first_parsed("season"),
        episode=first_parsed("episode"),
        year=first_parsed("year"),
        extra=[tag for tag in _EXTRA if tag in label_text],
    )


def detect_warnings(
    query: str,
    files: list[RemoteFile],
    *,
    clean_video_max_mb: int = 50,
) -> list[WarningCode]:
    """Detect archive, obfuscated name, ad files, and subdir-only warnings."""
    if not files:
        return []
    regular_files = [file for file in files if not file.is_dir]
    if not regular_files:
        return ["SUBDIR_ONLY_NEEDS_INSPECT"]

    warnings: list[WarningCode] = []
    suffixes = {_suffix(file) for file in regular_files}
    videos = [file for file in regular_files if _is_video(file)]
    if not videos and suffixes & _ARCHIVE_EXTENSIONS:
        warnings.append("ENCRYPTED_ARCHIVE")

    limit = clean_video_max_mb * 1024**2
    has_small_video = any(0 < file.size_bytes < limit for file in videos)
    has_large_video = any(file.size_bytes >= limit for file in videos)
    if suffixes & _AD_EXTENSIONS or (
        has_small_video and (has_large_video or len(videos) < len(files))
    ):
        warnings.append("CONTAINS_AD_FILES")

    keyword = _compact(query)
    stems = [
        PurePosixPath(file.name).stem
        for file in regular_files
        if _suffix(file) not in _AD_EXTENSIONS
    ]
    if keyword and stems:
        pairs = {keyword[index : index + 2] for index in range(len(keyword) - 1)}
        matches = False
        suspicious = False
        for stem in stems:
            name = _compact(stem)
            if name and (
                name[0] == keyword[0]
                or name[-1] == keyword[-1]
                or any(pair in name for pair in pairs)
            ):
                matches = True
                break
            suspicious |= _looks_obfuscated(stem, name)
        if not matches and suspicious:
            warnings.append("SUSPECTED_OBFUSCATED_NAME")
    return warnings
