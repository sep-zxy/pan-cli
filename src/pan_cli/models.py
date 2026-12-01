"""Core Pydantic v2 models and JSON schemas shared across all pan-cli layers."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

DriveType = Literal["baidu", "quark"]
DriveFilter = Literal["all", "baidu", "quark"]
MediaTypeFilter = Literal["all", "movie", "series", "anime", "variety"]
CandidateStatus = Literal["pending", "valid", "invalid"]
WarningCode = Literal[
    "ENCRYPTED_ARCHIVE",
    "SUSPECTED_OBFUSCATED_NAME",
    "CONTAINS_AD_FILES",
    "SUBDIR_ONLY_NEEDS_INSPECT",
]


class MediaTags(BaseModel):
    """Structured media metadata extracted via guessit + Chinese dictionary."""

    resolution: str | None = None
    source: str | None = None
    codec: str | None = None
    dynamic_range: list[str] = Field(default_factory=list)
    audio: list[str] = Field(default_factory=list)
    subtitle: list[str] = Field(default_factory=list)
    season: int | None = None
    episode: int | None = None
    year: int | None = None
    extra: list[str] = Field(default_factory=list)


class RemoteFile(BaseModel):
    """File or directory entry inside a share link or cloud drive."""

    fsid: str
    name: str
    size_bytes: int = 0
    is_dir: bool = False
    is_video: bool = False
    path: str | None = None


class ShareInspection(BaseModel):
    """Result of read-only share verification and directory inspection."""

    share_url: str
    drive: DriveType
    root_name: str | None = None
    sub_dir: str | None = None
    files: list[RemoteFile] = Field(default_factory=list)
    total_size_bytes: int = 0
    video_count: int = 0
    has_subdirs: bool = False


class TransferResult(BaseModel):
    """Result of saving a cloud share into the user's drive."""

    status: Literal["completed", "submitted"]
    drive: DriveType
    dest_dir: str
    saved_root_path: str
    saved_files: list[str] = Field(default_factory=list)
    task_id: str | None = None


class AuthStatus(BaseModel):
    """Authentication diagnostic status for a drive adapter."""

    drive: DriveType
    authenticated: bool
    account: str | None = None
    message: str = "ok"


class NormalizedCandidate(BaseModel):
    """Deduplicated and rough-scored candidate stored in SQLite session queue."""

    drive_type: DriveType
    share_id: str
    share_url: str
    passcode: str | None = None
    sources: list[str] = Field(default_factory=list)
    source_title: str
    consensus_score: int = Field(ge=0, le=100)
    extra_tags: list[str] = Field(default_factory=list)


class SlotStat(BaseModel):
    """Execution telemetry for a single search slot."""

    slot: str
    status: Literal["ok", "timeout", "error", "skipped"]
    count: int = 0
    ms: int = 0
    error: str | None = None


class SearchSummary(BaseModel):
    """Funnel stage counters for a search invocation."""

    raw_found: int
    after_dedup: int
    inspected: int
    valid: int
    remaining_uninspected: int


class CandidateItem(BaseModel):
    """Verified candidate rendered to the Agent in search output."""

    id: str
    drive: DriveType
    sources: list[str]
    consensus_score: int
    source_title: str
    share_url: str
    passcode: str | None = None
    total_size_bytes: int
    total_size_human: str
    video_count: int
    has_subdirs: bool
    media_tags: MediaTags = Field(default_factory=MediaTags)
    files_preview: list[RemoteFile] = Field(default_factory=list)
    warnings: list[WarningCode] = Field(default_factory=list)


class SearchData(BaseModel):
    """Payload for `pan-cli search`."""

    query: str
    summary: SearchSummary
    slot_stats: list[SlotStat]
    candidates: list[CandidateItem]


class InspectData(BaseModel):
    """Payload for `pan-cli inspect`."""

    candidate_id: str
    drive: DriveType
    share_url: str
    sub_dir: str | None = None
    total_size_bytes: int
    total_size_human: str
    video_count: int
    files: list[RemoteFile]
    media_tags: MediaTags = Field(default_factory=MediaTags)
    warnings: list[WarningCode] = Field(default_factory=list)


class PostSaveInfo(BaseModel):
    """Post-save cleanup and rename summary."""

    cleaned_files: list[str] = Field(default_factory=list)
    skipped_clean_reason: str | None = None
    renamed_from: str | None = None
    renamed_to: str | None = None


class SaveData(BaseModel):
    """Payload for `pan-cli save`."""

    candidate_id: str
    drive: DriveType
    status: Literal["completed", "submitted", "dry_run"]
    dest_dir: str
    saved_root_path: str
    saved_files: list[str] = Field(default_factory=list)
    post_save: PostSaveInfo = Field(default_factory=PostSaveInfo)


class LsData(BaseModel):
    """Payload for `pan-cli ls`."""

    drive: DriveType
    path: str
    files: list[RemoteFile]


class DoctorCheckItem(BaseModel):
    """Health check status for one dependency or slot."""

    name: str
    ok: bool
    detail: str


class DoctorData(BaseModel):
    """Payload for `pan-cli doctor`."""

    pansou: DoctorCheckItem
    drives: dict[str, DoctorCheckItem]
    slots: list[DoctorCheckItem]


class ErrorDetail(BaseModel):
    """Structured error block inside CliEnvelope."""

    code: str
    message: str
    retryable: bool = False
    hint: str | None = None


class EnvelopeMeta(BaseModel):
    """Execution metadata inside CliEnvelope."""

    elapsed_ms: int = 0
    session_id: str | None = None
    fallback_triggered: bool | None = None


class CliEnvelope(BaseModel):
    """Top-level strict JSON output envelope for all CLI commands."""

    ok: bool
    command: str
    data: Any = None
    error: ErrorDetail | None = None
    meta: EnvelopeMeta = Field(default_factory=EnvelopeMeta)
