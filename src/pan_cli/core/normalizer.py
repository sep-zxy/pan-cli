"""URL normalization, link/passcode extraction, deduplication, and rough scoring (Spec 04)."""

from __future__ import annotations

import re
from html import unescape
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup, NavigableString, Script

from pan_cli.models import DriveType, MediaTypeFilter, NormalizedCandidate
from pan_cli.slots.base import RawCandidate

_SHARE_PATH = re.compile(r"/s/([a-zA-Z0-9_-]+)/?")
_SHARE_ID = re.compile(r"[a-zA-Z0-9_-]+")
_PASSCODE = re.compile(r"[a-zA-Z0-9]{4}")
_ADJACENT_PASSCODE = re.compile(
    r"(?:提取码[:：\s]*|密码[:：\s]*|\bpwd=)([a-z0-9]{4})(?![a-z0-9])",
    re.IGNORECASE,
)
_LINK = re.compile(
    r"(?P<share>(?<![a-z0-9_.@/:+-])(?:https?://|//)?"
    r"(?:pan\.baidu\.com/(?:s/[a-z0-9_-]+/?|share/init/?)|pan\.quark\.cn/s/[a-z0-9_-]+/?)"
    r"(?:[?#][a-z0-9_.~%!$&()*+,;=:@/?#-]*)?(?![a-z0-9_/-]|\.[a-z0-9]))"
    r"|(?:https?|ftp|thunder|ed2k)://|magnet:\?"
    r"|(?<![a-z0-9_.@/+-])(?:[a-z0-9-]+\.)+[a-z]{2,}/",
    re.IGNORECASE,
)
_HTML_TAG = re.compile(r"<[a-z!][^>]*>", re.IGNORECASE)
_SOURCE_SCORES = {
    "sidhub": 55,
    "pansou:qiwei": 50,
    "pansou:quarktv": 50,
    "wpzyz": 48,
    "cinemafan": 46,
}
_QUALITY_SCORES = (
    (re.compile(r"(?<![a-z0-9])(?:4k|2160p)(?![a-z0-9])"), 18),
    (re.compile(r"(?<![a-z0-9])(?:remux|blu-?ray|bdmv)(?![a-z0-9])|原盘|蓝光"), 10),
    (re.compile(r"(?<![a-z0-9])(?:hdr(?:10\+?)?|dv)(?![a-z0-9])|高码|帧享|杜比"), 6),
    (re.compile(r"(?<![a-z0-9])1080p(?![a-z0-9])"), 4),
    (re.compile(r"国粤|双语|中字|特效字幕"), 4),
    (re.compile(r"(?<![a-z0-9])(?:202[4-6])(?![a-z0-9])"), 3),
    (re.compile(r"(?<![a-z0-9])(?:tc|ts|cam|hdts)(?![a-z0-9])|枪版|抢先版"), -30),
)
_NON_VIDEO_SPAM = re.compile(
    r"txt全文|有声剧|有声书|电子书|网盘小说|\.(?:txt|epub|mobi|pdf|azw3)\b",
    re.IGNORECASE,
)
_VIDEO_HINT = re.compile(
    r"4k|2160p|1080p|720p|hdr|remux|原盘|蓝光|高码|帧享|杜比|mkv|mp4",
    re.IGNORECASE,
)
_SERIES_MARKER = re.compile(
    r"第[一二三四五六七八九十0-9]+季|全[0-9]+集|更新至[0-9]+|s0[1-9]|短剧|漫剧|剧版|连载",
    re.IGNORECASE,
)
_MEDIA_TYPE_BOOST = {
    "movie": re.compile(r"电影|影版|剧场版"),
    "series": re.compile(r"全[0-9]+集|全集|第[一二三四五六七八九十0-9]+季|s0[1-9]|剧版|合集", re.I),
    "anime": re.compile(r"动漫|番剧|国漫|日漫|动画|全[0-9]+集|合集", re.I),
    "variety": re.compile(r"综艺|真人秀|加更|先导|期全|完整版", re.I),
}


def _link_text(text: str) -> str:
    if not _HTML_TAG.search(text):
        return unescape(text)
    soup = BeautifulSoup(text, "html.parser")
    for anchor in soup.find_all("a", href=True):
        href = anchor.get("href")
        if isinstance(href, str) and _LINK.match(href) and href not in anchor.get_text():
            anchor.insert(0, href)
    return soup.get_text(" ", types=(NavigableString, Script))


def _title_quality(title: str) -> list[int]:
    # A final .ts extension describes the container, not a telesync release.
    folded = title.strip().casefold().removesuffix(".ts")
    return [points for pattern, points in _QUALITY_SCORES if pattern.search(folded)]


def _title_completeness(title: str) -> tuple[int, int]:
    return len(_title_quality(title)), len(title.strip())


