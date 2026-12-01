"""Paths and verified runtime artifacts for the portable CLI."""

from __future__ import annotations

import hashlib
import io
import os
import platform
import re
import shutil
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

import httpx

from pan_cli.errors import ErrorCode, PanCliError

_BDPAN_VERSION = "3.9.0"
_BDPAN_CDN = "https://issuecdn.baidupcs.com/issue/netdisk/ai-bdpan"
# Official download metadata: https://pan.baidu.com/act/v2/api/conf?conf_key=nd_ai_bdpan
# Archive SHA-256 pins the reviewed download; executable SHA-256 matches its checksums.txt.
_BDPAN_PACKAGES = {
    ("linux", "amd64"): (
        "linux",
        "323a75f7fb663535a456934f4b77aa07489d2de7e87b73d201b66d45fb3c8073",
        "657392621152ba79a4caf6942eaf3b26ec56b25b03d39456ae227fc680434742",
    ),
    ("linux", "arm64"): (
        "linux-arm",
        "2359f7cd48b67486bb22c43b6ff6e9faccc1213a7835e611d81fb0f1b7ef77c9",
        "8d47ca891d78c526e040ba7511b0922b2c38b85d262338e1eb86e5eabb95af25",
    ),
    ("darwin", "amd64"): (
        "mac-intel",
        "48e5ce6597d35039b1c77877e1cb2e4602d2db817514dd9aa31b7856c0ca51e1",
        "470092e8eeae2cf232348c28b2e4da043510d7134fa41b6fdf521ab6d0917a8f",
    ),
    ("darwin", "arm64"): (
        "mac-arm",
        "719cc0cc2695630e3395d7e9e08c0fdfedad381b16794e110cd06d978564554d",
        "fb590b99c5eee7223cc035883ebb9e8d1dab77fc827cdd5e7d25f67efaffc1dc",
    ),
    ("windows", "amd64"): (
        "win",
        "579a5a7e5c4e6f669bf6c120ca97308f9457a2e03cc9832363b97bf7aeda498f",
        "508d05417f29cea545846ac02ef32cbed288d5304a394c43c15b2150265235ae",
    ),
}
_MAX_BDPAN_ARCHIVE_BYTES = 32 * 1024 * 1024
_MAX_BDPAN_REDIRECTS = 3
_BDPAN_CDN_EDGE = re.compile(r"9ed0106b2938aa9f-[0-9a-f]{16}\.jomoxc\.com")


