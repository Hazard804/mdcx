import json

import pytest
from parsel import Selector

from mdcx.config.enums import DownloadableFile, Website
from mdcx.config.manager import manager
from mdcx.crawlers.avwikidb import (
    AvwikidbCrawler,
    clean_text,
    cover_to_poster_url,
    extract_image_urls,
    extract_names,
    find_matching_movie,
    match_movie_number,
    movie_slug,
    normalize_code,
    normalize_image_source_url,
    parse_json_ld_movie,
    parse_release,
    parse_runtime,
    parse_score,
)
from mdcx.models.types import CrawlerInput

BASE_URL = "https://avwikidb.com"
SEARCH_URL = f"{BASE_URL}/search?q=261ARA-174"
WORK_URL = f"{BASE_URL}/work/261ARA-174/"

MGS_MOVIE = {
    "id": 568893,
    "source": "mgs",
    "floor": "mgs",
    "adultVideoId": "ARA-174",
    "adultVideoAlias": "261ARA-174",
    "fanzaContentId": None,
    "fc2ppv": None,
    "mgsProductCode": "261ARA-174",
    "fanzaMonoId": None,
    "durationMin": 63,
    "title": "テスト作品",
    "mgsTitle": None,
    "actorUnknown": True,
    "imageCount": 3,
    "dateOfPublication": "2017-03-07T00:00:00.000Z",
    "sampleVideoCid": None,
    "sampleVideoAvailable": None,
    "sampleVideoBestUrl": None,
    "summary": "テスト简介\n\n\n第二段",
    "notes": None,
    "reviewAverage": None,
    "reviewCount": 0,
    "actor": [{"actor": {"name": "美月レイア", "alias": [{"name": "美月恋"}]}}],
    "histrion": [],
    "director": [{"director": {"name": "テスト監督"}}],
    "maker": [{"maker": {"name": "ARA"}}],
    "label": [],
    "series": [{"series": {"name": "募集ちゃん"}}],
    "genre": [
        {"genre": {"name": "素人"}},
        {"genre": {"name": "痴女"}},
        {"genre": {"name": "素人"}},
    ],
    "mgsImageUrl": "/mgsimg/images/ara/261ara/174/pb_e_261ara-174.jpg",
    "mgsSampleImages": [
        "/mgsimg/images/ara/261ara/174/cap_e_1_261ara-174.jpg",
        "/mgsimg/images/ara/261ara/174/cap_e_2_261ara-174.jpg",
    ],
}

MGS_LD = {
    "@context": "https://schema.org",
    "@type": "Movie",
    "name": "261ARA-174 テスト作品",
    "image": [
        "/mgsimg/images/ara/261ara/174/pb_e_261ara-174.jpg",
        "/mgsimg/images/ara/261ara/174/cap_e_1_261ara-174.jpg",
        "/mgsimg/images/ara/261ara/174/cap_e_2_261ara-174.jpg",
    ],
}

FANZA_MOVIE = {
    "id": 488633,
    "source": "fanza",
    "floor": "videoa",
    "adultVideoId": "SONE-535",
    "adultVideoAlias": None,
    "fanzaContentId": "sone00535",
    "fc2ppv": None,
    "mgsProductCode": None,
    "fanzaMonoId": "sone535",
    "durationMin": 123,
    "title": "テスト FANZA 作品",
    "mgsTitle": None,
    "actorUnknown": False,
    "imageCount": 3,
    "dateOfPublication": "2025-01-10T01:00:42.000Z",
    "sampleVideoCid": "sone00535",
    "sampleVideoAvailable": True,
    "sampleVideoBestUrl": "https://tencc3001.dmm.co.jp/pv/token/sone00535hhb.mp4",
    "summary": "FANZA 简介",
    "notes": None,
    "reviewAverage": 4.32999992370605,
    "reviewCount": 12,
    "actor": [{"actor": {"name": "佐藤愛瑠"}}],
    "histrion": [],
    "director": [{"director": {"name": "麒麟"}}],
    "maker": [{"maker": {"name": "エスワン ナンバーワンスタイル"}}],
    "label": [{"label": {"name": "S1 NO.1 STYLE"}}],
    "series": [],
    "genre": [{"genre": {"name": "OL"}}, {"genre": {"name": "単体作品"}}],
    "mgsImageUrl": None,
    "mgsSampleImages": [],
}

