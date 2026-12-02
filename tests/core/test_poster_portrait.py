"""海报竖版构图的回归测试(#124).

部分站点(如 airav)只提供 800x537 的横版封面, 其像素面积远大于 thumb 右裁结果,
此前按面积比较会被判为「更优」而直接当 poster, 表现为「Poster 没有裁剪」.
"""

import pytest

from mdcx.core.web import (
    PosterCandidate,
    _is_existing_poster_better_than_youma_crop,
    _is_portrait_poster,
    _select_best_poster_candidate,
)
from mdcx.models.types import CrawlersResult, OtherInfo


def test_portrait_judgement():
    assert _is_portrait_poster((800, 537)) is False
    assert _is_portrait_poster((800, 450)) is False
    assert _is_portrait_poster((1200, 1800)) is True
    assert _is_portrait_poster((1000, 950)) is True
    assert _is_portrait_poster((0, 0)) is False


def test_select_best_candidate_rejects_landscape_only():
    """候选全是横图时不能直下, 返回 None 让上层走裁剪."""
    candidates = [
        PosterCandidate("airav", "https://example.test/a.jpg", False, (800, 537)),
        PosterCandidate("airav", "https://example.test/b.jpg", False, (800, 450)),
    ]
    assert _select_best_poster_candidate(candidates, crop_size=(379, 537)) is None


def test_select_best_candidate_prefers_portrait_even_if_smaller_area():
    """竖版图优先于面积更大的横版图."""
    candidates = [
        PosterCandidate("airav", "https://example.test/wide.jpg", False, (800, 537)),
        PosterCandidate("amazon", "https://example.test/tall.jpg", True, (600, 900)),
    ]
    best = _select_best_poster_candidate(candidates, crop_size=(379, 537))
    assert best is not None
    assert best.url == "https://example.test/tall.jpg"


@pytest.mark.asyncio
async def test_landscape_poster_is_not_better_than_youma_crop(monkeypatch: pytest.MonkeyPatch):
    """横版封面即使面积更大, 也不能判为「不弱于右裁剪」."""

    async def fake_get_image_size(url, media_context=None):
        return 800, 537

    async def fake_crop_size(path):
        return 379, 537

    monkeypatch.setattr("mdcx.core.web._get_image_size", fake_get_image_size)
    monkeypatch.setattr("mdcx.core.web._get_thumb_right_crop_size_from_path", fake_crop_size)

    result = CrawlersResult.empty()
    result.poster = "https://airav.io/storage/cover/big/188555.jpg"

    assert await _is_existing_poster_better_than_youma_crop(result, OtherInfo.empty()) is False


@pytest.mark.asyncio
async def test_portrait_poster_still_compared_by_area(monkeypatch: pytest.MonkeyPatch):
    """竖版海报仍按原有面积/高度规则比较, 不改变正常站点的行为."""

    async def fake_get_image_size(url, media_context=None):
        return 1200, 1800

    async def fake_crop_size(path):
        return 379, 537

    monkeypatch.setattr("mdcx.core.web._get_image_size", fake_get_image_size)
    monkeypatch.setattr("mdcx.core.web._get_thumb_right_crop_size_from_path", fake_crop_size)

    result = CrawlersResult.empty()
    result.poster = "https://example.test/poster.jpg"

    assert await _is_existing_poster_better_than_youma_crop(result, OtherInfo.empty()) is True
