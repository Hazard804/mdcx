import pytest
from lxml import etree

from mdcx.config.enums import Language
from mdcx.config.manager import manager
from mdcx.crawlers.fc2 import Fc2Crawler, getWaybackRuntime, getWaybackTitle
from mdcx.models.types import CrawlerInput


class FakeWaybackClient:
    def __init__(self, snapshot_available: bool = True, snapshot_invalid: bool = False):
        self.snapshot_available = snapshot_available
        self.snapshot_invalid = snapshot_invalid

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
            if self.snapshot_invalid:
                return "<html><head><title>ログイン FC2</title></head><body>login</body></html>", ""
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


@pytest.mark.asyncio
async def test_fc2_reports_invalid_wayback_snapshot_reason(monkeypatch):
    monkeypatch.setattr(manager.config, "fields_rule", "")
    crawler = Fc2Crawler(client=FakeWaybackClient(snapshot_invalid=True))
    res = await crawler.run(make_input("FC2-613124"))

    assert res.data is None
    error = str(res.debug_info.error or "")
    assert "未进入影片详情页" in error
    assert "Wayback 快照不是有效的详情页" in error


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("57:03", "57"),
        ("57:45", "58"),
        ("85:29", "85"),
        ("01:02", "1"),
        ("01:02:30", "63"),
    ],
)
def test_wayback_runtime_parses_minutes_seconds_and_hours_minutes_seconds(text: str, expected: str):
    html = etree.fromstring(f"<html><body>再生時間 {text}</body></html>", etree.HTMLParser())
    assert getWaybackRuntime(html) == expected


def test_wayback_runtime_reads_legacy_article_info_clock():
    html = etree.fromstring(
        '<html><body><p class="items_article_info">57:03</p></body></html>',
        etree.HTMLParser(),
    )
    assert getWaybackRuntime(html) == "57"
