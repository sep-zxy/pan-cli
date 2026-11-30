from pan_cli.core.media_parser import detect_warnings, extract_media_tags, format_size_human
from pan_cli.models import RemoteFile


def test_format_size_human_scales():
    expected = {0: "0 B", 512: "512 B", 1048576: "1.00 MB", 16857746636: "15.70 GB"}
    for size, label in expected.items():
        assert format_size_human(size) == label


def test_extract_media_tags_combines_guessit_and_chinese_dict():
    tags = extract_media_tags(
        "Demo.2023.S01E03.1080p.BluRay.H264 高码率 杜比视界 国粤双语 特效字幕 无删减",
        [
            RemoteFile(fsid="dir", name="Demo.720p.MP4", is_dir=True),
            RemoteFile(
                fsid="file", name="Demo.2024.S02E04.2160p.WEB-DL.HEVC.HDR.mkv", is_video=True
            ),
        ],
    )
    assert (tags.resolution, tags.source, tags.codec) == ("2160p", "WEB-DL", "HEVC")
    assert (tags.year, tags.season, tags.episode) == (2024, 2, 4)
    assert tags.dynamic_range == ["HDR", "杜比视界"]
    assert tags.audio == ["国粤双语"]
    assert tags.subtitle == ["特效字幕"]
    assert tags.extra == ["高码率", "无删减"]


def test_detect_warnings_encrypted_archive_and_subdir_only():
    archives = [RemoteFile(fsid="1", name="电影.rar"), RemoteFile(fsid="2", name="电影.7z")]
    assert detect_warnings("电影", archives) == ["ENCRYPTED_ARCHIVE"]
    dirs = [RemoteFile(fsid="1", name="Season 01", is_dir=True)]
    assert detect_warnings("电影", dirs) == ["SUBDIR_ONLY_NEEDS_INSPECT"]


def test_detect_warnings_ad_files_and_small_ad_video():
    movie = RemoteFile(fsid="1", name="电影.mkv", size_bytes=12 * 1024**3, is_video=True)
    promo_image = RemoteFile(fsid="2", name="关注.jpg")
    promo_video = RemoteFile(fsid="3", name="广告.mp4", size_bytes=12 * 1024**2, is_video=True)
    assert detect_warnings("电影", [movie, promo_image]) == ["CONTAINS_AD_FILES"]
    assert detect_warnings("电影", [movie, promo_video]) == ["CONTAINS_AD_FILES"]
    assert "CONTAINS_AD_FILES" not in detect_warnings("短片", [promo_video])


def test_detect_warnings_obfuscated_vs_normal_filename():
    query = "唐人街探案3"
    scrambled = RemoteFile(fsid="1", name="ax99k2m1p.mkv", is_video=True)
    normal = RemoteFile(fsid="2", name="唐人街探案3.2021.2160p.mkv", is_video=True)
    short = RemoteFile(fsid="3", name="唐.mkv", is_video=True)
    alt_title = RemoteFile(fsid="4", name="Se7en.mkv", is_video=True)
    assert detect_warnings(query, [scrambled]) == ["SUSPECTED_OBFUSCATED_NAME"]
    assert detect_warnings(query, [normal, scrambled]) == []
    assert detect_warnings(query, [short]) == []
    assert detect_warnings("七宗罪", [alt_title]) == []