FANZA_LD = {
    "@context": "https://schema.org",
    "@type": "Movie",
    "name": "SONE-535 テスト FANZA 作品",
    "image": [
        "https://pics.dmm.co.jp/digital/video/sone00535/sone00535pl.jpg",
        "https://pics.dmm.co.jp/digital/video/sone00535/sone00535jp-1.jpg",
        "https://pics.dmm.co.jp/digital/video/sone00535/sone00535jp-2.jpg",
        "https://pics.dmm.co.jp/digital/video/sone00535/sone00535jp-3.jpg",
    ],
}


def detail_html(
    movie: dict,
    ld_movie: dict | None,
    *,
    slug: str,
    extra_page_props: dict | None = None,
) -> str:
    page_props = {"movie": movie, **(extra_page_props or {})}
    payload = {
        "page": "/work/[slug]",
        "query": {"slug": slug},
        "props": {"pageProps": page_props},
    }
    ld_script = (
        f'<script type="application/ld+json">{json.dumps(ld_movie, ensure_ascii=False)}</script>'
        if ld_movie is not None
        else ""
    )
    return (
        f"<html><head>{ld_script}</head><body>"
        f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(payload, ensure_ascii=False)}</script>'
        "</body></html>"
    )


def search_list_html(movies: list[dict], slug: str = "SONE") -> str:
    payload = {
        "page": "/work/[slug]",
        "query": {"slug": slug},
        "props": {"pageProps": {"movies": movies}},
    }
    return (
        "<html><body>"
        f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(payload, ensure_ascii=False)}</script>'
        "</body></html>"
    )


class FakeResponse:
    def __init__(self, url: str, status_code: int = 200, content_type: str = "video/mp4"):
        self.url = url
        self.status_code = status_code
        self.headers = {"Content-Type": content_type}


class FakeAvwikidbClient:
    """按 URL 返回预置页面/响应, 记录请求顺序."""

    def __init__(
        self,
        pages: dict[str, str | None] | None = None,
        trailer_status: dict[str, int] | None = None,
    ):
        self.pages = pages or {}
        self.trailer_status = trailer_status or {}
        self.requests: list[str] = []

    async def get_text(self, url: str, **kwargs):
        self.requests.append(url)
        if url not in self.pages:
            return None, "HTTP 404"
        page = self.pages[url]
        if page is None:
            return None, "HTTP 500"
        return page, ""

    async def request(self, method: str, url: str, **kwargs):
        self.requests.append(f"{method} {url}")
        suffix = next((name for name in self.trailer_status if name in url), "")
        status = self.trailer_status.get(suffix, 404)
        if status == 405 and method == "GET":
            status = 200
        if status == 403:
            return None, f"{method} {url} 失败: HTTP 403"
        return FakeResponse(url, status, "video/mp4"), ""


def make_input(number: str = "261ARA-174", appoint_url: str = "") -> CrawlerInput:
    input_data = CrawlerInput.empty()
    input_data.number = number
    input_data.short_number = number
    input_data.appoint_url = appoint_url
    return input_data


@pytest.fixture
def allow_images(monkeypatch):
    async def fake_check(self, ctx, url):
        return url

    monkeypatch.setattr(AvwikidbCrawler, "_check_image_url", fake_check)


def test_normalize_code_and_match_movie_number():
    assert normalize_code("261ara_174") == "261ARA174"
    assert match_movie_number("261ARA-174", MGS_MOVIE)
    assert match_movie_number("ARA-174", MGS_MOVIE)
    assert match_movie_number("ara174", MGS_MOVIE)
    assert match_movie_number("SONE-535", FANZA_MOVIE)
    assert not match_movie_number("SSIS-014", FANZA_MOVIE)
    assert not match_movie_number("SONE-5350", FANZA_MOVIE)
    assert not match_movie_number("", MGS_MOVIE)


