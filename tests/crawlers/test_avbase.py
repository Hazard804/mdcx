import json

import pytest
from parsel import Selector

import mdcx.crawlers.avbase_new as avbase_module
from mdcx.crawlers.avbase_new import AvbaseCrawler
from mdcx.models.types import CrawlerInput


def _search_page_with_result_id(result_id: str) -> str:
    """构造命中固定搜索结果 XPath 的最小白名单页."""
    node = f"<div>{result_id}</div>"
    for _ in range(5):
        node = f"<div>{node}</div>"
    node = f"<div><div></div>{node}</div>"
    node = f"<div><div></div>{node}</div>"
    node = f"<div><div></div>{node}</div>"
    return f"<html><body><div><div><main>{node}</main></div></div></body></html>"


def _html_with_next_data(payload: dict, extra_body: str = "") -> str:
    script = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(payload, ensure_ascii=False)}</script>'
    return f"<html><body>{extra_body}{script}</body></html>"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("55", "55"),
        ("収録分数 55", "55"),
        ("収録分数 0:55:00", "55"),
        ("収録分数 00:55:00", "55"),
        ("収録分数 1:05:30", "65"),
        ("収録分数 0:00:30", "1"),
    ],
)
def test_parse_runtime(raw: str, expected: str):
    assert AvbaseCrawler._parse_runtime(raw) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result_id", "expected_url"),
    [
        ("ARA-174", "https://www.avbase.net/works/ARA-174"),
        ("sodcreate:START-123", "https://www.avbase.net/works/sodcreate:START-123"),
    ],
)
async def test_parse_search_page_accepts_work_id_with_or_without_prefix(result_id: str, expected_url: str):
    crawler = AvbaseCrawler(client=None)
    ctx = crawler.new_context(CrawlerInput.empty())

    urls = await crawler._parse_search_page(
        ctx,
        Selector(text=_search_page_with_result_id(result_id)),
        "https://www.avbase.net/works?q=test",
    )

    assert urls == [expected_url]


@pytest.mark.asyncio
async def test_parse_search_page_falls_back_to_next_data_work_entry():
    crawler = AvbaseCrawler(client=None)
    ctx = crawler.new_context(CrawlerInput.empty())
    html = _html_with_next_data(
        {"props": {"pageProps": {"works": [{"prefix": "sodcreate", "work_id": "START-123"}]}}},
        extra_body='<a href="/works/recent">最近</a>',
    )

    urls = await crawler._parse_search_page(ctx, Selector(text=html), "https://www.avbase.net/works?q=test")

    assert urls == ["https://www.avbase.net/works/sodcreate:START-123"]


@pytest.mark.asyncio
async def test_parse_search_page_href_fallback_ignores_navigation_links():
    crawler = AvbaseCrawler(client=None)
    ctx = crawler.new_context(CrawlerInput.empty())
    html = (
        '<html><body><a href="/works/recent">最近</a>'
        '<a href="/works/date/2017-03-07">日期</a>'
        '<a href="/works/ARA-174">作品</a></body></html>'
    )

    urls = await crawler._parse_search_page(ctx, Selector(text=html), "https://www.avbase.net/works?q=test")

    assert urls == ["https://www.avbase.net/works/ARA-174"]


@pytest.mark.asyncio
async def test_parse_search_page_returns_none_when_no_result():
    crawler = AvbaseCrawler(client=None)
    ctx = crawler.new_context(CrawlerInput.empty())
    html = '<html><body><a href="/works/recent">最近</a><a href="/works/date">日期</a></body></html>'

    urls = await crawler._parse_search_page(ctx, Selector(text=html), "https://www.avbase.net/works?q=test")

    assert urls is None


@pytest.mark.asyncio
async def test_parse_detail_page_extracts_actor_and_trailer():
    crawler = AvbaseCrawler(client=None)
    ctx = crawler.new_context(CrawlerInput.empty())
    payload = {
        "props": {
            "pageProps": {
                "work": {
                    "work_id": "ARA-174",
                    "prefix": "",
                    "title": "测试作品",
                    "casts": [{"actor": {"name": "美月恋"}}],
                    "genres": [{"name": "素人"}],
                    "products": [
                        {
                            "product_id": "261ARA-174",
                            "source": "mgstage",
                            "title": "测试作品",
                            "image_url": "https://image.mgstage.com/images/ara/261ara-174.jpg",
                            "date": "Tue Mar 07 2017 09:00:00 GMT+0900 (Japan Standard Time)",
                            "sample_movie_url": "https://example.com/trailer.mp4",
                            "maker": {"name": "ARA"},
                            "series": {"name": "募集ちゃん"},
                            "iteminfo": {"volume": "63分", "description": "简介"},
                            "sample_image_urls": [{"l": "https://example.com/sample1.jpg"}],
                        }
                    ],
                }
            }
        }
    }

    data = await crawler._parse_detail_page(
        ctx,
        Selector(text=_html_with_next_data(payload)),
        "https://www.avbase.net/works/ARA-174",
    )

    assert data is not None
    assert data.actors == ["美月恋"]
    assert data.thumb == "https://image.mgstage.com/images/ara/261ara-174.jpg"
    assert data.trailer == "https://example.com/trailer.mp4"
    assert data.release == "2017-03-07"
    assert data.runtime == "63"
    assert data.studio == "ARA"
    assert data.series == "募集ちゃん"
    assert data.extrafanart == ["https://example.com/sample1.jpg"]


