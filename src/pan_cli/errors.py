"""Standard error codes and business exception types for pan-cli."""

from __future__ import annotations

from enum import StrEnum


class ErrorCode(StrEnum):
    """Canonical error codes emitted in CLI JSON error envelopes."""

    PANSOU_UNREACHABLE = "PANSOU_UNREACHABLE"
    BDPAN_NOT_FOUND = "BDPAN_NOT_FOUND"
    BDPAN_NOT_AUTHENTICATED = "BDPAN_NOT_AUTHENTICATED"
    PATH_OUT_OF_SANDBOX = "PATH_OUT_OF_SANDBOX"
    QUARK_COOKIE_EXPIRED = "QUARK_COOKIE_EXPIRED"
    SESSION_EXPIRED = "SESSION_EXPIRED"
    SHARE_EXPIRED = "SHARE_EXPIRED"
    PASSCODE_INVALID = "PASSCODE_INVALID"
    QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
    RATE_LIMITED = "RATE_LIMITED"
    CONFIG_ERROR = "CONFIG_ERROR"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    CANDIDATE_NOT_FOUND = "CANDIDATE_NOT_FOUND"
    SLOT_ERROR = "SLOT_ERROR"
    TRANSFER_FAILED = "TRANSFER_FAILED"
    NOT_IMPLEMENTED = "NOT_IMPLEMENTED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class PanCliError(Exception):
    """Structured domain exception converted directly into JSON ErrorDetail."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        retryable: bool = False,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.hint = hint
