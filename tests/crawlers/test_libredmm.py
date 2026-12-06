import json

import pytest

from mdcx.config.enums import DownloadableFile, Website
from mdcx.config.manager import manager
from mdcx.crawlers.base import Context
from mdcx.crawlers.libredmm import (
    LibredmmCrawler,
    clean_text,
    codes_match,
    cover_stem,
    dedupe_urls,
    first_name,
    item_names,
    load_payload,
    normalize_code,
    parse_release,
    parse_runtime,
    parse_score,
    pick_digital_cid,
)
from mdcx.models.types import CrawlerInput

BASE_URL = "https://www.libredmm.com"
PAGE_URL = f"{BASE_URL}/movies/SONE-535"

SEARCH_PAYLOAD = {
    "kind": "code",
    "code": "SONE-535",
    "movie": {
        "code": "SONE-535",
        "base_code": "SONE-535",
        "maker": "エスワン ナンバーワンスタイル",
        "title": "押しに弱い空気読み就活生",
        "release_date": "2025-01-10",
        "thumb_url": "https://pics.dmm.co.jp/digital/video/sone00535/sone00535ps.jpg",
        "cover_url": "https://pics.dmm.co.jp/digital/video/sone00535/sone00535pl.jpg",
        "cover_kind": "jacket",
        "review": {"average": 4.32999992370605, "count": 12},
        "actresses": [{"id": 1, "name": "中森心々奈", "ruby": "なかもりここな", "image_url": ""}],
    },
    "movies": [],
    "actresses": [],
}

DETAIL_PAYLOAD = {
    "movie": {
        "code": "SONE-535",
        "base_code": "SONE-535",
        "work_anchor": "1234",
        "pseudo_code": "SONE-535~1234",
        "title": "押しに弱い空気読み就活生はセクハラも肉体関係もされるがまま",
        "release_date": "2025-01-10",
        "runtime_minutes": 123,
        "description": "2025年1月14日発売の商品です\n就活生はその後も先輩社員の性処理おもちゃとしての業務を日々過ごしていく。\n\n\n※特典映像は後日追加されます。",
        "cover": {
            "url": "https://pics.dmm.co.jp/digital/video/sone00535/sone00535pl.jpg",
            "thumb_url": "https://pics.dmm.co.jp/digital/video/sone00535/sone00535ps.jpg",
            "source": "large",
            "width": 800,
            "height": 538,
            "kind": "jacket",
        },
        "sample_images": [
            "https://pics.dmm.co.jp/digital/video/sone00535/sone00535jp-1.jpg",
            "https://pics.dmm.co.jp/digital/video/sone00535/sone00535jp-2.jpg",
            "https://pics.dmm.co.jp/digital/video/sone00535/sone00535jp-3.jpg",
        ],
        "sample_images_small": [],
        "review": {"average": 4.32999992370605, "count": 12},
        "actresses": [
            {"id": 1, "name": "中森心々奈", "ruby": "なかもりここな", "image_url": ""},
            {"id": 2, "name": "葵つかさ", "ruby": "あおいつかさ", "image_url": ""},
        ],
        "makers": [{"id": 3152, "name": "エスワン ナンバーワンスタイル"}],
        "labels": [{"id": 3474, "name": "S1 NO.1 STYLE"}],
        "series": [{"id": 99, "name": "就活生シリーズ"}],
        "directors": [{"id": 101, "name": "苺原"}],
        "genres": [
            {"id": 6533, "name": "ハイビジョン"},
            {"id": 4114, "name": "ドラマ"},
            {"id": 4114, "name": "ドラマ"},
        ],
        "products": [
            {
                "content_id": "9sone00535",
                "service": "mono",
                "floor": "dvd",
                "url": "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=9sone00535/",
                "preferred": False,
            },
            {
                "content_id": "sone00535",
                "service": "digital",
                "floor": "videoa",
                "url": "https://video.dmm.co.jp/av/content/?id=sone00535",
                "preferred": True,
            },
        ],
        "also_known_as": [],
        "also_on": [],
        "other_works": [],
    }
}


class FakeResponse:
    def __init__(self, url: str, status_code: int = 200, content_type: str = "video/mp4"):
        self.url = url
        self.status_code = status_code
        self.headers = {"Content-Type": content_type}