def runtime_cache_dir() -> Path:
    """Return the per-user cache directory shared by portable runtime components."""
    if override := os.environ.get("PAN_CLI_CACHE_DIR"):
        return Path(override).expanduser().resolve()
    if xdg_cache := os.environ.get("XDG_CACHE_HOME"):
        return Path(xdg_cache).expanduser().resolve() / "pan-cli"
    if sys.platform == "win32":
        appdata = os.environ.get("LOCALAPPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Local"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path.home() / ".cache"
    return base / "pan-cli"


def _is_verified_binary(path: Path, expected_sha256: str) -> bool:
    if path.is_symlink() or not path.is_file() or not os.access(path, os.X_OK):
        return False
    try:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == expected_sha256
    except OSError:
        return False


def _download_archive(url: str, checksum: str) -> bytes:
    archive = bytearray()
    target = httpx.URL(url)
    with httpx.Client(timeout=30.0, follow_redirects=False) as client:
        for _ in range(_MAX_BDPAN_REDIRECTS + 1):
            # The official Windows ZIP redirects to an HTTPS edge on port 443 or 9082.
            official_host = target.host == "issuecdn.baidupcs.com" and target.port is None
            cdn_edge = _BDPAN_CDN_EDGE.fullmatch(target.host) and target.port in (None, 443, 9082)
            if target.scheme != "https" or target.userinfo or not (official_host or cdn_edge):
                raise ValueError("bdpan CDN redirected to an unapproved endpoint")
            with client.stream("GET", target) as response:
                if response.next_request is not None:
                    target = response.next_request.url
                    continue
                response.raise_for_status()
                for chunk in response.iter_bytes():
                    if len(archive) + len(chunk) > _MAX_BDPAN_ARCHIVE_BYTES:
                        raise ValueError("bdpan archive exceeds the download limit")
                    archive.extend(chunk)
                break
        else:
            raise ValueError("bdpan CDN exceeded the redirect limit")
    if hashlib.sha256(archive).hexdigest() != checksum:
        raise ValueError("bdpan archive SHA-256 mismatch")
    return bytes(archive)


def _verified_executable(archive: bytes, name: str, expected_sha256: str) -> bytes:
    paths = (f"bdpan/{name}", "bdpan/checksums.txt")
    if name.endswith(".exe"):
        with zipfile.ZipFile(io.BytesIO(archive)) as package:
            binary, checksums = (package.read(path) for path in paths)
    else:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as package:
            members = [package.getmember(path) for path in paths]
            if not all(member.isfile() for member in members):
                raise ValueError("bdpan archive members must be regular files")
            readers = [package.extractfile(member) for member in members]
            if any(reader is None for reader in readers):
                raise ValueError("bdpan archive members are missing")
            binary, checksums = (reader.read() for reader in readers if reader is not None)

    manifest_sha256 = next(
        (
            fields[0].lower()
            for line in checksums.decode("utf-8-sig").splitlines()
            if len(fields := line.split(maxsplit=1)) == 2 and fields[1].removeprefix("*") == name
        ),
        None,
    )
    if hashlib.sha256(binary).hexdigest() != expected_sha256 or manifest_sha256 != expected_sha256:
        raise ValueError("bdpan executable SHA-256 mismatch")
    return binary


def _store_executable(path: Path, binary: bytes, expected_sha256: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(binary)
            stream.close()
            temporary.chmod(0o700)
            if not _is_verified_binary(path, expected_sha256):
                try:
                    temporary.replace(path)
                except PermissionError:
                    # A concurrent process may have installed and started the same file.
                    if not _is_verified_binary(path, expected_sha256):
                        raise
        finally:
            temporary.unlink(missing_ok=True)


def prepare_bdpan() -> Path:
    """Reuse a verified per-user download or obtain the pinned official executable."""
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)
    if system == "windows" and arch == "arm64":
        arch = "amd64"  # Windows 11 on ARM can run the official x64 binary.
    package = _BDPAN_PACKAGES.get((system, arch))
    binary_name = "bdpan.exe" if system == "windows" else "bdpan"
    if package is not None:
        cache = runtime_cache_dir() / "bdpan" / _BDPAN_VERSION / f"{system}-{arch}" / binary_name
        cdn_folder, archive_sha256, binary_sha256 = package
        if _is_verified_binary(cache, binary_sha256):
            return cache
    if executable := shutil.which("bdpan"):
        return Path(executable).resolve()
    if package is None:
        raise PanCliError(
            ErrorCode.BDPAN_NOT_FOUND,
            f"当前平台暂不支持自动准备 bdpan：{system}/{machine}。",
            hint="请在配置中设置 drives.baidu.bdpan_bin。",
        )

    extension = "zip" if system == "windows" else "tar.gz"
    url = (
        f"{_BDPAN_CDN}/{cdn_folder}/{_BDPAN_VERSION}/"
        f"bdpan-{_BDPAN_VERSION}-{system}-{arch}.{extension}"
    )
    try:
        archive = _download_archive(url, archive_sha256)
        binary = _verified_executable(archive, binary_name, binary_sha256)
        _store_executable(cache, binary, binary_sha256)
    except httpx.HTTPError as exc:
        raise PanCliError(
            ErrorCode.BDPAN_NOT_FOUND, "无法下载百度官方 bdpan，请检查网络。", retryable=True
        ) from exc
    except (OSError, ValueError, KeyError, tarfile.TarError, zipfile.BadZipFile) as exc:
        raise PanCliError(
            ErrorCode.BDPAN_NOT_FOUND,
            "无法校验或缓存百度官方 bdpan。",
            hint="请检查缓存目录权限，或配置 drives.baidu.bdpan_bin。",
        ) from exc
    return cache
