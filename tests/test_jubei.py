"""jubei.jp 辅助检索与 Amazon 候选接入的离线测试。"""

import asyncio
import time
import urllib.parse

import pytest

import mdcx.core.amazon as amazon_module
import mdcx.core.jubei as jubei_module
from mdcx.config.manager import manager
from mdcx.core.amazon import _is_amazon_age_warning_page
from mdcx.core.jubei import JubeiSearchItem, longest_jubei_segment, reset_jubei_state, search_jubei
from mdcx.models.types import CrawlersResult

SAMPLE_SEARCH_HTML = """
<html><body>
<div>検索結果 … 12件</div>
<div class="item-row14">
    <div class="item-img"><br></div>
    <div class="item-detail">
        <h3><a class="title" rel="noopener nofollow" href="https://jubei.jp/dt/b0cn8nndz3/">エロめっちゃ可愛い三田真鈴 &amp; 初体験</a></h3>
        DVD<br>
        出演: 三田真鈴 / 鈴木一<br>
        エスワン ナンバーワンスタイル(S1)            (2023-12-12)<br>
    </div><!-- .item-detail -->
</div><!-- .item-row14 -->
<div class="item-row14">
    <div class="item-img"><br></div>
    <div class="item-detail">
        <h3><a class="title" rel="noopener nofollow" href="https://jubei.jp/dt/B0H6F6BY2R/">催眠アプリでおっぱい揉み放題</a></h3>
        Blu-ray<br>
        出演: 夢乃あいか<br>
        エスワン ナンバーワンスタイル(S1)            (2026-07-28)<br>
    </div><!-- .item-detail -->
</div><!-- .item-row14 -->
</body></html>
"""

EMPTY_SEARCH_HTML = """
<html><body>
<div>検索結果 … 0件</div>
</body></html>
"""


class _FakeResponse:
    def __init__(self, text: str):
        self.text = text
        self.encoding = None


class _FakeAsyncClient:
    def __init__(self, result):
        self.result = result
        self.calls: list[str] = []

    async def request(self, method: str, url: str, **kwargs):
        self.calls.append(url)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class _SlowFailClient(_FakeAsyncClient):
    async def request(self, method: str, url: str, **kwargs):
        self.calls.append(url)
        await asyncio.sleep(0.08)
        return None, "HTTP 403"


class _FakeLease:
    def __init__(self, client: _FakeAsyncClient):
        self.async_client = client

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _patch_jubei_client(monkeypatch: pytest.MonkeyPatch, result) -> _FakeAsyncClient:
    client = _FakeAsyncClient(result)
    monkeypatch.setattr(jubei_module.manager, "acquire_computed", lambda: _FakeLease(client))
    return client


@pytest.fixture(autouse=True)
def _reset_jubei():
    reset_jubei_state()
    yield
    reset_jubei_state()


# region jubei 搜索接口


@pytest.mark.asyncio
async def test_search_jubei_parses_items_and_request_params(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(jubei_module, "JUBEI_REQUEST_INTERVAL_SECONDS", 0.0)
    client = _patch_jubei_client(monkeypatch, (_FakeResponse(SAMPLE_SEARCH_HTML), ""))

    items = await search_jubei("  エロ   テスト ")

    assert items is not None and len(items) == 2
    assert len(client.calls) == 1
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(client.calls[0]).query)
    assert query["k"] == ["エロ テスト"]
    assert query["ci"] == ["5"]
    assert query["si"] == ["5"]
    assert query["p"] == ["1"]

    first = items[0]
    assert first.asin == "B0CN8NNDZ3"
    assert first.title == "エロめっちゃ可愛い三田真鈴 & 初体験"
    assert first.media == "DVD"
    assert first.actors == "三田真鈴 / 鈴木一"
    assert first.release == "2023-12-12"

    second = items[1]
    assert second.asin == "B0H6F6BY2R"
    assert second.media == "Blu-ray"
    assert second.actors == "夢乃あいか"