class FakeLibredmmClient:
    """按 URL 返回预置 JSON, 并记录请求顺序; trailer_status 用于模拟 cc3001 响应."""

    def __init__(
        self,
        search_payload: dict | None = SEARCH_PAYLOAD,
        detail_payload: dict | None = DETAIL_PAYLOAD,
        trailer_status: dict[str, int] | None = None,
    ):
        self.search_payload = search_payload
        self.detail_payload = detail_payload
        self.trailer_status = trailer_status or {}
        self.requests: list[str] = []

    async def get_text(self, url: str, **kwargs):
        self.requests.append(url)
        if "/api/v1/search" in url:
            if self.search_payload is None:
                return None, "HTTP 500"
            return json.dumps(self.search_payload, ensure_ascii=False), ""
        if "/api/v1/movies/" in url:
            if self.detail_payload is None:
                return None, "HTTP 500"
            return json.dumps(self.detail_payload, ensure_ascii=False), ""
        return None, "HTTP 404"

    async def request(self, method: str, url: str, **kwargs):
        self.requests.append(f"{method} {url}")
        suffix = next((name for name in self.trailer_status if name in url), "")
        status = self.trailer_status.get(suffix, 404)
        # 模拟 cc3001 的 HEAD 不友好: HEAD 405 时 Range GET 仍能拿到内容
        if status == 405 and method == "GET":
            status = 200
        if status == 403:
            return None, f"{method} {url} 失败: HTTP 403"
        return FakeResponse(url, status, "video/mp4"), ""


def make_input(number: str = "SONE-535", appoint_url: str = "") -> CrawlerInput:
    input_data = CrawlerInput.empty()
    input_data.number = number
    input_data.short_number = number
    input_data.appoint_url = appoint_url
    return input_data


@pytest.fixture
def allow_images(monkeypatch):
    """图片校验一律通过, 便于断言候选顺序."""

    async def fake_check(self, ctx, url):
        return url

    monkeypatch.setattr(LibredmmCrawler, "_check_image_url", fake_check)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("SONE-535", "SONE535"),
        ("sone_535", "SONE535"),
        ("SSIS-001-4K", "SSIS0014K"),
        ("", ""),
        (None, ""),
    ],
)
def test_normalize_code(raw, expected):
    assert normalize_code(raw) == expected


@pytest.mark.parametrize(
    ("input_number", "site_code", "expected"),
    [
        ("SONE-535", "SONE-535", True),
        ("sone_535", "SONE-535", True),
        ("SONE535", "SONE-535", True),
        # 中文字幕/破解版后缀可以接受
        ("SNOS-222-C", "SNOS-222", True),
        # 站点会把 -4K 归一成别的番号, 必须拒绝
        ("SSIS-001-4K", "SSIS-014", False),
        # 数字后缀不是同一部作品
        ("SSIS-0010", "SSIS-001", False),
        ("", "SONE-535", False),
        ("SONE-535", "", False),
    ],
)
def test_codes_match(input_number, site_code, expected):
    assert codes_match(input_number, site_code) == expected


def test_cover_stem_strips_pl_and_ps():
    assert cover_stem("https://a/xxxpl.jpg") == "https://a/xxx"
    assert cover_stem("https://a/xxxps.jpg") == "https://a/xxx"
    assert cover_stem("https://a/xxx.jpg") == ""
    assert cover_stem("") == ""


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2025-01-10", "2025-01-10"),
        ("2025/1/9", "2025-01-09"),
        ("2025-13-01", ""),
        ("", ""),
    ],
)
def test_parse_release(raw, expected):
    assert parse_release(raw) == expected


@pytest.mark.parametrize(("raw", "expected"), [(123, "123"), (0, ""), (-1, ""), (None, ""), ("abc", "")])
def test_parse_runtime(raw, expected):
    assert parse_runtime(raw) == expected


@pytest.mark.parametrize(
    ("review", "expected"),
    [
        ({"average": 4.32999992370605, "count": 12}, "4.33"),
        ({"average": 0, "count": 12}, ""),
        ({"average": 4.2, "count": 0}, ""),
        ({"average": None, "count": 3}, ""),
        (None, ""),
    ],
)
def test_parse_score(review, expected):
    assert parse_score(review) == expected


def test_clean_text_collapses_blank_lines():
    assert clean_text("\r\na\n\n\n\nb  \nc ") == "a\n\nb\nc"


def test_item_names_and_first_name():
    items = [{"name": " A "}, {"name": ""}, {"name": "A"}, {"name": "B"}]
    assert item_names(items) == ["A", "B"]
    assert first_name(items) == "A"
    assert first_name([]) == ""


