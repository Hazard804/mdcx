import oshash
import pytest

from mdcx.config.enums import Language, Switch, Website
from mdcx.config.manager import manager
from mdcx.crawlers.base import get_crawler
from mdcx.crawlers.theporndb import TheporndbCrawler, get_real_url, read_data
from mdcx.models.types import CrawlerInput


class FakeTheporndbClient:
    async def get_json(self, url, **kwargs):
        if url == "https://api.theporndb.net/scenes/test-scene":
            return {"data": _api_data("test-scene", "scenes")}, ""
        if url == "https://api.theporndb.net/scenes/test-movie":
            return {"data": None}, ""
        if url == "https://api.theporndb.net/movies/test-movie":
            return {"data": _api_data("test-movie", "movies")}, ""
        return None, f"unexpected url: {url}"


class FakeTheporndbSearchClient:
    async def get_json(self, url, **kwargs):
        if url == "https://api.theporndb.net/scenes/hash/fakehash":
            return None, "HTTP 404"
        if url == "https://api.theporndb.net/scenes?parse=nurumassage%202026-02-23&per_page=25":
            return {"data": [_api_data("nurumassage-ellie-nova", "scenes", title="Ellie Nova", date="2026-02-23")]}, ""
        if url == "https://api.theporndb.net/scenes/nurumassage-ellie-nova":
            return {"data": _api_data("nurumassage-ellie-nova", "scenes", title="Ellie Nova", date="2026-02-23")}, ""
        return None, f"unexpected url: {url}"


def _api_data(slug: str, kind: str, title: str | None = None, date: str = "2026-04-03") -> dict:
    return {
        "slug": slug,
        "title": title or f"{kind} title",
        "description": "Outline",
        "date": date,
        "trailer": "https://example.test/trailer.mp4",
        "background": {"large": "https://example.test/cover.jpg"},
        "posters": {"large": "https://example.test/poster.jpg"},
        "duration": 7200,
        "site": {"name": "Series A", "short_name": "seriesa", "network": {"name": "Network A"}},
        "directors": [{"name": "Director A"}],
        "tags": [{"name": "Tag A"}],
        "performers": [
            {"name": "Actor A", "parent": {"extras": {"gender": "Female"}}},
            {"name": "Actor B", "parent": {"extras": {"gender": "Male"}}},
        ],
    }


def _input(appoint_url: str) -> CrawlerInput:
    return CrawlerInput(
        appoint_number="",
        appoint_url=appoint_url,
        file_path=None,
        mosaic="",
        number="SceneTest",
        short_number="SceneTest",
        language=Language.JP,
        org_language=Language.JP,
    )


def _file_input() -> CrawlerInput:
    data = _input("")
    data.number = "Nurumassage.26.02.23"
    data.short_number = "Nurumassage.26.02.23"
    data.file_path = "D:/Code/Personal/daiguaxiao/nurumassage.26.02.23.ellie.nova.mp4"
    return data


@pytest.mark.asyncio
async def test_theporndb_crawler_reads_scene_detail_url():
    old_token = manager.config.theporndb_api_token
    manager.config.theporndb_api_token = "token"
    try:
        crawler = TheporndbCrawler(client=FakeTheporndbClient())
        res = await crawler.run(_input("https://theporndb.net/scenes/test-scene"))
    finally:
        manager.config.theporndb_api_token = old_token

    assert res.debug_info.error is None
    assert res.data is not None
    assert res.data.source == "theporndb"
    assert res.data.number == "SeriesA.26.04.03"
    assert res.data.title == "scenes title"
    assert res.data.actors == ["Actor A"]
    assert res.data.all_actors == ["Actor A", "Actor B"]
    assert res.data.directors == ["Director A"]
    assert res.data.tags == ["Tag A"]
    assert res.data.runtime == "120"
    assert res.data.thumb == "https://example.test/cover.jpg"
    assert res.data.poster == "https://example.test/poster.jpg"
    assert res.data.external_id == "https://api.theporndb.net/scenes/test-scene"


@pytest.mark.asyncio
async def test_theporndb_crawler_falls_back_to_movies():
    old_token = manager.config.theporndb_api_token
    manager.config.theporndb_api_token = "token"
    try:
        crawler = TheporndbCrawler(client=FakeTheporndbClient())
        res = await crawler.run(_input("https://theporndb.net/movies/test-movie"))
    finally:
        manager.config.theporndb_api_token = old_token

    assert res.debug_info.error is None
    assert res.data is not None
    assert res.data.title == "movies title"
    assert res.data.external_id == "https://api.theporndb.net/movies/test-movie"


