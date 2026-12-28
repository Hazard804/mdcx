import pytest

from mdcx.config.enums import Language, Website
from mdcx.crawlers.base import get_crawler
from mdcx.crawlers.r18dev import R18devCrawler
from mdcx.models.types import CrawlerInput

API_URL = "https://r18.dev/videos/vod/movies/detail/-/dvd_id=ABP-123/json"

PAYLOAD = {
    "title": "Title A",
    "release_date": "2020-09-23",
    "runtime_minutes": 120,
    "series": {"name": "Series A"},
    "maker": {"name": "Maker A"},
    "label": {"name": "Label A"},
    "director": "Director A",
    "actresses": [{"name": "Actor A"}, {"name": "Actor B"}, {"name": "Actor A"}],
    "categories": [{"name": "Tag A"}, {"name": "Tag B"}],
    "images": {"jacket_image": {"large": " ", "large2": "https://example.test/cover.jpg"}},
    "sample": {"high": "", "low": "https://example.test/trailer.mp4"},
}


class FakeR18devClient:
    def __init__(self, payload=None, error: str = ""):
        self.payload = payload
        self.error = error
        self.urls: list[str] = []

    async def get_json(self, url: str, **kwargs):
        self.urls.append(url)
        return self.payload, self.error


def _input(number: str) -> CrawlerInput:
    return CrawlerInput(
        appoint_number="",
        appoint_url="",
        file_path=None,
        mosaic="",
        number=number,
        short_number=number,
        language=Language.JP,
        org_language=Language.JP,
    )


def test_r18dev_crawler_is_registered():
    assert get_crawler(Website.R18DEV) is R18devCrawler


@pytest.mark.asyncio
async def test_r18dev_crawler_maps_api_payload():
    client = FakeR18devClient(PAYLOAD)
    res = await R18devCrawler(client=client).run(_input("ABP-123"))

    assert res.debug_info.error is None
    assert res.data is not None
    assert client.urls == [API_URL]
    assert res.data.source == "r18dev"
    assert res.data.number == "ABP-123"
    assert res.data.title == "Title A"
    assert res.data.actors == ["Actor A", "Actor B"]
    assert res.data.all_actors == ["Actor A", "Actor B"]
    assert res.data.directors == ["Director A"]
    assert res.data.tags == ["Tag A", "Tag B"]
    assert res.data.release == "2020-09-23"
    assert res.data.year == "2020"
    assert res.data.runtime == "120"
    assert res.data.series == "Series A"
    assert res.data.studio == "Maker A"
    assert res.data.publisher == "Label A"
    assert res.data.thumb == "https://example.test/cover.jpg"
    assert res.data.trailer == "https://example.test/trailer.mp4"
    assert res.data.external_id == API_URL


@pytest.mark.asyncio
async def test_r18dev_crawler_reports_request_error():
    res = await R18devCrawler(client=FakeR18devClient(None, "请求超时")).run(_input("ABP-123"))

    assert res.data is None
    assert "API 请求失败" in str(res.debug_info.error)


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"title": ""}])
async def test_r18dev_crawler_rejects_empty_payload(payload: dict):
    res = await R18devCrawler(client=FakeR18devClient(payload)).run(_input("ABP-123"))

    assert res.data is None
    assert "API 返回空内容" in str(res.debug_info.error)
