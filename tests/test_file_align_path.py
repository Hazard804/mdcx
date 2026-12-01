from pathlib import Path

import pytest

from mdcx.core import file as file_module
from mdcx.models.types import FileInfo


def _file_info(path: Path) -> FileInfo:
    info = FileInfo.empty()
    info.file_path = path
    info.folder_path = path.parent
    return info


@pytest.mark.asyncio
async def test_aligns_when_old_path_missing(tmp_path: Path):
    """#134: 旧路径已不存在、最终位置存在时，FileInfo 应对齐到最终位置。"""
    old_path = tmp_path / "ABC-123.mp4"
    final_path = tmp_path / "ABC-123-4K.mp4"
    final_path.write_bytes(b"video")

    info = _file_info(old_path)
    await file_module._align_final_path(info, old_path, final_path)

    assert info.file_path == final_path
    assert info.folder_path == final_path.parent


@pytest.mark.asyncio
async def test_keeps_path_when_target_is_another_file(tmp_path: Path):
    """#134: 目标是另一个真实存在的文件时不能改路径，避免指向错误文件。"""
    old_path = tmp_path / "ABC-123.mp4"
    final_path = tmp_path / "ABC-124.mp4"
    old_path.write_bytes(b"a")
    final_path.write_bytes(b"b")

    info = _file_info(old_path)
    await file_module._align_final_path(info, old_path, final_path)

    assert info.file_path == old_path


@pytest.mark.asyncio
async def test_keeps_path_when_target_missing(tmp_path: Path):
    """#134: 目标不存在时保持原路径，由调用方继续报错。"""
    old_path = tmp_path / "ABC-123.mp4"
    final_path = tmp_path / "not-exists.mp4"
    old_path.write_bytes(b"a")

    info = _file_info(old_path)
    await file_module._align_final_path(info, old_path, final_path)

    assert info.file_path == old_path
