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
    # 明显横版(airav 800x537、16:9、3:2): 回退裁剪
    assert _is_portrait_poster((800, 537)) is False
    assert _is_portrait_poster((800, 450)) is False
    assert _is_portrait_poster((1200, 800)) is False
    # 方图、近方形、4:3、竖版: 保持原有直下策略
    assert _is_portrait_poster((1000, 1000)) is True
    assert _is_portrait_poster((1080, 1080)) is True
    assert _is_portrait_poster((1000, 950)) is True
    assert _is_portrait_poster((1200, 900)) is True
    assert _is_portrait_poster((1200, 1800)) is True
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
    """横版封面即使面积更大, 也不能作为「允许直下」的依据."""

    async def fake_get_image_size(url, media_context=None):
        return 800, 537

    async def fake_crop_size(path):
        return 379, 537

    monkeypatch.setattr("mdcx.core.web._get_image_size", fake_get_image_size)
    monkeypatch.setattr("mdcx.core.web._get_thumb_right_crop_size_from_path", fake_crop_size)

    result = CrawlersResult.empty()
    result.poster = "https://airav.io/storage/cover/big/188555.jpg"

    assert await _is_existing_poster_better_than_youma_crop(result, OtherInfo.empty(), require_portrait=True) is False


@pytest.mark.asyncio
async def test_amazon_skip_judgement_keeps_original_area_rule(monkeypatch: pytest.MonkeyPatch):
    """是否再搜 Amazon 高清图仍按面积判断, 不因构图新增网络请求."""

    async def fake_get_image_size(url, media_context=None):
        return 800, 537

    async def fake_crop_size(path):
        return 379, 537

    monkeypatch.setattr("mdcx.core.web._get_image_size", fake_get_image_size)
    monkeypatch.setattr("mdcx.core.web._get_thumb_right_crop_size_from_path", fake_crop_size)

    result = CrawlersResult.empty()
    result.poster = "https://airav.io/storage/cover/big/188555.jpg"

    assert await _is_existing_poster_better_than_youma_crop(result, OtherInfo.empty()) is True


def test_select_best_candidate_without_crop_source_keeps_landscape():
    """没有可裁剪源图(未下载剧照)时保持直下, 不能因为构图判断让海报直接失败."""
    candidates = [PosterCandidate("airav", "https://example.test/a.jpg", False, (800, 537))]
    best = _select_best_poster_candidate(candidates, crop_size=(0, 0))
    assert best is not None
    assert best.url == "https://example.test/a.jpg"


@pytest.mark.asyncio
async def test_landscape_poster_without_thumb_keeps_direct_download(monkeypatch: pytest.MonkeyPatch):
    """无 thumb 可裁剪时, 横版封面仍允许直下, 避免「海报下载失败」."""

    async def fake_get_image_size(url, media_context=None):
        return 800, 537

    async def fake_crop_size(path):
        return 0, 0

    monkeypatch.setattr("mdcx.core.web._get_image_size", fake_get_image_size)
    monkeypatch.setattr("mdcx.core.web._get_thumb_right_crop_size_from_path", fake_crop_size)

    result = CrawlersResult.empty()
    result.poster = "https://airav.io/storage/cover/big/188555.jpg"

    assert await _is_existing_poster_better_than_youma_crop(result, OtherInfo.empty(), require_portrait=True) is True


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

    assert await _is_existing_poster_better_than_youma_crop(result, OtherInfo.empty(), require_portrait=True) is True


@pytest.mark.asyncio
async def test_square_poster_keeps_direct_download(monkeypatch: pytest.MonkeyPatch):
    """方形封面(1:1)不能被改动: 仍按原有面积规则判为可直下."""

    async def fake_get_image_size(url, media_context=None):
        return 1000, 1000

    async def fake_crop_size(path):
        return 379, 537

    monkeypatch.setattr("mdcx.core.web._get_image_size", fake_get_image_size)
    monkeypatch.setattr("mdcx.core.web._get_thumb_right_crop_size_from_path", fake_crop_size)

    result = CrawlersResult.empty()
    result.poster = "https://example.test/square.jpg"

    assert await _is_existing_poster_better_than_youma_crop(result, OtherInfo.empty(), require_portrait=True) is True


@pytest.mark.asyncio
async def test_four_three_poster_keeps_direct_download(monkeypatch: pytest.MonkeyPatch):
    """4:3 封面同样保持原策略, 只有比 4:3 更宽的明显横版才裁剪."""

    async def fake_get_image_size(url, media_context=None):
        return 1200, 900

    async def fake_crop_size(path):
        return 379, 537

    monkeypatch.setattr("mdcx.core.web._get_image_size", fake_get_image_size)
    monkeypatch.setattr("mdcx.core.web._get_thumb_right_crop_size_from_path", fake_crop_size)

    result = CrawlersResult.empty()
    result.poster = "https://example.test/4x3.jpg"

    assert await _is_existing_poster_better_than_youma_crop(result, OtherInfo.empty(), require_portrait=True) is True
