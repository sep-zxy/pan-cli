import pytest

from pan_cli.core.normalizer import (
    deduplicate_and_score,
    extract_links_and_passcodes,
    normalize_share_url,
)
from pan_cli.slots.base import RawCandidate


def test_normalize_share_url_strips_prefix_and_extracts_pwd():
    canonical = "https://pan.baidu.com/s/1abc"
    assert normalize_share_url(f"{canonical}?pwd=1234&from=home") == (
        "baidu",
        "abc",
        canonical,
        "1234",
    )
    assert normalize_share_url("https://pan.baidu.com/share/init?surl=abc") == (
        "baidu",
        "abc",
        canonical,
        None,
    )
    assert normalize_share_url("https://pan.baidu.com/s/abc?pwd=1234", "AbCd") == (
        "baidu",
        "abc",
        canonical,
        "AbCd",
    )
    assert normalize_share_url("https://pan.quark.cn/s/xyz?pwd=9999") == (
        "quark",
        "xyz",
        "https://pan.quark.cn/s/xyz",
        "9999",
    )
    for url in ("https://www.alipan.com/s/xyz", "https://pan.baidu.com.example.org/s/1abc"):
        with pytest.raises(ValueError):
            normalize_share_url(url)


def test_extract_links_and_passcodes_pairs_multiple_links_accurately():
    html = (
        '<a href="https://pan.baidu.com/share/init?surl=abc&amp;from=home">百度</a>'
        '<span>提取码：<b>1a2B</b></span><a href="https://pan.quark.cn/s/xyz">夸克</a>'
        '<a href="magnet:?xt=urn:btih:sample">磁力</a> 密码：9999'
    )
    page = "https://example.org/movie"
    candidates = extract_links_and_passcodes(
        html, default_source="example", default_title="电影", page_url=page
    )
    assert [(item.drive_type, item.share_url, item.passcode) for item in candidates] == [
        ("baidu", "https://pan.baidu.com/s/1abc", "1a2B"),
        ("quark", "https://pan.quark.cn/s/xyz", None),
    ]
    assert [(item.source, item.source_title, item.page_url) for item in candidates] == [
        ("example", "电影", page),
        ("example", "电影", page),
    ]
    plain = "https://pan.baidu.com/s/1abc 密码：1234 https://pan.quark.cn/s/xyz pwd=abcd"
    assert [item.passcode for item in extract_links_and_passcodes(plain)] == ["1234", "abcd"]
    plain = "https://pan.quark.cn/s/xyz www.alipan.com/s/not-target pwd=abcd"
    assert [item.passcode for item in extract_links_and_passcodes(plain)] == [None]


def _quark(source: str, title: str, share_id: str, **kwargs) -> RawCandidate:
    return RawCandidate(
        source=source,
        source_title=title,
        share_url=f"https://pan.quark.cn/s/{share_id}",
        drive_type="quark",
        **kwargs,
    )


def test_deduplicate_merges_cross_site_sources_and_keeps_passcode():
    candidates = [
        _quark("sidhub", "电影", "same", extra_tags=["中字"]),
        _quark(
            "pansou:quarktv",
            "电影 4K 高码率",
            "same?from=other",
            passcode="A123",
            extra_tags=["HDR", "中字"],
        ),
        _quark("sidhub", "电影", "same", extra_tags=["合集"]),
        _quark("invalid", "电影", "ignored").model_copy(update={"share_url": "magnet:?xt=invalid"}),
    ]
    [item] = deduplicate_and_score(
        [
            *candidates,
            _quark("unknown", "电影 TXT全文 小说", "spam_txt"),
            _quark("unknown", "多人有声剧《电影》", "spam_audio"),
        ],
        query="电影",
    )
    assert item.share_url == "https://pan.quark.cn/s/same"
    assert item.sources == ["sidhub", "pansou:quarktv"]
    assert item.passcode == "A123"
    assert item.source_title == "电影 4K 高码率"
    assert item.extra_tags == ["中字", "HDR", "合集"]


def test_consensus_scoring_rewards_multi_source_and_4k_penalizes_cam():
    candidates = [
        _quark("sidhub", "电影 4K 2160p 高码率 HDR 国粤中字", "high"),
        _quark("pansou:qiwei", "电影 4K", "high"),
        _quark("wpzyz", "电影", "high"),
        _quark("cinemafan", "电影", "high"),
        _quark("pansou:qiwei", "电影.1080p.ts", "same_site"),
        _quark("pansou:quarktv", "电影.1080p.ts", "same_site"),
        _quark("unknown", "电影 TC 枪版", "low"),
    ]
    high, same_site, low = deduplicate_and_score(candidates, query="电影")
    assert high.consensus_score == 100
    assert same_site.sources == ["pansou:qiwei", "pansou:quarktv"]
    assert same_site.consensus_score == 59
    assert low.consensus_score == 17

    ranked = deduplicate_and_score(
        [
            _quark("unknown", "片名 1080P", "plain_1080"),
            _quark("unknown", "片名 1080P 原盘", "bdmv_1080"),
            _quark("unknown", "片名 4K", "uhd_4k"),
        ],
        query="片名",
    )
    assert [r.share_id for r in ranked] == ["uhd_4k", "bdmv_1080", "plain_1080"]

    typed = deduplicate_and_score(
        [
            _quark("unknown", "唐人街探案 网剧 第1季 全12集 4K", "tv_pack"),
            _quark("unknown", "唐人街探案 电影版 4K", "movie_pack"),
        ],
        query="唐人街探案",
        media_type="movie",
    )
    assert [r.share_id for r in typed] == ["movie_pack", "tv_pack"]


def test_deduplicate_sorts_descending_by_score():
    items = deduplicate_and_score(
        [
            _quark("unknown", "电影 1080p", "third"),
            _quark("sidhub", "电影", "first"),
            _quark("pansou:qiwei", "Cats 1080p", "second"),
        ]
    )
    assert [(item.share_id, item.consensus_score) for item in items] == [
        ("first", 55),
        ("second", 54),
        ("third", 46),
    ]