def test_find_matching_movie_prefers_exact_then_ignores_separators():
    movies = [
        {"adultVideoId": "SONE-5350"},
        {"adultVideoId": "SONE-535"},
        {"adultVideoId": "SONE535"},
    ]
    assert find_matching_movie("SONE-535", movies)["adultVideoId"] == "SONE-535"

    movies = [{"adultVideoId": "SONE-5350"}, {"adultVideoId": "SONE-535"}]
    assert find_matching_movie("SONE535", movies)["adultVideoId"] == "SONE-535"
    assert find_matching_movie("ABC-123", movies) is None
    assert find_matching_movie("SONE-535", None) is None


def test_movie_slug_prefers_alias_for_mgs():
    assert movie_slug(MGS_MOVIE) == "261ARA-174"
    assert movie_slug(FANZA_MOVIE) == "SONE-535"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2025-01-10T01:00:42.000Z", "2025-01-10"),
        ("2017/3/7", "2017-03-07"),
        ("2025-13-01", ""),
        ("", ""),
    ],
)
def test_parse_release(raw: str, expected: str):
    assert parse_release(raw) == expected


@pytest.mark.parametrize(("raw", "expected"), [(123, "123"), ("63", "63"), (0, ""), (-1, ""), (None, "")])
def test_parse_runtime(raw, expected):
    assert parse_runtime(raw) == expected


@pytest.mark.parametrize(
    ("average", "count", "expected"),
    [(4.32999992370605, 12, "4.33"), (0, 12, ""), (4.2, 0, ""), (None, 3, ""), (6, 1, "")],
)
def test_parse_score(average, count, expected):
    movie = {"reviewAverage": average, "reviewCount": count}
    assert parse_score(movie) == expected


def test_clean_text_collapses_blank_lines():
    assert clean_text("\r\nA\n\n\n\nB  \nC ") == "A\n\nB\nC"


def test_extract_names_supports_nested_and_flat_entries():
    items = [
        {"actor": {"name": " 演员A "}},
        {"actor": {"name": ""}},
        {"name": "演员B"},
        "演员A",
        None,
    ]
    assert extract_names(items, "actor") == ["演员A", "演员B"]


def test_json_ld_and_image_urls():
    html = Selector(text=detail_html(MGS_MOVIE, MGS_LD, slug="261ARA-174"))
    assert parse_json_ld_movie(html)["name"] == "261ARA-174 テスト作品"

    images = extract_image_urls(html, MGS_MOVIE, BASE_URL)
    assert images == [
        "https://image.mgstage.com/images/ara/261ara/174/pb_e_261ara-174.jpg",
        "https://image.mgstage.com/images/ara/261ara/174/cap_e_1_261ara-174.jpg",
        "https://image.mgstage.com/images/ara/261ara/174/cap_e_2_261ara-174.jpg",
    ]


def test_image_url_fallbacks_and_poster_derivation():
    html = Selector(text='<html><head><meta property="og:image" content="/cover.jpg"></head></html>')
    assert extract_image_urls(html, {}, BASE_URL) == ["https://avwikidb.com/cover.jpg"]

    html = Selector(text="<html><body></body></html>")
    assert extract_image_urls(html, MGS_MOVIE, BASE_URL) == [
        "https://image.mgstage.com/images/ara/261ara/174/pb_e_261ara-174.jpg",
        "https://image.mgstage.com/images/ara/261ara/174/cap_e_1_261ara-174.jpg",
        "https://image.mgstage.com/images/ara/261ara/174/cap_e_2_261ara-174.jpg",
    ]

    assert normalize_image_source_url("/mgsimg/images/a.jpg", BASE_URL) == "https://image.mgstage.com/images/a.jpg"
    assert (
        normalize_image_source_url("https://avwikidb.com/mgsimg/images/a.jpg", BASE_URL)
        == "https://image.mgstage.com/images/a.jpg"
    )
    assert normalize_image_source_url("/relative/a.jpg", BASE_URL) == "https://avwikidb.com/relative/a.jpg"
    assert cover_to_poster_url("https://pics.dmm.co.jp/digital/video/sone00535/sone00535pl.jpg") == (
        "https://pics.dmm.co.jp/digital/video/sone00535/sone00535ps.jpg"
    )
    assert cover_to_poster_url("https://pics.dmm.co.jp/digital/amateur/smuk363/smuk363jp.jpg") == ""


