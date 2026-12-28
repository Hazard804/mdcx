from pathlib import Path

import pytest

from mdcx.config.enums import DownloadableFile, KeepableFile
from mdcx.config.manager import manager
from mdcx.core import web as web_module
from mdcx.core.web import thumb_download
from mdcx.models.types import CrawlersResult, OtherInfo


@pytest.mark.asyncio
async def test_thumb_download_falls_back_to_first_extrafanart_when_all_thumbs_fail(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    monkeypatch.setattr(manager.config, "download_files", [DownloadableFile.THUMB])
    monkeypatch.setattr(manager.config, "keep_files", [KeepableFile.TRAILER])

    downloaded_urls: list[str] = []

    async def fake_download(url: str, file_path: Path, folder_new_path: Path) -> bool:
        downloaded_urls.append(url)
        if "broken" in url:
            return False
        Path(file_path).write_bytes(b"still-image")
        return True

    async def fake_check_pic(path: str | Path):
        return (300, 400) if Path(path).exists() else None

    monkeypatch.setattr(web_module, "download_file_with_filepath", fake_download)
    monkeypatch.setattr(web_module, "check_pic_async", fake_check_pic)

    result = CrawlersResult.empty()
    result.number = "ABP-123"
    result.thumb = "https://example.test/broken.jpg"
    result.thumb_from = "javdb"
    result.thumb_list = []
    result.extrafanart_list = [("javdb", ["https://example.test/still1.jpg"])]

    other = OtherInfo.empty()
    folder = tmp_path / "folder"
    folder.mkdir()
    thumb_final_path = folder / "thumb.jpg"

    assert await thumb_download(result, other, "", folder, thumb_final_path, media_context=None) is True
    assert downloaded_urls == ["https://example.test/broken.jpg", "https://example.test/still1.jpg"]
    assert result.thumb_from == "剧照兜底"
    assert other.thumb_path == thumb_final_path
    assert thumb_final_path.exists()


@pytest.mark.asyncio
async def test_thumb_download_fails_when_fallback_extrafanart_is_empty(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    monkeypatch.setattr(manager.config, "download_files", [DownloadableFile.THUMB])
    monkeypatch.setattr(manager.config, "keep_files", [KeepableFile.TRAILER])

    async def fake_download(url: str, file_path: Path, folder_new_path: Path) -> bool:
        return False

    monkeypatch.setattr(web_module, "download_file_with_filepath", fake_download)

    result = CrawlersResult.empty()
    result.number = "ABP-123"
    result.thumb = "https://example.test/broken.jpg"
    result.thumb_from = "javdb"
    result.thumb_list = []
    result.extrafanart_list = [("javdb", [])]

    other = OtherInfo.empty()
    folder = tmp_path / "folder"
    folder.mkdir()
    thumb_final_path = folder / "thumb.jpg"

    assert await thumb_download(result, other, "", folder, thumb_final_path, media_context=None) is False
    assert other.thumb_path is None