@pytest.mark.parametrize(
    ("products", "expected"),
    [
        ([{"content_id": "sone00535", "service": "digital"}], "sone00535"),
        (
            [
                {"content_id": "9sone00535", "service": "mono", "preferred": True},
                {"content_id": "sone00535", "service": "digital", "preferred": False},
            ],
            "sone00535",
        ),
        ([{"content_id": "125umd1040", "service": "mono"}], ""),
        (None, ""),
    ],
)
def test_pick_digital_cid(products, expected):
    assert pick_digital_cid(products) == expected


def test_dedupe_urls():
    assert dedupe_urls([" a ", "a", "", None, "b"]) == ["a", "b"]


def test_load_payload_accepts_dict_and_text():
    assert load_payload({"a": 1}) == {"a": 1}
    assert load_payload('{"a": 1}') == {"a": 1}
    assert load_payload("not json") == {}
    assert load_payload("[1, 2]") == {}
    assert load_payload("") == {}


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (PAGE_URL, f"{BASE_URL}/api/v1/movies/SONE-535"),
        (f"{PAGE_URL}/", f"{BASE_URL}/api/v1/movies/SONE-535"),
        (f"{PAGE_URL}?from=list", f"{BASE_URL}/api/v1/movies/SONE-535"),
        (f"{BASE_URL}/api/v1/movies/SONE-535", f"{BASE_URL}/api/v1/movies/SONE-535"),
        ("https://libredmm.com/movies/SONE-535", f"{BASE_URL}/api/v1/movies/SONE-535"),
        (f"{BASE_URL}/search?q=SONE-535", ""),
        ("", ""),
    ],
)
def test_movie_api_url(url, expected):
    crawler = LibredmmCrawler(client=FakeLibredmmClient())
    assert crawler.movie_api_url(url) == expected


@pytest.mark.asyncio
async def test_run_searches_and_parses_detail(allow_images, monkeypatch):
    monkeypatch.setattr(
        manager.config,
        "download_files",
        [DownloadableFile.POSTER, DownloadableFile.THUMB, DownloadableFile.EXTRAFANART],
    )
    client = FakeLibredmmClient()
    crawler = LibredmmCrawler(client=client)

    response = await crawler.run(make_input("SONE-535"))

    assert response.debug_info.error is None
    data = response.data
    assert data is not None
    assert data.source == Website.LIBREDMM.value
    assert data.number == "SONE-535"
    assert data.title == "押しに弱い空気読み就活生はセクハラも肉体関係もされるがまま"
    assert data.originaltitle == data.title
    assert data.outline.startswith("2025年1月14日発売の商品です")
    assert data.outline.endswith("※特典映像は後日追加されます。")
    assert "\n\n\n" not in data.outline
    assert data.originalplot == data.outline
    assert data.actors == ["中森心々奈", "葵つかさ"]
    assert data.all_actors == ["中森心々奈", "葵つかさ"]
    assert data.directors == ["苺原"]
    assert data.tags == ["ハイビジョン", "ドラマ"]
    assert data.release == "2025-01-10"
    assert data.year == "2025"
    assert data.runtime == "123"
    assert data.score == "4.33"
    assert data.series == "就活生シリーズ"
    assert data.studio == "エスワン ナンバーワンスタイル"
    assert data.publisher == "S1 NO.1 STYLE"
    assert data.thumb == "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/sone00535/sone00535pl.jpg"
    assert data.poster == "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/sone00535/sone00535ps.jpg"
    assert data.image_download is False
    assert data.external_id == PAGE_URL
    assert response.debug_info.detail_urls == [PAGE_URL]
    # 搜索走接口, 详情自动改写为接口地址
    assert client.requests == [
        f"{BASE_URL}/api/v1/search?q=SONE-535",
        f"{BASE_URL}/api/v1/movies/SONE-535",
    ]


@pytest.mark.asyncio
async def test_run_matches_number_ignoring_separators(allow_images):
    search_payload = json.loads(json.dumps(SEARCH_PAYLOAD))
    search_payload["code"] = "SONE-535"
    search_payload["movie"]["code"] = "SONE-535"
    client = FakeLibredmmClient(search_payload=search_payload)
    crawler = LibredmmCrawler(client=client)

    response = await crawler.run(make_input("sone_535"))

    assert response.debug_info.error is None
    assert response.data is not None
    assert response.data.number == "SONE-535"


@pytest.mark.asyncio
async def test_run_rejects_site_normalized_other_code(allow_images):
    search_payload = {
        "kind": "code",
        "code": "SSIS-014",
        "movie": {"code": "SSIS-014", "title": "别的作品"},
        "movies": [],
    }
    client = FakeLibredmmClient(search_payload=search_payload)
    crawler = LibredmmCrawler(client=client)

    response = await crawler.run(make_input("SSIS-001-4K"))

    assert response.data is None
    assert "未匹配到番号" in str(response.debug_info.error)
    # 番号不符时不应请求详情
    assert all("/api/v1/movies/" not in url for url in client.requests)