@pytest.mark.asyncio
async def test_run_mgs_reuses_search_detail_and_maps_fields(allow_images, monkeypatch):
    monkeypatch.setattr(
        manager.config,
        "download_files",
        [DownloadableFile.POSTER, DownloadableFile.THUMB, DownloadableFile.EXTRAFANART],
    )
    html = detail_html(MGS_MOVIE, MGS_LD, slug="261ARA-174")
    client = FakeAvwikidbClient({SEARCH_URL: html})
    crawler = AvwikidbCrawler(client=client)

    response = await crawler.run(make_input("261ARA-174"))

    assert response.debug_info.error is None
    data = response.data
    assert data is not None
    assert data.source == Website.AVWIKIDB.value
    assert data.number == "261ARA-174"
    assert data.title == "テスト作品"
    assert data.originaltitle == "テスト作品"
    assert data.outline == "テスト简介\n\n第二段"
    assert data.originalplot == data.outline
    assert data.actors == ["美月レイア"]
    assert data.all_actors == ["美月レイア"]
    assert data.directors == ["テスト監督"]
    assert data.tags == ["素人", "痴女"]
    assert data.release == "2017-03-07"
    assert data.year == "2017"
    assert data.runtime == "63"
    assert data.score == ""
    assert data.series == "募集ちゃん"
    assert data.studio == "ARA"
    assert data.publisher == "ARA"
    assert data.thumb == "https://image.mgstage.com/images/ara/261ara/174/pb_e_261ara-174.jpg"
    assert data.poster == ""
    assert data.extrafanart == [
        "https://image.mgstage.com/images/ara/261ara/174/cap_e_1_261ara-174.jpg",
        "https://image.mgstage.com/images/ara/261ara/174/cap_e_2_261ara-174.jpg",
    ]
    assert data.image_download is False
    assert data.external_id == WORK_URL
    assert response.debug_info.detail_urls == [WORK_URL]
    # 搜索页即详情页时复用页面, 不再重复请求
    assert client.requests == [SEARCH_URL]


@pytest.mark.asyncio
async def test_run_fanza_upgrades_dmm_images_with_project_rules(allow_images, monkeypatch):
    monkeypatch.setattr(
        manager.config,
        "download_files",
        [DownloadableFile.POSTER, DownloadableFile.THUMB, DownloadableFile.EXTRAFANART],
    )
    html = detail_html(FANZA_MOVIE, FANZA_LD, slug="SONE-535")
    client = FakeAvwikidbClient({f"{BASE_URL}/search?q=SONE-535": html})
    crawler = AvwikidbCrawler(client=client)

    response = await crawler.run(make_input("SONE-535"))

    assert response.debug_info.error is None
    data = response.data
    assert data is not None
    assert data.actors == ["佐藤愛瑠"]
    assert data.directors == ["麒麟"]
    assert data.tags == ["OL", "単体作品"]
    assert data.release == "2025-01-10"
    assert data.runtime == "123"
    assert data.score == "4.33"
    assert data.studio == "エスワン ナンバーワンスタイル"
    assert data.publisher == "S1 NO.1 STYLE"
    assert data.thumb == "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/sone00535/sone00535pl.jpg"
    assert data.poster == "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/sone00535/sone00535ps.jpg"
    assert data.extrafanart == [
        "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/sone00535/sone00535jp-1.jpg",
        "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/sone00535/sone00535jp-2.jpg",
        "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/sone00535/sone00535jp-3.jpg",
    ]
    assert data.image_download is False
    assert client.requests == [f"{BASE_URL}/search?q=SONE-535"]