@pytest.mark.asyncio
async def test_search_jubei_zero_results_is_not_unavailable(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(jubei_module, "JUBEI_REQUEST_INTERVAL_SECONDS", 0.0)
    _patch_jubei_client(monkeypatch, (_FakeResponse(EMPTY_SEARCH_HTML), ""))

    items = await search_jubei("DASS-907")

    assert items == []
    assert jubei_module.is_jubei_available() is True


@pytest.mark.asyncio
async def test_search_jubei_empty_keyword_skips_request(monkeypatch: pytest.MonkeyPatch):
    client = _patch_jubei_client(monkeypatch, (_FakeResponse(SAMPLE_SEARCH_HTML), ""))

    assert await search_jubei("   ") is None
    assert client.calls == []


@pytest.mark.asyncio
async def test_search_jubei_enters_cooldown_after_request_failure(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(jubei_module, "JUBEI_REQUEST_INTERVAL_SECONDS", 0.0)
    client = _patch_jubei_client(monkeypatch, (None, "HTTP 403"))

    assert await search_jubei("SONE-001") is None
    assert jubei_module.is_jubei_available() is False

    # 冷却期间直接回退，不再向 jubei 发请求。
    assert await search_jubei("SSIS-999") is None
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_search_jubei_waiting_request_aborts_when_cooldown_starts(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(jubei_module, "JUBEI_REQUEST_INTERVAL_SECONDS", 5.0)
    client = _SlowFailClient((None, "HTTP 403"))
    monkeypatch.setattr(jubei_module.manager, "acquire_computed", lambda: _FakeLease(client))

    first = asyncio.create_task(search_jubei("SONE-001"))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(search_jubei("SSIS-999"))
    t0 = time.monotonic()

    assert await first is None
    assert await second is None
    assert time.monotonic() - t0 < 1.5
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_search_jubei_enters_cooldown_on_exception_or_abnormal_page(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(jubei_module, "JUBEI_REQUEST_INTERVAL_SECONDS", 0.0)
    _patch_jubei_client(monkeypatch, RuntimeError("boom"))
    assert await search_jubei("SONE-001") is None
    assert jubei_module.is_jubei_available() is False

    reset_jubei_state()
    _patch_jubei_client(monkeypatch, (_FakeResponse("<html>captcha</html>"), ""))
    assert await search_jubei("SONE-001") is None
    assert jubei_module.is_jubei_available() is False


def test_longest_jubei_segment_strips_masked_or_punctuated_titles():
    assert longest_jubei_segment("催●アプリでおっぱい揉み放題") == "アプリでおっぱい揉み放題"
    assert longest_jubei_segment("  A●B●CDEFGH  ") == "CDEFGH"
    assert longest_jubei_segment("普通的标题没有分隔") == ""
    assert longest_jubei_segment("短い") == ""
    assert longest_jubei_segment("") == ""


# endregion

# region Amazon 集成


def _make_result() -> CrawlersResult:
    result = CrawlersResult.empty()
    result.number = "ABC-123"
    result.mosaic = "有码"
    result.originaltitle_amazon = "テスト作品 出演者名"
    result.actor_amazon = ["出演者名"]
    result.actors = ["出演者名"]
    result.title = "テスト作品 出演者名"
    result.thumb = ""
    result.thumb_list = []
    result.poster = ""
    return result


def _detail_html(
    title: str = "テスト作品 出演者名 [DVD]",
    actor: str = "出演者名",
    image: str = "https://m.media-amazon.com/images/I/test.jpg",
    barcode: str = "4550566043356",
) -> str:
    return f"""<html><head><meta property="og:image" content="{image}"></head><body>
      <img id="landingImage" data-old-hires="{image}" />
      <span id="productTitle">{title}</span>
      <span class="author"><a href="#">{actor}</a></span>
      <div id="detailBullets_feature_div"><span>EAN: {barcode}</span></div>
    </body></html>"""


def _jubei_item() -> JubeiSearchItem:
    return JubeiSearchItem(
        asin="B012345678",
        title="テスト作品 出演者名 DVD",
        media="DVD",
        actors="出演者名",
        release="2024-01-01",
    )


async def _fake_hd_image_size(url: str, media_context=None) -> tuple[int, int]:
    return 1778, 2529


@pytest.mark.asyncio
async def test_get_big_pic_by_amazon_uses_jubei_number_query_first(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(manager.config, "amazon_jubei_search", True)
    monkeypatch.setattr(amazon_module, "_get_image_size", _fake_hd_image_size)
    search_calls: list[str] = []
    detail_calls: list[str] = []

    async def fake_search_jubei(keyword: str):
        search_calls.append(keyword)
        if keyword == "ABC-123":
            return [_jubei_item()]
        return []

    async def fake_get_amazon_data(url: str):
        detail_calls.append(url)
        return True, _detail_html()

    monkeypatch.setattr(amazon_module, "search_jubei", fake_search_jubei)
    monkeypatch.setattr(amazon_module, "get_amazon_data", fake_get_amazon_data)

    result = _make_result()
    hd_url = await amazon_module.get_big_pic_by_amazon(
        result,
        result.originaltitle_amazon,
        result.actor_amazon,
        "",
        result.originaltitle_amazon,
        "",
    )

    assert hd_url == "https://m.media-amazon.com/images/I/test.jpg"
    assert search_calls == ["ABC-123"]
    assert detail_calls == ["https://www.amazon.co.jp/dp/B012345678"]
    assert result.amazon_match_is_hard is True
    assert result.amazon_match_reason == "all_actors"
    assert result.amazon_match_url == hd_url


@pytest.mark.asyncio
async def test_get_big_pic_by_amazon_barcode_uses_jubei_first(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(manager.config, "amazon_jubei_search", True)
    monkeypatch.setattr(amazon_module, "_get_image_size", _fake_hd_image_size)

    async def fake_barcodes(*args, **kwargs):
        return ["4550566043356"]

    monkeypatch.setattr(amazon_module, "try_get_amazon_barcodes_from_covers", fake_barcodes)
    search_calls: list[str] = []
    detail_calls: list[str] = []

    async def fake_search_jubei(keyword: str):
        search_calls.append(keyword)
        if keyword == "4550566043356":
            return [_jubei_item()]
        return []

    async def fake_get_amazon_data(url: str):
        detail_calls.append(url)
        return True, _detail_html()

    monkeypatch.setattr(amazon_module, "search_jubei", fake_search_jubei)
    monkeypatch.setattr(amazon_module, "get_amazon_data", fake_get_amazon_data)

    result = _make_result()
    hd_url = await amazon_module.get_big_pic_by_amazon(
        result,
        result.originaltitle_amazon,
        result.actor_amazon,
        "",
        result.originaltitle_amazon,
        "",
    )

    assert hd_url == "https://m.media-amazon.com/images/I/test.jpg"
    assert search_calls == ["4550566043356"]
    assert detail_calls == ["https://www.amazon.co.jp/dp/B012345678"]
    assert result.amazon_match_is_hard is True
    assert result.amazon_match_reason == "barcode"
    assert result.amazon_match_url == hd_url


@pytest.mark.asyncio
async def test_get_big_pic_by_amazon_retries_black_curtain_on_age_warning(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(manager.config, "amazon_jubei_search", True)
    monkeypatch.setattr(amazon_module, "_get_image_size", _fake_hd_image_size)
    detail_calls: list[str] = []

    async def fake_search_jubei(keyword: str):
        return [_jubei_item()]

    async def fake_get_amazon_data(url: str):
        detail_calls.append(url)
        if "black-curtain" in url:
            return True, _detail_html()
        if "/dp/" in url:
            return True, "<html><body>警告:アダルトコンテンツ</body></html>"
        return False, ""

    monkeypatch.setattr(amazon_module, "search_jubei", fake_search_jubei)
    monkeypatch.setattr(amazon_module, "get_amazon_data", fake_get_amazon_data)

    result = _make_result()
    hd_url = await amazon_module.get_big_pic_by_amazon(
        result,
        result.originaltitle_amazon,
        result.actor_amazon,
        "",
        result.originaltitle_amazon,
        "",
    )

    assert hd_url == "https://m.media-amazon.com/images/I/test.jpg"
    assert detail_calls == [
        "https://www.amazon.co.jp/dp/B012345678",
        "https://www.amazon.co.jp/black-curtain/save-eligibility/black-curtain?returnUrl=/dp/B012345678&ref=nb_sb_noss",
    ]


@pytest.mark.asyncio
async def test_get_big_pic_by_amazon_skips_jubei_when_disabled(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(manager.config, "amazon_jubei_search", False)
    jubei_calls: list[str] = []

    async def fake_search_jubei(keyword: str):
        jubei_calls.append(keyword)
        return [_jubei_item()]

    async def fake_get_amazon_data(url: str):
        return False, ""

    monkeypatch.setattr(amazon_module, "search_jubei", fake_search_jubei)
    monkeypatch.setattr(amazon_module, "get_amazon_data", fake_get_amazon_data)

    result = _make_result()
    hd_url = await amazon_module.get_big_pic_by_amazon(
        result,
        result.originaltitle_amazon,
        result.actor_amazon,
        "",
        result.originaltitle_amazon,
        "",
    )

    assert hd_url == ""
    assert jubei_calls == []


@pytest.mark.parametrize(
    ("html_content", "expected"),
    [
        ("<html>警告:アダルトコンテンツ</html>", True),
        ("<html>警告：アダルトコンテンツ</html>", True),
        ('<html><div>アダルトコンテンツ</div><img id="landingImage"></html>', False),
        ("<html><div>アダルトコンテンツ</div><img id='landingImage'></html>", False),
        ("<html><div>通常の商品ページ</div></html>", False),
        ("", False),
    ],
)
def test_is_amazon_age_warning_page(html_content: str, expected: bool):
    assert _is_amazon_age_warning_page(html_content) is expected