@pytest.mark.asyncio
async def test_run_rejects_unarchived_number(allow_images):
    client = FakeLibredmmClient(search_payload={"kind": "code", "code": "FC2-1234567", "movies": [], "actresses": []})
    crawler = LibredmmCrawler(client=client)

    response = await crawler.run(make_input("FC2-1234567"))

    assert response.data is None
    assert "未匹配到番号" in str(response.debug_info.error)


@pytest.mark.asyncio
async def test_run_reports_search_network_error(allow_images):
    client = FakeLibredmmClient(search_payload=None)
    crawler = LibredmmCrawler(client=client)

    response = await crawler.run(make_input("SONE-535"))

    assert response.data is None
    assert "搜索页请求失败" in str(response.debug_info.error)


@pytest.mark.asyncio
async def test_run_uses_appoint_url_and_calls_api(allow_images):
    client = FakeLibredmmClient()
    crawler = LibredmmCrawler(client=client)

    response = await crawler.run(make_input("SONE-535", appoint_url=PAGE_URL))

    assert response.debug_info.error is None
    assert response.data is not None
    assert client.requests == [f"{BASE_URL}/api/v1/movies/SONE-535"]
    assert response.data.external_id == PAGE_URL


@pytest.mark.asyncio
async def test_run_reports_missing_movie_payload(allow_images):
    client = FakeLibredmmClient(detail_payload={"error": "not found"})
    crawler = LibredmmCrawler(client=client)

    response = await crawler.run(make_input("SONE-535"))

    assert response.data is None
    assert "未返回影片数据" in str(response.debug_info.error)


@pytest.mark.asyncio
async def test_run_falls_back_to_original_image_when_aws_missing(monkeypatch):
    async def reject_aws(self, ctx, url):
        return "" if "awsimgsrc.dmm.co.jp" in url else url

    monkeypatch.setattr(LibredmmCrawler, "_check_image_url", reject_aws)
    monkeypatch.setattr(manager.config, "download_files", [DownloadableFile.POSTER, DownloadableFile.THUMB])
    crawler = LibredmmCrawler(client=FakeLibredmmClient())

    response = await crawler.run(make_input("SONE-535"))

    assert response.data is not None
    assert response.data.thumb == "https://pics.dmm.co.jp/digital/video/sone00535/sone00535pl.jpg"
    assert response.data.poster == "https://pics.dmm.co.jp/digital/video/sone00535/sone00535ps.jpg"


@pytest.mark.asyncio
async def test_run_keeps_poster_empty_when_all_candidates_fail(monkeypatch):
    async def reject_poster(self, ctx, url):
        return "" if url.endswith("ps.jpg") else url

    monkeypatch.setattr(LibredmmCrawler, "_check_image_url", reject_poster)
    monkeypatch.setattr(manager.config, "download_files", [DownloadableFile.POSTER, DownloadableFile.THUMB])
    crawler = LibredmmCrawler(client=FakeLibredmmClient())

    response = await crawler.run(make_input("SONE-535"))

    assert response.data is not None
    assert response.data.poster == ""
    # 无竖版海报时保持裁剪模式
    assert response.data.image_download is False


@pytest.mark.asyncio
async def test_extrafanart_falls_back_to_original_when_aws_sample_missing(monkeypatch):
    async def reject_aws(self, ctx, url):
        return "" if "awsimgsrc.dmm.co.jp" in url else url

    monkeypatch.setattr(LibredmmCrawler, "_check_image_url", reject_aws)
    monkeypatch.setattr(
        manager.config,
        "download_files",
        [DownloadableFile.POSTER, DownloadableFile.THUMB, DownloadableFile.EXTRAFANART],
    )
    crawler = LibredmmCrawler(client=FakeLibredmmClient())

    response = await crawler.run(make_input("SONE-535"))

    assert response.data is not None
    # 抽检未全通过时逐张回退原图, 不会因为有 AWS 候选就整批丢失
    assert response.data.extrafanart == [
        "https://pics.dmm.co.jp/digital/video/sone00535/sone00535jp-1.jpg",
        "https://pics.dmm.co.jp/digital/video/sone00535/sone00535jp-2.jpg",
        "https://pics.dmm.co.jp/digital/video/sone00535/sone00535jp-3.jpg",
    ]