@pytest.mark.asyncio
async def test_run_falls_back_to_original_dmm_image_when_aws_missing(monkeypatch):
    async def reject_aws(self, ctx, url):
        return "" if "awsimgsrc.dmm.co.jp" in url else url

    monkeypatch.setattr(AvwikidbCrawler, "_check_image_url", reject_aws)
    monkeypatch.setattr(manager.config, "download_files", [DownloadableFile.POSTER, DownloadableFile.THUMB])
    html = detail_html(FANZA_MOVIE, FANZA_LD, slug="SONE-535")
    client = FakeAvwikidbClient({f"{BASE_URL}/search?q=SONE-535": html})
    crawler = AvwikidbCrawler(client=client)

    response = await crawler.run(make_input("SONE-535"))

    assert response.data is not None
    assert response.data.thumb == "https://pics.dmm.co.jp/digital/video/sone00535/sone00535pl.jpg"
    assert response.data.poster == "https://pics.dmm.co.jp/digital/video/sone00535/sone00535ps.jpg"


@pytest.mark.asyncio
async def test_run_matches_candidate_from_search_list_and_fetches_detail(allow_images, monkeypatch):
    monkeypatch.setattr(manager.config, "download_files", [DownloadableFile.POSTER, DownloadableFile.THUMB])
    list_html = search_list_html(
        [
            {"adultVideoId": "SONE-534", "fanzaContentId": "sone00534"},
            {"adultVideoId": "SONE-535", "fanzaContentId": "sone00535"},
        ]
    )
    detail = detail_html(FANZA_MOVIE, FANZA_LD, slug="SONE-535")
    search_url = f"{BASE_URL}/search?q=SONE-535"
    client = FakeAvwikidbClient({search_url: list_html, f"{BASE_URL}/work/SONE-535/": detail})
    crawler = AvwikidbCrawler(client=client)

    response = await crawler.run(make_input("SONE-535"))

    assert response.debug_info.error is None
    assert response.data is not None
    assert response.data.number == "SONE-535"
    assert client.requests == [search_url, f"{BASE_URL}/work/SONE-535/"]


@pytest.mark.asyncio
async def test_run_rejects_mismatched_number_in_detail_page(allow_images):
    wrong_movie = {
        **FANZA_MOVIE,
        "adultVideoId": "SONE-999",
        "fanzaContentId": "sone00999",
        "fanzaMonoId": "sone999",
        "title": "别的作品",
    }
    html = detail_html(wrong_movie, FANZA_LD, slug="SONE-999")
    client = FakeAvwikidbClient({f"{BASE_URL}/search?q=SONE-535": html})
    crawler = AvwikidbCrawler(client=client)

    response = await crawler.run(make_input("SONE-535"))

    assert response.data is None
    assert "未匹配到番号" in str(response.debug_info.error)
    assert client.requests == [f"{BASE_URL}/search?q=SONE-535"]


@pytest.mark.asyncio
async def test_run_rejects_unarchived_number(allow_images):
    html = '<html><body><script id="__NEXT_DATA__" type="application/json">{"props":{"pageProps":{"movies":[]}}}</script></body></html>'
    client = FakeAvwikidbClient({f"{BASE_URL}/search?q=NONE-001": html})
    crawler = AvwikidbCrawler(client=client)

    response = await crawler.run(make_input("NONE-001"))

    assert response.data is None
    assert "未匹配到番号" in str(response.debug_info.error)


