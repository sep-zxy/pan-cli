from conftest import FakeDriveAdapter
from pan_cli.config import PostSaveConfig
from pan_cli.core.post_save import run_post_save
from pan_cli.models import RemoteFile, TransferResult

DEST = "/影视仓/电影"
ROOT = f"{DEST}/Release.Name"


def _transfer(*files: str, flat: bool = False) -> TransferResult:
    root = DEST if flat else ROOT
    return TransferResult(
        status="completed",
        drive="quark",
        dest_dir=DEST,
        saved_root_path=root,
        saved_files=[f"{root}/{name}" for name in files],
    )


def _file(name: str, size_mb: int = 0, *, video: bool = False) -> RemoteFile:
    return RemoteFile(fsid=name, name=name, size_bytes=size_mb * 1024**2, is_video=video)


async def test_clean_deletes_junk_and_small_ad_video_while_protecting_subtitles():
    files = [
        _file("12GB.mkv", 12 * 1024, video=True),
        _file("AD.MP4", 10, video=True),
        _file("关注.JPG"),
        _file("防失联.txt"),
        _file("movie.ass"),
        _file("../existing.txt"),
    ]
    drive = FakeDriveAdapter(dirs={ROOT: files})
    transfer = _transfer(*(file.name for file in files[:-1]))
    config = PostSaveConfig(clean_extensions=[".txt", ".jpg", ".ass"])

    result, info = await run_post_save(drive, transfer, config, clean=True)

    assert info.cleaned_files == ["AD.MP4", "关注.JPG", "防失联.txt"]
    assert drive.deleted_paths == [[f"{ROOT}/{name}" for name in info.cleaned_files]]
    assert result.saved_files == [f"{ROOT}/12GB.mkv", f"{ROOT}/movie.ass"]


async def test_clean_skips_video_size_rule_when_all_videos_are_small():
    filenames = ["clip1.mp4", "clip2.mp4", "clip3.mp4"]
    files = [_file(name, 20, video=True) for name in filenames] + [_file("readme.txt")]
    drive = FakeDriveAdapter(dirs={ROOT: files})

    result, info = await run_post_save(
        drive, _transfer(*filenames, "readme.txt"), PostSaveConfig(), clean=True
    )

    assert drive.deleted_paths == [[f"{ROOT}/readme.txt"]]
    assert result.saved_files == [f"{ROOT}/{name}" for name in filenames]
    assert info.skipped_clean_reason


async def test_clean_never_scans_parent_dest_dir_for_single_file_transfer():
    files = [_file("new.mp4", 100, video=True), _file("existing.txt"), _file("old.jpg")]
    drive = FakeDriveAdapter(dirs={DEST: files})

    result, info = await run_post_save(
        drive, _transfer("new.mp4", flat=True), PostSaveConfig(), clean=True
    )

    assert not drive.deleted_paths
    assert not info.cleaned_files
    assert result.saved_files == [f"{DEST}/new.mp4"]


async def test_rename_updates_folder_name_and_rewrites_saved_paths():
    drive = FakeDriveAdapter()
    transfer = _transfer("movie.mkv", "Season 01/subtitle.srt")
    name = "唐人街探案3 (2021)"

    result, info = await run_post_save(drive, transfer, PostSaveConfig(), rename_to=f" /{name}\\ ")

    assert drive.renamed_calls == [(ROOT, name)]
    assert info.renamed_from == "Release.Name"
    assert info.renamed_to == name
    assert result.saved_root_path == f"{DEST}/{name}"
    assert result.saved_files == [
        f"{DEST}/{name}/movie.mkv",
        f"{DEST}/{name}/Season 01/subtitle.srt",
    ]


async def test_dry_run_computes_plan_without_calling_delete_or_rename():
    drive = FakeDriveAdapter(dirs={ROOT: [_file("ad.txt")]})
    transfer = _transfer("movie.mkv", "ad.txt")

    result, info = await run_post_save(
        drive, transfer, PostSaveConfig(), clean=True, rename_to="NewName", dry_run=True
    )

    assert result == transfer
    assert info.cleaned_files == ["ad.txt"]
    assert info.renamed_to == "NewName"
    assert not drive.deleted_paths
    assert not drive.renamed_calls


async def test_submitted_status_skips_remote_post_save():
    class UnreadyDrive(FakeDriveAdapter):
        async def list_dir(self, path: str) -> list[RemoteFile]:
            raise AssertionError("submitted transfer cannot be listed")

    drive = UnreadyDrive()
    transfer = _transfer().model_copy(update={"status": "submitted"})

    result, info = await run_post_save(
        drive, transfer, PostSaveConfig(), clean=True, rename_to="NewName"
    )

    assert result == transfer
    assert info.skipped_clean_reason == "transfer_still_submitted"
    assert not drive.deleted_paths
    assert not drive.renamed_calls