@pytest.mark.asyncio
async def test_extrafanart_skipped_when_not_downloading(allow_images, monkeypatch):
    monkeypatch.setattr(manager.config, "download_files", [DownloadableFile.POSTER])
    crawler = LibredmmCrawler(client=FakeLibredmmClient())

    response = await crawler.run(make_input("SONE-535"))

    assert response.data is not None
    assert response.data.extrafanart == [
        "https://pics.dmm.co.jp/digital/video/sone00535/sone00535jp-1.jpg",
        "https://pics.dmm.co.jp/digital/video/sone00535/sone00535jp-2.jpg",
        "https://pics.dmm.co.jp/digital/video/sone00535/sone00535jp-3.jpg",
    ]


@pytest.mark.asyncio
async def test_trailer_picks_highest_available_quality(allow_images, monkeypatch):
    monkeypatch.setattr(
        manager.config,
        "download_files",
        [DownloadableFile.POSTER, DownloadableFile.TRAILER],
    )
    client = FakeLibredmmClient(trailer_status={"_4k_w": 403, "_hhb_w": 200})
    crawler = LibredmmCrawler(client=client)

    response = await crawler.run(make_input("SONE-535"))

    assert response.data is not None
    assert response.data.trailer == "https://cc3001.dmm.co.jp/litevideo/freepv/s/son/sone00535/sone00535_hhb_w.mp4"
    # 4K 档 403 不再复核 GET, 直接跳到下一档
    assert "HEAD https://cc3001.dmm.co.jp/litevideo/freepv/s/son/sone00535/sone00535_4k_w.mp4" in client.requests
    assert "GET https://cc3001.dmm.co.jp/litevideo/freepv/s/son/sone00535/sone00535_4k_w.mp4" not in client.requests


@pytest.mark.asyncio
async def test_trailer_retries_with_range_get_when_head_not_supported(allow_images, monkeypatch):
    monkeypatch.setattr(
        manager.config,
        "download_files",
        [DownloadableFile.POSTER, DownloadableFile.TRAILER],
    )
    client = FakeLibredmmClient(trailer_status={"_4k_w": 405, "_hhb_w": 405})
    crawler = LibredmmCrawler(client=client)

    response = await crawler.run(make_input("SONE-535"))

    assert response.data is not None
    # HEAD 405 会用 Range GET 复核, 复核成功即采用
    assert response.data.trailer == "https://cc3001.dmm.co.jp/litevideo/freepv/s/son/sone00535/sone00535_4k_w.mp4"
    assert "GET https://cc3001.dmm.co.jp/litevideo/freepv/s/son/sone00535/sone00535_4k_w.mp4" in client.requests


@pytest.mark.asyncio
async def test_trailer_skipped_without_digital_product(allow_images, monkeypatch):
    payload = json.loads(json.dumps(DETAIL_PAYLOAD))
    payload["movie"]["products"] = [{"content_id": "125umd1040", "service": "mono", "preferred": True}]
    monkeypatch.setattr(manager.config, "download_files", [DownloadableFile.POSTER, DownloadableFile.TRAILER])
    client = FakeLibredmmClient(detail_payload=payload)
    crawler = LibredmmCrawler(client=client)

    response = await crawler.run(make_input("SONE-535"))

    assert response.data is not None
    assert response.data.trailer == ""
    assert all("cc3001" not in url for url in client.requests)


@pytest.mark.asyncio
async def test_trailer_not_probed_when_download_disabled(allow_images):
    crawler = LibredmmCrawler(client=FakeLibredmmClient())

    response = await crawler.run(make_input("SONE-535"))

    assert response.data is not None
    assert response.data.trailer == ""


@pytest.mark.asyncio
async def test_parse_detail_page_raises_on_broken_payload():
    from parsel import Selector

    crawler = LibredmmCrawler(client=FakeLibredmmClient())
    ctx = Context(input=CrawlerInput.empty())

    with pytest.raises(Exception, match="未返回影片数据"):
        await crawler._parse_detail_page(ctx, Selector(text='{"movie": {}}'), PAGE_URL)


@pytest.mark.asyncio
async def test_run_matches_code_from_candidate_list(allow_images):
    search_payload = {
        "kind": "prefix",
        "movies": [{"code": "SSIS-013"}, {"code": "SSIS-014"}],
        "actresses": [],
    }
    client = FakeLibredmmClient(search_payload=search_payload)
    crawler = LibredmmCrawler(client=client)

    response = await crawler.run(make_input("SSIS-014"))

    assert response.debug_info.error is None
    assert response.data is not None
    assert client.requests[-1] == f"{BASE_URL}/api/v1/movies/SSIS-014"