@pytest.mark.asyncio
async def test_run_trailer_uses_sample_url_then_dmm_freepv_fallback(allow_images, monkeypatch):
    monkeypatch.setattr(manager.config, "download_files", [DownloadableFile.POSTER, DownloadableFile.TRAILER])
    html = detail_html(FANZA_MOVIE, FANZA_LD, slug="SONE-535")
    search_url = f"{BASE_URL}/search?q=SONE-535"
    client = FakeAvwikidbClient(
        {search_url: html},
        trailer_status={"tencc3001": 404, "_4k_w": 403, "_hhb_w": 200},
    )
    crawler = AvwikidbCrawler(client=client)

    response = await crawler.run(make_input("SONE-535"))

    assert response.data is not None
    assert response.data.trailer == "https://cc3001.dmm.co.jp/litevideo/freepv/s/son/sone00535/sone00535_hhb_w.mp4"
    assert "HEAD https://tencc3001.dmm.co.jp/pv/token/sone00535hhb.mp4" in client.requests
    assert "HEAD https://cc3001.dmm.co.jp/litevideo/freepv/s/son/sone00535/sone00535_4k_w.mp4" in client.requests
    assert "GET https://cc3001.dmm.co.jp/litevideo/freepv/s/son/sone00535/sone00535_4k_w.mp4" not in client.requests


@pytest.mark.asyncio
async def test_run_trailer_retries_with_range_get_when_head_not_supported(allow_images, monkeypatch):
    monkeypatch.setattr(manager.config, "download_files", [DownloadableFile.POSTER, DownloadableFile.TRAILER])
    html = detail_html(FANZA_MOVIE, FANZA_LD, slug="SONE-535")
    client = FakeAvwikidbClient(
        {f"{BASE_URL}/search?q=SONE-535": html},
        trailer_status={"tencc3001": 405},
    )
    crawler = AvwikidbCrawler(client=client)

    response = await crawler.run(make_input("SONE-535"))

    assert response.data is not None
    assert response.data.trailer == "https://tencc3001.dmm.co.jp/pv/token/sone00535hhb.mp4"
    assert "HEAD https://tencc3001.dmm.co.jp/pv/token/sone00535hhb.mp4" in client.requests
    assert "GET https://tencc3001.dmm.co.jp/pv/token/sone00535hhb.mp4" in client.requests


@pytest.mark.asyncio
async def test_run_trailer_not_probed_when_download_disabled(allow_images, monkeypatch):
    monkeypatch.setattr(manager.config, "download_files", [DownloadableFile.POSTER, DownloadableFile.THUMB])
    html = detail_html(FANZA_MOVIE, FANZA_LD, slug="SONE-535")
    client = FakeAvwikidbClient({f"{BASE_URL}/search?q=SONE-535": html})
    crawler = AvwikidbCrawler(client=client)

    response = await crawler.run(make_input("SONE-535"))

    assert response.data is not None
    assert response.data.trailer == ""
    assert all("cc3001" not in request and "tencc" not in request for request in client.requests)


@pytest.mark.asyncio
async def test_run_uses_appoint_url(allow_images, monkeypatch):
    monkeypatch.setattr(manager.config, "download_files", [DownloadableFile.POSTER, DownloadableFile.THUMB])
    detail = detail_html(MGS_MOVIE, MGS_LD, slug="261ARA-174")
    client = FakeAvwikidbClient({WORK_URL: detail})
    crawler = AvwikidbCrawler(client=client)

    response = await crawler.run(make_input("261ARA-174", appoint_url=WORK_URL))

    assert response.debug_info.error is None
    assert response.data is not None
    assert client.requests == [WORK_URL]


@pytest.mark.asyncio
async def test_parse_detail_page_raises_on_missing_movie():
    crawler = AvwikidbCrawler(client=FakeAvwikidbClient())
    ctx = crawler.new_context(CrawlerInput.empty())
    html = Selector(text='<html><body><script id="__NEXT_DATA__" type="application/json">{}</script></body></html>')

    with pytest.raises(Exception, match="未返回影片数据"):
        await crawler._parse_detail_page(ctx, html, WORK_URL)


@pytest.mark.asyncio
async def test_parse_detail_page_detects_cloudflare_challenge():
    crawler = AvwikidbCrawler(client=FakeAvwikidbClient())
    ctx = crawler.new_context(CrawlerInput.empty())
    html = Selector(text="<html><head><title>Just a moment...</title></head></html>")

    with pytest.raises(Exception, match="Cloudflare 挑战页"):
        await crawler._parse_detail_page(ctx, html, WORK_URL)