def extract_links_and_passcodes(
    text: str,
    *,
    default_source: str = "unknown",
    default_title: str = "",
    page_url: str | None = None,
) -> list[RawCandidate]:
    """Extract Baidu/Quark share URLs and adjacent 4-char passcodes from text/HTML."""
    text = _link_text(text)
    links = list(_LINK.finditer(text))
    candidates = []
    for index, match in enumerate(links):
        url = match.group("share")
        if url is None:
            continue
        end = match.end() + 60
        if index + 1 < len(links):
            end = min(end, links[index + 1].start())
        code = _ADJACENT_PASSCODE.search(text[match.end() : end])
        try:
            drive, _, canonical_url, passcode = normalize_share_url(url.rstrip(",.;:)!?"))
        except ValueError:
            continue
        candidates.append(
            RawCandidate(
                source=default_source,
                source_title=default_title,
                share_url=canonical_url,
                passcode=passcode or (code[1] if code else None),
                drive_type=drive,
                page_url=page_url,
            )
        )
    return candidates


def normalize_share_url(
    url: str, passcode: str | None = None
) -> tuple[DriveType, str, str, str | None]:
    """Return (drive_type, share_id, canonical_url, extracted_passcode)."""
    url = unescape(url.strip())
    if re.match(r"^(?:[a-zA-Z][a-zA-Z0-9+.-]*:|//)", url) is None:
        url = f"//{url}"
    parsed = urlsplit(url)
    if parsed.scheme not in ("", "http", "https") or parsed.username is not None:
        raise ValueError("Unsupported share URL")

    params = parse_qs(parsed.query)
    path_match = _SHARE_PATH.fullmatch(parsed.path)
    passcode = passcode.strip() if passcode else None
    if not passcode:
        passcode = next((pwd for pwd in params.get("pwd", []) if _PASSCODE.fullmatch(pwd)), None)

    if parsed.hostname == "pan.baidu.com":
        if path_match:
            share_id = path_match[1]
            if len(share_id) > 1:
                share_id = share_id.removeprefix("1")
        elif parsed.path.rstrip("/") == "/share/init":
            share_id = params.get("surl", [""])[0]
            if not _SHARE_ID.fullmatch(share_id):
                raise ValueError("Invalid Baidu share ID")
        else:
            raise ValueError("Unsupported Baidu share path")
        return "baidu", share_id, f"https://pan.baidu.com/s/1{share_id}", passcode

    if parsed.hostname == "pan.quark.cn" and path_match:
        share_id = path_match[1]
        return "quark", share_id, f"https://pan.quark.cn/s/{share_id}", passcode

    raise ValueError("Unsupported share URL")


def deduplicate_and_score(
    candidates: list[RawCandidate],
    *,
    query: str = "",
    media_type: MediaTypeFilter = "all",
) -> list[NormalizedCandidate]:
    """Filter to Baidu/Quark, dedup by (drive_type, share_id), and sort by consensus_score desc."""
    merged: dict[tuple[DriveType, str], NormalizedCandidate] = {}
    for candidate in candidates:
        title = candidate.source_title
        if query.strip() and _NON_VIDEO_SPAM.search(title) and not _VIDEO_HINT.search(title):
            continue
        try:
            drive, share_id, url, passcode = normalize_share_url(
                candidate.share_url, candidate.passcode
            )
        except ValueError:
            continue
        key = (drive, share_id)
        if key not in merged:
            merged[key] = NormalizedCandidate(
                drive_type=drive,
                share_id=share_id,
                share_url=url,
                passcode=passcode,
                sources=[candidate.source],
                source_title=candidate.source_title,
                consensus_score=0,
                extra_tags=list(dict.fromkeys(candidate.extra_tags)),
            )
            continue

        item = merged[key]
        if candidate.source not in item.sources:
            item.sources.append(candidate.source)
        item.passcode = item.passcode or passcode
        if _title_completeness(candidate.source_title) > _title_completeness(item.source_title):
            item.source_title = candidate.source_title
        item.extra_tags = list(dict.fromkeys([*item.extra_tags, *candidate.extra_tags]))

    keywords = query.casefold().split()
    type_pattern = _MEDIA_TYPE_BOOST.get(media_type)
    for item in merged.values():
        source_keys = [source.casefold() for source in item.sources]
        base = max(_SOURCE_SCORES.get(source, 42) for source in source_keys)
        sites = {source.partition(":")[0] for source in source_keys}
        consensus = min((len(sites) - 1) * 15, 30)
        title_points = sum(_title_quality(item.source_title))
        title = item.source_title.casefold()
        query_bonus = 5 if keywords and all(word in title for word in keywords) else 0
        type_delta = 0
        if media_type != "all":
            if media_type == "movie" and _SERIES_MARKER.search(item.source_title):
                type_delta -= 15
            if type_pattern is not None and type_pattern.search(item.source_title):
                type_delta += 6
        item.consensus_score = max(
            0, min(100, base + consensus + title_points + query_bonus + type_delta)
        )

    return sorted(merged.values(), key=lambda item: item.consensus_score, reverse=True)