@pytest.mark.asyncio
async def test_theporndb_crawler_continues_search_when_hash_misses(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(oshash, "oshash", lambda file_path: "fakehash")
    old_token = manager.config.theporndb_api_token
    old_switch_on = list(manager.config.switch_on)
    manager.config.theporndb_api_token = "token"
    manager.config.switch_on = [switch for switch in manager.config.switch_on if switch != Switch.THEPORNDB_NO_HASH]
    try:
        crawler = TheporndbCrawler(client=FakeTheporndbSearchClient())
        res = await crawler.run(_file_input())
    finally:
        manager.config.theporndb_api_token = old_token
        manager.config.switch_on = old_switch_on

    assert res.debug_info.error is None
    assert res.data is not None
    assert res.data.title == "Ellie Nova"
    assert res.debug_info.search_urls == [
        "https://api.theporndb.net/scenes/hash/fakehash",
        "https://api.theporndb.net/scenes?parse=nurumassage%202026-02-23&per_page=25",
    ]


def test_theporndb_crawler_is_registered():
    assert get_crawler(Website.THEPORNDB) is TheporndbCrawler


def test_read_data_keeps_actors_when_gender_missing():
    """单条演员缺 parent.extras.gender 时不能把后面的演员一起丢掉。"""
    data = _api_data("slug", "scenes")
    data["performers"] = [
        {"name": "Actor A", "parent": {"extras": {"gender": "Female"}}},
        {"name": "Actor B"},
        {"name": "Actor C", "parent": {"extras": {"gender": "Male"}}},
    ]
    res = read_data(data, "scenes")
    assert res.actors == ["Actor A", "Actor B"]
    assert res.all_actors == ["Actor A", "Actor B", "Actor C"]


def test_read_data_maps_directors_array():
    """接口返回 directors 数组，早先按 director 对象取值导致导演恒空。"""
    data = _api_data("slug", "scenes")
    data["directors"] = [{"name": "Director A"}, {"name": ""}, {"name": "Director B"}]
    res = read_data(data, "scenes")
    assert res.directors == ["Director A", "Director B"]


def _series_scene(slug: str, date: str, title: str = "Ellie Nova") -> dict:
    item = _api_data(slug, "scenes", title=title, date=date)
    item["site"] = {
        "name": "Nurumassage",
        "short_name": "nurumassage",
        "url": "https://nurumassage.com",
        "network": {"name": "Network A"},
    }
    return item


def test_get_real_url_accepts_one_day_offset():
    """文件名日期与站点收录日期差一天时仍应命中，且排在完全命中之后。"""
    matched = get_real_url(
        {"data": [_series_scene("near-scene", "2026-02-24")]},
        "D:/x/nurumassage.26.02.23.ellie.nova.mp4",
        "nurumassage",
        "2026-02-23",
        "scenes",
    )
    assert matched is not None
    url, item = matched
    assert url == "https://api.theporndb.net/scenes/near-scene"
    assert item["slug"] == "near-scene"


def test_get_real_url_prefers_exact_date_over_one_day_offset():
    matched = get_real_url(
        {"data": [_series_scene("near-scene", "2026-02-24"), _series_scene("exact-scene", "2026-02-23")]},
        "D:/x/nurumassage.26.02.23.ellie.nova.mp4",
        "nurumassage",
        "2026-02-23",
        "scenes",
    )
    assert matched is not None
    assert matched[1]["slug"] == "exact-scene"


def test_get_real_url_rejects_two_day_offset():
    """差两天且标题对不上时不应命中（标题能对上仍会正常命中，属另一条路径）。"""
    scene = _series_scene("far-scene", "2026-02-25", title="Unrelated Title")
    matched = get_real_url(
        {"data": [scene]},
        "D:/x/nurumassage.26.02.23.mp4",
        "nurumassage",
        "2026-02-23",
        "scenes",
    )
    assert matched is None


def test_get_real_url_skips_broken_candidate():
    """单条候选缺字段时只跳过该条，不影响其余候选。"""
    broken = {"slug": "broken-scene", "title": None}
    good = _series_scene("good-scene", "2026-02-23")
    matched = get_real_url(
        {"data": [broken, good]},
        "D:/x/nurumassage.26.02.23.ellie.nova.mp4",
        "nurumassage",
        "2026-02-23",
        "scenes",
    )
    assert matched is not None
    assert matched[1]["slug"] == "good-scene"


class RecordingTheporndbClient:
    """记录每次请求地址的假客户端，用于断言请求次数与关键词回退行为。"""

    def __init__(self, search_result: dict):
        self.urls: list[str] = []
        self._search_result = search_result

    async def get_json(self, url, **kwargs):
        self.urls.append(url)
        if "/hash/" in url:
            return None, "HTTP 404"
        if "?" in url:
            return self._search_result, ""
        return None, f"unexpected url: {url}"


class DetailSpyTheporndbClient:
    """记录请求地址；若被请求详情页则返回明显不同的数据以便断言。"""

    def __init__(self, search_result: dict):
        self.urls: list[str] = []
        self._search_result = search_result

    async def get_json(self, url, **kwargs):
        self.urls.append(url)
        if "/hash/" in url:
            return None, "HTTP 404"
        if "?" in url:
            return self._search_result, ""
        return {"data": _api_data("detail-only", "scenes", title="Detail Only")}, ""


@pytest.mark.asyncio
async def test_theporndb_crawler_skips_detail_request_after_search(monkeypatch: pytest.MonkeyPatch):
    """搜索项已含详情全部字段，命中后不应再打一次详情请求。"""
    monkeypatch.setattr(oshash, "oshash", lambda file_path: "fakehash")
    old_token = manager.config.theporndb_api_token
    old_switch_on = list(manager.config.switch_on)
    manager.config.theporndb_api_token = "token"
    manager.config.switch_on = [switch for switch in manager.config.switch_on if switch != Switch.THEPORNDB_NO_HASH]
    search_item = _series_scene("nurumassage-ellie-nova", "2026-02-23")
    client = DetailSpyTheporndbClient({"data": [search_item]})
    try:
        crawler = TheporndbCrawler(client=client)
        res = await crawler.run(_file_input())
    finally:
        manager.config.theporndb_api_token = old_token
        manager.config.switch_on = old_switch_on

    assert res.debug_info.error is None
    assert res.data is not None
    assert res.data.title == "Ellie Nova"
    assert [url for url in client.urls if "?" not in url and "/hash/" not in url] == []


@pytest.mark.asyncio
async def test_theporndb_crawler_hashes_file_once(monkeypatch: pytest.MonkeyPatch):
    """scenes / movies 两个分支共用同一份文件哈希，避免重复读盘。"""
    calls: list[str] = []

    def fake_oshash(file_path: str) -> str:
        calls.append(file_path)
        return "fakehash"

    monkeypatch.setattr(oshash, "oshash", fake_oshash)
    old_token = manager.config.theporndb_api_token
    old_switch_on = list(manager.config.switch_on)
    manager.config.theporndb_api_token = "token"
    manager.config.switch_on = [switch for switch in manager.config.switch_on if switch != Switch.THEPORNDB_NO_HASH]
    client = RecordingTheporndbClient({"data": []})
    try:
        crawler = TheporndbCrawler(client=client)
        await crawler.run(_file_input())
    finally:
        manager.config.theporndb_api_token = old_token
        manager.config.switch_on = old_switch_on

    assert calls == ["D:/Code/Personal/daiguaxiao/nurumassage.26.02.23.ellie.nova.mp4"]


def _mismatched_search_result() -> dict:
    """首关键词有结果，但没有任何一条能匹配当前文件。"""
    return {
        "data": [
            {
                "slug": "other-scene",
                "title": "Unrelated Title",
                "date": "2020-01-01",
                "site": {"short_name": "othersite", "url": "https://other.test"},
                "performers": [],
            }
        ]
    }


@pytest.mark.asyncio
async def test_theporndb_crawler_skips_second_keyword_when_first_has_results(monkeypatch: pytest.MonkeyPatch):
    """首关键词已有结果但未匹配时，不再用更宽泛的第二关键词重复搜（省配额）。"""
    monkeypatch.setattr(oshash, "oshash", lambda file_path: "fakehash")
    old_token = manager.config.theporndb_api_token
    old_switch_on = list(manager.config.switch_on)
    manager.config.theporndb_api_token = "token"
    manager.config.switch_on = [switch for switch in manager.config.switch_on if switch != Switch.THEPORNDB_NO_HASH]
    client = RecordingTheporndbClient(_mismatched_search_result())
    try:
        crawler = TheporndbCrawler(client=client)
        res = await crawler.run(_file_input())
    finally:
        manager.config.theporndb_api_token = old_token
        manager.config.switch_on = old_switch_on

    assert res.debug_info.error is not None
    assert not any("ELLIE%20NOVA" in url for url in client.urls)
    assert [url for url in client.urls if "?" in url] == [
        "https://api.theporndb.net/scenes?parse=nurumassage%202026-02-23&per_page=25",
        "https://api.theporndb.net/movies?q=nurumassage%202026-02-23&per_page=25",
    ]


@pytest.mark.asyncio
async def test_theporndb_crawler_falls_back_to_second_keyword_when_first_is_empty(monkeypatch: pytest.MonkeyPatch):
    """首关键词没有结果时才使用第二关键词，保留原有的兜底能力。"""
    monkeypatch.setattr(oshash, "oshash", lambda file_path: "fakehash")
    old_token = manager.config.theporndb_api_token
    old_switch_on = list(manager.config.switch_on)
    manager.config.theporndb_api_token = "token"
    manager.config.switch_on = [switch for switch in manager.config.switch_on if switch != Switch.THEPORNDB_NO_HASH]
    client = RecordingTheporndbClient({"data": []})
    try:
        crawler = TheporndbCrawler(client=client)
        await crawler.run(_file_input())
    finally:
        manager.config.theporndb_api_token = old_token
        manager.config.switch_on = old_switch_on

    assert any("ELLIE%20NOVA" in url for url in client.urls)


class RateLimitedTheporndbClient:
    """首个请求即返回限流错误的假客户端，用于断言不会继续消耗配额。"""

    def __init__(self, error: str):
        self.urls: list[str] = []
        self._error = error

    async def get_json(self, url, **kwargs):
        self.urls.append(url)
        return None, f"GET {url} 失败: {self._error}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        "HTTP 429",
        # 冷却等待超时后 web_async 返回的文案，同样属于限流
        "站点限流冷却中，跳过本次请求",
    ],
)
async def test_theporndb_crawler_stops_when_rate_limited(monkeypatch: pytest.MonkeyPatch, error: str):
    """命中限流（含冷却超时）后不再尝试 movies 类型，避免在同一个窗口里再打一轮。"""
    monkeypatch.setattr(oshash, "oshash", lambda file_path: "fakehash")
    old_token = manager.config.theporndb_api_token
    old_switch_on = list(manager.config.switch_on)
    manager.config.theporndb_api_token = "token"
    manager.config.switch_on = [switch for switch in manager.config.switch_on if switch != Switch.THEPORNDB_NO_HASH]
    client = RateLimitedTheporndbClient(error)
    try:
        crawler = TheporndbCrawler(client=client)
        res = await crawler.run(_file_input())
    finally:
        manager.config.theporndb_api_token = old_token
        manager.config.switch_on = old_switch_on

    assert res.debug_info.error is not None
    assert len(client.urls) == 1
    assert "/scenes/hash/" in client.urls[0]


