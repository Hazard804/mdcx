import pytest

from lxml import etree

from mdcx.config.enums import Language
from mdcx.config.manager import manager
from mdcx.crawlers.fc2 import Fc2Crawler, getWaybackTitle
from mdcx.models.types import CrawlerInput


class FakeWaybackClient:
    def __init__(self, snapshot_available: bool = True):
        self.snapshot_available = snapshot_available

    async def get_text(self, url, **kwargs):
        if url == "https://adult.contents.fc2.com/article/613124/":
            return "<html><head><title>ログイン FC2</title></head><body>login</body></html>", ""
        if url == "https://archive.org/wayback/available?url=adult.contents.fc2.com/article/613124/":
            if not self.snapshot_available:
                return '{"archived_snapshots": {}}', ""
            return (
                '{"archived_snapshots":{"closest":{"available":true,"timestamp":"20220612204522"}}}',
                "",
            )
        if url == "https://web.archive.org/web/20220612204522id_/https://adult.contents.fc2.com/article/613124/":
            return (
                "<html><head><title>ここあちゃんアンソロジー 完全版 FC2-PPV-613124</title></head>"
                "<body>販売日 2020/09/23</body></html>",
                "",
            )
        if url == "https://adult.contents.fc2.com/api/v2/videos/613124/sample":
            return (
                '{"path":"https://example.test/sample.mp4?mid=token","poster_image_path":"https://example.test/poster.jpg"}',
                "",
            )
        return None, f"unexpected url: {url}"


def make_input(number: str) -> CrawlerInput:
    return CrawlerInput(
        appoint_number="",
        appoint_url="",
        file_path=None,
        mosaic="",
        number=number,
        short_number=number,
        language=Language.UNDEFINED,
        org_language=Language.UNDEFINED,
    )


@pytest.mark.asyncio
async def test_fc2_uses_wayback_snapshot_when_official_page_asks_login(monkeypatch):
    monkeypatch.setattr(manager.config, "fields_rule", "")
    crawler = Fc2Crawler(client=FakeWaybackClient())
    res = await crawler.run(make_input("FC2-613124"))

    assert res.debug_info.error is None
    assert res.data is not None
    assert res.data.title == "ここあちゃんアンソロジー 完全版"
    assert res.data.number == "FC2-613124"
    assert res.data.thumb == "https://example.test/poster.jpg"
    assert res.data.trailer == "https://example.test/sample.mp4?mid=token"
    assert any("web.archive.org" in url for url in res.debug_info.detail_urls)


@pytest.mark.asyncio
async def test_fc2_reports_wayback_failure_reason_when_no_snapshot(monkeypatch):
    monkeypatch.setattr(manager.config, "fields_rule", "")
    crawler = Fc2Crawler(client=FakeWaybackClient(snapshot_available=False))
    res = await crawler.run(make_input("FC2-613124"))

    assert res.data is None
    error = str(res.debug_info.error or "")
    assert "未进入影片详情页" in error
    assert "Wayback 无可用快照" in error


def test_wayback_title_rejects_login_page():
    html = etree.fromstring(
        "<html><head><title>登录 FC2 - 免费主页 访问分析 博客 服务器租赁 SEO对策 等 -</title></head></html>",
        etree.HTMLParser(),
    )
    assert getWaybackTitle(html, "613124") == ""