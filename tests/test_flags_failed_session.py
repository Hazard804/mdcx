from pathlib import Path

import pytest

import mdcx.models.flags as flags_module
from mdcx.models.flags import Flags


@pytest.fixture(autouse=True)
def clean_failed_session():
    Flags.failed_session.clear()
    yield
    Flags.failed_session.clear()


def _video(tmp_path: Path, name: str = "ABC-001.mp4") -> Path:
    path = tmp_path / name
    path.write_bytes(b"video")
    return path


def test_recorded_file_is_skipped(tmp_path: Path):
    video = _video(tmp_path)
    Flags.record_failed_file(video)

    assert Flags.is_failed_in_session(video) is True


def test_replaced_file_is_scraped_again(tmp_path: Path):
    """文件被替换（大小或修改时间变化）后不能继续跳过。"""
    video = _video(tmp_path)
    Flags.record_failed_file(video)

    video.write_bytes(b"a-new-and-longer-video")

    assert Flags.is_failed_in_session(video) is False


def test_duplicate_failures_do_not_grow(tmp_path: Path):
    video = _video(tmp_path)
    for _ in range(5):
        Flags.record_failed_file(video)

    assert len(Flags.failed_session) == 1


def test_session_is_capped_and_drops_oldest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(flags_module, "MAX_FAILED_SESSION", 2)
    first = _video(tmp_path, "ABC-001.mp4")
    second = _video(tmp_path, "ABC-002.mp4")
    third = _video(tmp_path, "ABC-003.mp4")

    for video in (first, second, third):
        Flags.record_failed_file(video)

    assert len(Flags.failed_session) == 2
    assert Flags.is_failed_in_session(first) is False
    assert Flags.is_failed_in_session(second) is True
    assert Flags.is_failed_in_session(third) is True


def test_reset_keeps_session_records(tmp_path: Path):
    """reset() 只清理单轮状态，失败记录要跨轮保留，重启进程才清空。"""
    video = _video(tmp_path)
    Flags.record_failed_file(video)

    Flags.reset()

    assert Flags.is_failed_in_session(video) is True


def test_forget_failed_files_removes_record(tmp_path: Path):
    video = _video(tmp_path)
    Flags.record_failed_file(video)

    Flags.forget_failed_files([video])

    assert Flags.is_failed_in_session(video) is False


def test_missing_file_is_not_recorded(tmp_path: Path):
    Flags.record_failed_file(tmp_path / "not-exists.mp4")

    assert Flags.failed_session == {}


def test_skip_session_failed_filters_recorded_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from mdcx.core import scraper as scraper_module

    monkeypatch.setattr(scraper_module.manager.config, "skip_failed_files", True)
    failed = _video(tmp_path, "ABC-001.mp4")
    pending = _video(tmp_path, "ABC-002.mp4")
    Flags.record_failed_file(failed)

    scraper = scraper_module.Scraper(crawler_provider=object())

    assert scraper._skip_session_failed([failed, pending]) == [pending]


def test_skip_session_failed_can_be_disabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from mdcx.core import scraper as scraper_module

    monkeypatch.setattr(scraper_module.manager.config, "skip_failed_files", False)
    failed = _video(tmp_path, "ABC-001.mp4")
    Flags.record_failed_file(failed)

    scraper = scraper_module.Scraper(crawler_provider=object())

    assert scraper._skip_session_failed([failed]) == [failed]