@pytest.mark.asyncio
async def test_theporndb_crawler_search_url_has_no_raw_space(monkeypatch: pytest.MonkeyPatch):
    """搜索关键词含空格时必须编码，否则会被 URL 校验判为异常串并刷清理日志。"""
    monkeypatch.setattr(oshash, "oshash", lambda file_path: "fakehash")
    old_token = manager.config.theporndb_api_token
    old_switch_on = list(manager.config.switch_on)
    manager.config.theporndb_api_token = "token"
    manager.config.switch_on = [switch for switch in manager.config.switch_on if switch != Switch.THEPORNDB_NO_HASH]
    client = RecordingTheporndbClient({"data": []})
    try:
        crawler = TheporndbCrawler(client=client)
        await crawler.run(_file_input())
    finally:
        manager.config.theporndb_api_token = old_token
        manager.config.switch_on = old_switch_on

    assert client.urls
    assert all(" " not in url for url in client.urls)


@pytest.mark.asyncio
async def test_theporndb_crawler_page_size_within_api_limit(monkeypatch: pytest.MonkeyPatch):
    """per_page 超过 25 会被接口判为 422（实测 26 即报错），整个搜索会直接失败。"""
    monkeypatch.setattr(oshash, "oshash", lambda file_path: "fakehash")
    old_token = manager.config.theporndb_api_token
    old_switch_on = list(manager.config.switch_on)
    manager.config.theporndb_api_token = "token"
    manager.config.switch_on = [switch for switch in manager.config.switch_on if switch != Switch.THEPORNDB_NO_HASH]
    client = RecordingTheporndbClient({"data": []})
    try:
        crawler = TheporndbCrawler(client=client)
        await crawler.run(_file_input())
    finally:
        manager.config.theporndb_api_token = old_token
        manager.config.switch_on = old_switch_on

    search_urls = [url for url in client.urls if "?" in url]
    assert search_urls
    for url in search_urls:
        per_page = int(url.rsplit("per_page=", 1)[1].split("&", 1)[0])
        assert per_page <= 25