@pytest.mark.asyncio
async def test_post_process_uses_dmm_validation_for_dmm_thumb_and_poster(monkeypatch: pytest.MonkeyPatch):
    called_urls: list[str] = []

    async def fake_check_url(url: str, length: bool = False, real_url: bool = False):
        called_urls.append(url)
        if url.endswith("ps.jpg"):
            return None
        return url

    monkeypatch.setattr(avbase_module, "check_url", fake_check_url)

    crawler = AvbaseCrawler(client=None)
    ctx = crawler.new_context(CrawlerInput.empty())
    result = avbase_module.CrawlerData(
        title="VR SAMPLE",
        thumb="https://pics.dmm.co.jp/mono/movie/adult/pred816/pred816pl.jpg",
        studio="",
    ).to_result()

    processed = await crawler.post_process(ctx, result)

    assert processed.thumb == "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/pred816/pred816pl.jpg"
    assert processed.poster == ""
    assert processed.image_download is False
    assert called_urls == [
        "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/pred816/pred816pl.jpg",
        "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/pred816/pred816ps.jpg",
    ]


@pytest.mark.asyncio
async def test_sanitize_extrafanart_urls_keeps_full_batch_when_random_probe_passes(
    monkeypatch: pytest.MonkeyPatch,
):
    called_urls: list[str] = []

    async def fake_check_url(url: str, length: bool = False, real_url: bool = False):
        called_urls.append(url)
        if url.endswith("unchecked.jpg"):
            raise AssertionError("随机抽检通过后不应继续校验未抽中的剧照")
        return url

    monkeypatch.setattr(avbase_module, "check_url", fake_check_url)
    monkeypatch.setattr(avbase_module.random, "sample", lambda population, k: [0, 1, 2])

    crawler = AvbaseCrawler(client=None)

    result = await crawler._sanitize_extrafanart_urls(
        [
            "https://pics.dmm.co.jp/digital/video/pred00816/sample1.jpg",
            "https://pics.dmm.co.jp/digital/video/pred00816/sample2.jpg",
            "https://pics.dmm.co.jp/digital/video/pred00816/sample3.jpg",
            "https://pics.dmm.co.jp/digital/video/pred00816/unchecked.jpg",
        ]
    )

    assert result == [
        "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/pred00816/sample1.jpg",
        "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/pred00816/sample2.jpg",
        "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/pred00816/sample3.jpg",
        "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/pred00816/unchecked.jpg",
    ]
    assert called_urls == [
        "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/pred00816/sample1.jpg",
        "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/pred00816/sample2.jpg",
        "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/pred00816/sample3.jpg",
    ]


@pytest.mark.asyncio
async def test_sanitize_extrafanart_urls_falls_back_to_full_validation_when_random_probe_fails(
    monkeypatch: pytest.MonkeyPatch,
):
    called_urls: list[str] = []

    async def fake_check_url(url: str, length: bool = False, real_url: bool = False):
        called_urls.append(url)
        if url.endswith("badextra.jpg"):
            return None
        return url

    monkeypatch.setattr(avbase_module, "check_url", fake_check_url)
    monkeypatch.setattr(avbase_module.random, "sample", lambda population, k: [0, 1, 2])

    crawler = AvbaseCrawler(client=None)

    result = await crawler._sanitize_extrafanart_urls(
        [
            "https://pics.dmm.co.jp/digital/video/pred00816/sample1.jpg",
            "https://pics.dmm.co.jp/digital/video/pred00816/badextra.jpg",
            "https://pics.dmm.co.jp/digital/video/pred00816/sample2.jpg",
            "https://pics.dmm.co.jp/digital/video/pred00816/sample3.jpg",
        ]
    )

    assert result == [
        "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/pred00816/sample1.jpg",
        "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/pred00816/sample2.jpg",
        "https://pics.dmm.co.jp/digital/video/pred00816/sample3.jpg",
    ]
    assert called_urls == [
        "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/pred00816/sample1.jpg",
        "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/pred00816/badextra.jpg",
        "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/pred00816/sample2.jpg",
        "https://pics.dmm.co.jp/digital/video/pred00816/badextra.jpg",
        "https://pics.dmm.co.jp/digital/video/pred00816/sample3.jpg",
    ]
