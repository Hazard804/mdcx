from pathlib import Path

import pytest

from mdcx.config.extend import MoviePathSetting
from mdcx.core import scraper as scraper_module
from mdcx.models.enums import FileMode
from mdcx.models.flags import Flags
from mdcx.models.types import FileInfo


@pytest.mark.asyncio
async def test_failed_file_path_synced_before_show(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """#121: 失败文件移动到 failed 目录后，展示数据必须拿到新路径。"""
    Flags.reset()
    Flags.file_mode = FileMode.Default

    source = tmp_path / "ABC-123.mp4"
    source.write_bytes(b"video")
    failed_folder = tmp_path / "failed"
    failed_folder.mkdir()

    file_info = FileInfo.empty()
    file_info.number = "ABC-123"
    file_info.file_path = source
    file_info.folder_path = tmp_path
    file_info.file_name = "ABC-123.mp4"
    file_info.file_ex = ".mp4"
    file_info.file_show_name = "ABC-123"
    file_info.file_show_path = source

    async def fake_get_file_info_v2(_path):
        return file_info

    async def fake_process(_self, _file_info, _file_mode):
        return None, None

    async def fake_check_file(_path, _size):
        return True

    async def fake_failed_show(*_args, **_kwargs):
        return None

    captured = {}

    def fake_show_list_name(status, show_data, real_number=""):
        captured["status"] = status
        captured["path"] = show_data.file_info.file_path
        captured["exists"] = show_data.file_info.file_path.is_file()

    def fake_paths(_file_path=None, movie_path_override=None):
        return MoviePathSetting(
            movie_path=tmp_path,
            movie_paths=[tmp_path],
            success_folder=tmp_path,
            failed_folder=failed_folder,
            ignore_dirs=[],
            extrafanart_folder=tmp_path,
            softlink_path=tmp_path,
        )

    monkeypatch.setattr(scraper_module, "get_file_info_v2", fake_get_file_info_v2)
    monkeypatch.setattr(scraper_module.Scraper, "_process_one_file", fake_process)
    monkeypatch.setattr(scraper_module.Scraper, "_failed_file_info_show", fake_failed_show)
    monkeypatch.setattr(scraper_module, "check_file", fake_check_file)
    monkeypatch.setattr(scraper_module, "get_movie_path_setting", fake_paths)
    monkeypatch.setattr(scraper_module.signal, "show_list_name", fake_show_list_name)

    monkeypatch.setattr(scraper_module.manager.config, "main_mode", 1)
    monkeypatch.setattr(scraper_module.manager.config, "read_mode", [])
    monkeypatch.setattr(scraper_module.manager.config, "file_size", "0")
    monkeypatch.setattr(scraper_module.manager.config, "failed_file_move", 1)
    monkeypatch.setattr(scraper_module.manager.config, "soft_link", 0)
    monkeypatch.setattr(scraper_module.manager.config, "sub_type", [])
    monkeypatch.setattr(scraper_module.manager.config, "thread_time", 0)
    monkeypatch.setattr(scraper_module.manager.config, "switch_on", [])
    monkeypatch.setattr(scraper_module.manager.config, "scrape_like", "single")
    monkeypatch.setattr(scraper_module.manager.config, "website_single", "test")
    monkeypatch.setattr(scraper_module.manager.config, "show_web_log", False)

    scraper = scraper_module.Scraper(crawler_provider=object())
    await scraper.process_one_file((source, 1, 1))

    expected = failed_folder / "ABC-123.mp4"
    assert captured["status"] == "fail"
    assert captured["path"] == expected
    assert captured["exists"] is True
    assert source.exists() is False
