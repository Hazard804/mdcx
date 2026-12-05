import pytest

from mdcx.config.enums import Language, Website
from mdcx.crawlers.base import CralwerException, get_crawler
from mdcx.crawlers.mywife import MywifeCrawler
from mdcx.models.types import CrawlerInput

WIKI_URL = "https://seesaawiki.jp/av_neme/d/%C9%F1%A5%EF%A5%A4%A5%D5"
DETAIL_URL = "https://mywife.cc/teigaku/model/no/2131"


class FakeMywifeClient:
    async def get_text(self, url, **kwargs):
        if url == DETAIL_URL:
            return (
                """
                <html>
                  <head><title>No.1500 Sample Title</title></head>
                  <body>
                    <video id="video" poster="//img.example.test/topview.jpg" src="https://example.test/trailer.mp4"></video>
                    <div class="modelsamplephototop">Sample outline</div>
                    <div class="modelwaku0"><img alt="Actor A" /></div>
                    <div class="modelsample_photowaku"><img src="https://example.test/extra1.jpg" /></div>
                  </body>
                </html>
                """,
                "",
            )
        if url == WIKI_URL:
            return None, "skip wiki"
        return None, f"unexpected url: {url}"


@pytest.mark.asyncio
async def test_mywife_crawler_parses_detail_page():
    """详情页地址由 wiki / 指定 URL 提供时, 字段解析保持完整。"""
    crawler = MywifeCrawler(client=FakeMywifeClient())
    res = await crawler.run(
        CrawlerInput(
            appoint_number="",
            appoint_url=DETAIL_URL,
            file_path=None,
            mosaic="",
            number="mywife-1500",
            short_number="mywife-1500",
            language=Language.JP,
            org_language=Language.JP,
        )
    )

    assert res.debug_info.error is None
    assert res.data is not None
    assert res.data.source == "mywife"
    assert res.data.number == "Mywife No.1500"
    assert res.data.title == "Sample Title"
    assert res.data.actors == ["Actor A"]
    assert res.data.outline == "Sample outline"
    assert res.data.thumb == "https://img.example.test/topview.jpg"
    assert res.data.poster == "https://img.example.test/thumb.jpg"
    assert res.data.trailer == "https://example.test/trailer.mp4"
    assert res.data.extrafanart == ["https://example.test/extra1.jpg"]


def test_mywife_crawler_is_registered():
    assert get_crawler(Website.MYWIFE) is MywifeCrawler


class RoutingClient:
    """按 URL 返回预置响应, 未登记 URL 一律视为异常请求."""

    def __init__(self, responses: dict[str, str]):
        self.responses = responses
        self.requested: list[str] = []

    async def get_text(self, url, **kwargs):
        self.requested.append(url)
        if url in self.responses:
            return self.responses[url], ""
        return None, f"unexpected url: {url}"


def _input(**kwargs) -> CrawlerInput:
    payload = {
        "appoint_number": "",
        "appoint_url": "",
        "file_path": None,
        "mosaic": "",
        "number": "MYWIFE-279",
        "short_number": "MYWIFE-279",
        "language": Language.JP,
        "org_language": Language.JP,
    }
    payload.update(kwargs)
    return CrawlerInput(**payload)


@pytest.mark.asyncio
async def test_wiki_entry_without_detail_link_is_not_reported_as_missing():
    """wiki 条目被删掉官网链接后, 不能误报成「暂未收录」, 否则用户会去换代理。"""
    wiki_html = """
    <html><body>
      <div class="wiki-section-3">
        <div><h5>No.279 </h5></div>
        <div class="wiki-section-body-3">
          <a href="http://pics.dmm.co.jp/digital/amateur/mywife101/megumi06166jp.jpg"><img src="x" /></a><br />
          <span class="fsize"><b>女優名</b>：<a href="https://seesaawiki.jp/av_neme/d/xxx">四ツ葉あおい</a></span>
        </div>
      </div>
    </body></html>
    """
    client = RoutingClient({WIKI_URL: wiki_html, "https://mywife.jp/?s=279": "<html><body></body></html>"})
    res = await MywifeCrawler(client=client).run(_input())

    assert isinstance(res.debug_info.error, CralwerException)
    logs = "\n".join(res.debug_info.logs)
    assert "链接已失效" in logs
    assert "暂未收录" not in logs
    # 站内主键不能由番号推导, 不允许再拼 /teigaku/model/no/{番号}
    assert not any("teigaku/model/no/279" in url for url in client.requested)


@pytest.mark.asyncio
async def test_detail_page_without_number_raises_clear_error():
    """官网对已下架番号返回 200 空壳页, 必须给出可读错误而不是 IndexError。"""
    empty_detail = """
    <html><head><title>　|セレブクラブ舞ワイフ</title></head>
    <body><video id="video" poster="//p02.mywife.cc/girl/00000/topview.jpg"></video></body></html>
    """
    url = "https://mywife.cc/teigaku/model/no/279"
    client = RoutingClient({url: empty_detail})
    res = await MywifeCrawler(client=client).run(_input(appoint_url=url))

    assert isinstance(res.debug_info.error, CralwerException)
    assert "空壳" in str(res.debug_info.error)


@pytest.mark.asyncio
async def test_detail_page_number_mismatch_is_rejected():
    """站内主键与番号错位时, 宁可不刮, 也不能把别人的演员/封面写进库。"""
    detail = """
    <html><head><title>No.2127　メンズエステ ゆりさん|セレブクラブ舞ワイフ</title></head>
    <body><video id="video" poster="//p02.mywife.cc/girl/01959/topview.jpg"></video></body></html>
    """
    url = "https://mywife.cc/teigaku/model/no/2331"
    client = RoutingClient({url: detail})
    res = await MywifeCrawler(client=client).run(_input(appoint_url=url))

    assert isinstance(res.debug_info.error, CralwerException)
    assert "番号不符" in str(res.debug_info.error)
