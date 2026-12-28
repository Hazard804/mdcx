import oshash
import pytest

from mdcx.config.enums import Language, Switch, Website
from mdcx.config.manager import manager
from mdcx.crawlers.base import get_crawler
from mdcx.crawlers.theporndb import (
    TheporndbCrawler,
    _site_matches,
    get_number,
    get_real_url,
    read_data,
    select_phash_match,
)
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


SCENE_QUERY_URLS = [
    "https://api.theporndb.net/scenes?parse=nurumassage.2026-02-23.ellie%20nova&per_page=25",
    "https://api.theporndb.net/scenes?parse=nurumassage.2026-02-23.&per_page=25",
    "https://api.theporndb.net/scenes?parse=nurumassage.ellie%20nova&per_page=25",
    "https://api.theporndb.net/scenes?parse=nurumassage.&per_page=25",
]


def _series_scene(slug: str, date: str, title: str = "Ellie Nova") -> dict:
    item = _api_data(slug, "scenes", title=title, date=date)
    item["site"] = {
        "name": "Nurumassage",
        "short_name": "nurumassage",
        "url": "https://nurumassage.com",
        "network": {"name": "Network A"},
    }
    return item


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
    assert res.data.number == "SeriesA.26.04.03.TestScene"
    assert res.data.base_number == "SeriesA.26.04.03"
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


def test_read_data_generates_unique_numbers_for_same_site_and_date():
    """同站同日多部作品不能共用「系列.日期」番号，否则输出路径相同导致其中一个失败."""
    first = read_data(_api_data("test-scene", "scenes"), "scenes")
    second = read_data(_api_data("test-scene-2", "scenes"), "scenes")
    assert first.number == "SeriesA.26.04.03.TestScene"
    assert second.number != first.number

    chloe = _api_data("evilangel-chloe-amour-dp-threesome", "scenes", date="2026-11-09")
    chloe["site"] = {"name": "Evil Angel", "short_name": "evilangel", "network": {"name": "Gamma"}}
    rocco = _api_data("evilangel-roccos-sex-clinic-treatment-17-scene-02", "scenes", date="2026-11-09")
    rocco["site"] = {"name": "Evil Angel", "short_name": "evilangel", "network": {"name": "Gamma"}}
    assert read_data(chloe, "scenes").number == "EvilAngel.26.11.09.ChloeAmourDpThreesome"
    assert read_data(rocco, "scenes").number == "EvilAngel.26.11.09.RoccosSexClinicTreatment17Scene02"


def test_get_number_keeps_long_discriminators_unique():
    """同前缀的超长标题被截断后仍要凭摘要区分，避免再次撞号."""
    first = get_number("Series A", "2026-04-03", "title", "seriesa-super-long-common-title-scene-one-extra")
    second = get_number("Series A", "2026-04-03", "title", "seriesa-super-long-common-title-scene-two-extra")
    assert first != second
    assert len(first.rsplit(".", 1)[-1]) <= 40
    assert len(first) <= 56

    long_site = get_number(
        "PornHubLuxuryTumanovaWoman",
        "2026-12-18",
        "title",
        "pornhubluxurytumanovawoman-hes-fucking-the-girl-without-taking-off-his-coat",
    )
    assert len(long_site) <= 56


def test_read_data_uses_extra_gender_when_parent_missing():
    """parent 为空的演员（如部分男演员）性别在 extra.gender，不能把男演员并入 actors."""
    data = _api_data("slug", "scenes")
    data["performers"] = [
        {"name": "Chloe Amour", "parent": {"extras": {"gender": "Female"}}},
        {"name": "Milan", "parent": None, "extra": {"gender": "Male"}},
        {"name": "Vince Karter", "extra": {"gender": "Male"}},
        {"name": "Jane Doe", "extra": {"gender": "Female"}},
    ]
    res = read_data(data, "scenes")
    assert res.actors == ["Chloe Amour", "Jane Doe"]
    assert res.all_actors == ["Chloe Amour", "Milan", "Vince Karter", "Jane Doe"]


def test_read_data_falls_back_studio_to_site_name():
    """network / parent 都为空的独立站点，studio 回退到站点名而不是空值."""
    data = _api_data("slug", "scenes")
    data["site"] = {"name": "Evil Angel", "short_name": "evilangel"}
    res = read_data(data, "scenes")
    assert res.series == "Evil Angel"
    assert res.studio == "Evil Angel"
    assert res.publisher == "Evil Angel"


def test_get_real_url_keeps_performers_when_more_than_six():
    """多人场景不再整体丢弃演员词，前 6 个演员仍可命中只含演员的文件名."""
    candidate = _scene(
        "group-scene",
        "2024-05-01",
        "Group Scene Title",
        "site",
        ("Mary Kalisy", "P2", "P3", "P4", "P5", "P6", "P7", "P8"),
    )
    matched = get_real_url(
        {"data": [candidate]},
        "D:/videos/site.24.05.01.mary.kalisy.XXX.1080p.mp4",
        "",
        "",
        "scenes",
    )
    assert matched is not None
    assert matched[1]["slug"] == "group-scene"


def test_select_phash_match_rejects_hash_with_mismatched_duration():
    """候选自带 PHASH 但时长对不上时不能退化为无哈希条目直接接受."""
    scene = {
        "slug": "hash-scene",
        "title": "Hash Scene",
        "hashes": [{"type": "PHASH", "hash": "0123456789abcdef", "duration": 100}],
    }
    matched = select_phash_match([scene], "0123456789abcdef", 7200, "scenes")
    assert matched is None


def test_read_data_maps_directors_array():
    """接口返回 directors 数组，早先按 director 对象取值导致导演恒空。"""
    data = _api_data("slug", "scenes")
    data["directors"] = [{"name": "Director A"}, {"name": ""}, {"name": "Director B"}]
    res = read_data(data, "scenes")
    assert res.directors == ["Director A", "Director B"]


def test_get_real_url_accepts_one_day_offset():
    """文件名日期与站点收录日期差一天且标题高度一致时仍应命中。"""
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
    """差两天且标题对不上时不应命中。"""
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


def _scene(slug: str, date: str, title: str, site: str = "site", actors: tuple[str, ...] = ()) -> dict:
    return {
        "slug": slug,
        "title": title,
        "date": date,
        "site": {"short_name": site, "url": f"https://www.{site}.com"},
        "performers": [{"name": actor} for actor in actors],
    }


def test_get_real_url_rejects_ambiguous_same_day_candidates():
    """同日多候选且标题都达不到阈值时宁缺毋滥，不再按整路径相似度随便挑一条。"""
    matched = get_real_url(
        {
            "data": [
                _scene("scene-one", "2024-05-01", "Hot Scene One", "site", ("Alice", "Bob")),
                _scene("scene-different", "2024-05-01", "Totally Different", "site", ("Alice", "Bob")),
            ]
        },
        "D:/videos/site.24.05.01.Hot.Scene.Two.XXX.1080p.mp4",
        "site",
        "2024-05-01",
        "scenes",
    )
    assert matched is None


def test_get_real_url_keeps_unique_same_day_candidate():
    """同日同站只有一个候选时保留原有兜底能力（标题可能是别名或本地化写法）。"""
    matched = get_real_url(
        {"data": [_scene("only-scene", "2024-05-01", "Hot Scene One", "site")]},
        "D:/videos/site.24.05.01.Hot.Scene.Two.XXX.1080p.mp4",
        "site",
        "2024-05-01",
        "scenes",
    )
    assert matched is not None
    assert matched[1]["slug"] == "only-scene"


def test_get_real_url_rejects_unparsed_query_without_site_or_date():
    """文件名解析不出站点和日期时，不能再把任意搜索结果当作命中。"""
    matched = get_real_url(
        {
            "data": [
                _scene("wrong-a", "2020-01-01", "Completely Different Scene", "othersite"),
                _scene("wrong-b", "2021-02-02", "Another Wrong Scene", "othersite"),
            ]
        },
        "D:/videos/Site.Name.XXX.2160p.mp4",
        "",
        "",
        "scenes",
    )
    assert matched is None


def test_get_real_url_matches_known_site_without_date_by_title():
    """无日期但命中已知欧美站点时，可以凭站点 + 高相似标题命中。"""
    matched = get_real_url(
        {
            "data": [
                _scene("right", "2024-05-01", "Some Real Title", "brazzersexxtra"),
                _scene("wrong", "2024-05-02", "Another Scene", "brazzersexxtra"),
            ]
        },
        "D:/videos/Brazzers.Some.Real.Title.XXX.1080p.mp4",
        "",
        "",
        "scenes",
    )
    assert matched is not None
    assert matched[1]["slug"] == "right"


def test_get_real_url_matches_performer_combination_and_accents():
    """标题段只含演员组合（含重音字符）时，幂集 + 去重音仍能命中。"""
    candidate = _scene("performer-scene", "2024-05-01", "Vacation Fun", "vixen", ("Belle Étoile", "Jane Doe"))
    matched = get_real_url(
        {"data": [candidate]},
        "D:/videos/vixen.24.05.01.belle.etoile.and.jane.doe.XXX.1080p.mp4",
        "vixen",
        "2024-05-01",
        "scenes",
    )
    assert matched is not None
    assert matched[1]["slug"] == "performer-scene"


def test_get_real_url_matches_int_suffix_and_far_date_by_title():
    """发布名带 .int 后缀且站点日期偏差大于 1 天时，清洗标题后仍应按标题命中."""
    candidate = _scene("intimate-scene", "2026-11-12", "Intimate POV", "intimatepov", ("Mary Kalisy",))
    matched = get_real_url(
        {"data": [candidate]},
        "D:/videos/intimatepov.26.11.06.mary.kalisy.int.mp4",
        "",
        "",
        "scenes",
    )
    assert matched is not None
    assert matched[1]["slug"] == "intimate-scene"


@pytest.mark.asyncio
async def test_theporndb_crawler_applies_configured_escape_strings(monkeypatch: pytest.MonkeyPatch):
    """文件名带采集站前缀时，应按用户配置的转义字符串剥离后再解析站点并发起搜索."""
    monkeypatch.setattr(oshash, "oshash", lambda file_path: "fakehash")
    monkeypatch.setattr(manager.computed, "escape_string_list", ["489155.com@"])
    old_token = manager.config.theporndb_api_token
    old_switch_on = list(manager.config.switch_on)
    manager.config.theporndb_api_token = "token"
    manager.config.switch_on = [switch for switch in manager.config.switch_on if switch != Switch.THEPORNDB_NO_HASH]
    scene = _series_scene("intimatepov-blonde-sexual-exercises", "2026-11-06", title="Blonde Sexual Exercises")
    scene["site"] = {
        "name": "IntimatePOV",
        "short_name": "intimatepov",
        "url": "https://itspov.com/channels/intimatepov",
    }
    scene["performers"] = [{"name": "Mary Kalisy"}]
    client = RecordingTheporndbClient({"data": [scene]})
    data = _file_input()
    data.number = "Intimatepov.26.11.06"
    data.short_number = "Intimatepov.26.11.06"
    data.file_path = "D:/videos/489155.com@intimatepov.26.11.06.mary.kalisy.int.mp4"
    try:
        crawler = TheporndbCrawler(client=client)
        res = await crawler.run(data)
    finally:
        manager.config.theporndb_api_token = old_token
        manager.config.switch_on = old_switch_on

    assert res.debug_info.error is None
    assert res.data is not None
    assert res.data.title == "Blonde Sexual Exercises"
    assert client.urls[0] == "https://api.theporndb.net/scenes/hash/fakehash"
    assert client.urls[1] == ("https://api.theporndb.net/scenes?parse=intimatepov.2026-11-06.mary%20kalisy&per_page=25")


class RecordingClient:
    """按回调规则应答并记录请求地址的假客户端."""

    def __init__(self, handler):
        self.urls: list[str] = []
        self._handler = handler

    async def get_json(self, url, **kwargs):
        self.urls.append(url)
        return self._handler(url)


class RecordingTheporndbClient(RecordingClient):
    """记录每次请求地址的假客户端，用于断言请求次数与关键词回退行为。"""

    def __init__(self, search_result: dict):
        def handle(url: str):
            if "/hash/" in url:
                return None, "HTTP 404"
            if "?" in url:
                return self._search_result, ""
            return None, f"unexpected url: {url}"

        super().__init__(handle)
        self._search_result = search_result

    def set_handler(self, handler):
        self._handler = handler


class DetailSpyTheporndbClient(RecordingClient):
    """记录请求地址；若被请求详情页则返回明显不同的数据以便断言。"""


@pytest.mark.asyncio
async def test_theporndb_crawler_skips_detail_request_after_search(monkeypatch: pytest.MonkeyPatch):
    """搜索项已含详情全部字段，命中后不应再打一次详情请求。"""
    monkeypatch.setattr(oshash, "oshash", lambda file_path: "fakehash")
    old_token = manager.config.theporndb_api_token
    old_switch_on = list(manager.config.switch_on)
    manager.config.theporndb_api_token = "token"
    manager.config.switch_on = [switch for switch in manager.config.switch_on if switch != Switch.THEPORNDB_NO_HASH]
    search_item = _series_scene("nurumassage-ellie-nova", "2026-02-23")

    def handle(url: str):
        if "/hash/" in url:
            return None, "HTTP 404"
        if "?" in url:
            return {"data": [search_item]}, ""
        return {"data": _api_data("detail-only", "scenes", title="Detail Only")}, ""

    client = DetailSpyTheporndbClient(handle)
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
    assert [url for url in client.urls if "?" in url] == [SCENE_QUERY_URLS[0]]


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
async def test_theporndb_crawler_continues_search_when_first_query_has_no_match(monkeypatch: pytest.MonkeyPatch):
    """首个查询有结果但未匹配时，应继续尝试后续更宽的关键词，而不是直接判失败。"""
    monkeypatch.setattr(oshash, "oshash", lambda file_path: "fakehash")
    old_token = manager.config.theporndb_api_token
    old_switch_on = list(manager.config.switch_on)
    manager.config.theporndb_api_token = "token"
    manager.config.switch_on = [switch for switch in manager.config.switch_on if switch != Switch.THEPORNDB_NO_HASH]
    matched_item = _series_scene("nurumassage-ellie-nova", "2026-02-23")

    def handle(url: str):
        if "/hash/" in url:
            return None, "HTTP 404"
        if url == SCENE_QUERY_URLS[0]:
            return _mismatched_search_result(), ""
        if url == SCENE_QUERY_URLS[1]:
            return {"data": [matched_item]}, ""
        return {"data": []}, ""

    client = RecordingTheporndbClient({"data": []})
    client.set_handler(handle)
    try:
        crawler = TheporndbCrawler(client=client)
        res = await crawler.run(_file_input())
    finally:
        manager.config.theporndb_api_token = old_token
        manager.config.switch_on = old_switch_on

    assert res.debug_info.error is None
    assert res.data is not None
    assert res.data.title == "Ellie Nova"
    assert [url for url in client.urls if "?" in url] == SCENE_QUERY_URLS[:2]


@pytest.mark.asyncio
async def test_theporndb_crawler_tries_more_queries_when_earlier_ones_are_empty(monkeypatch: pytest.MonkeyPatch):
    """前几个查询无结果时，依次放宽到站点+标题、仅站点，并继续到 movies."""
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
    assert search_urls[:4] == SCENE_QUERY_URLS
    assert search_urls[4:8] == [url.replace("/scenes?", "/movies?") for url in SCENE_QUERY_URLS]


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


@pytest.mark.asyncio
async def test_theporndb_crawler_uses_phash_when_name_queries_fail(monkeypatch: pytest.MonkeyPatch):
    """文件名查询全部失败时，用感知哈希兜底命中。"""
    monkeypatch.setattr(oshash, "oshash", lambda file_path: "fakehash")
    monkeypatch.setattr(
        "mdcx.crawlers.theporndb.compute_video_phash",
        lambda file_path: ("0123456789abcdef", 7200),
    )
    old_token = manager.config.theporndb_api_token
    old_switch_on = list(manager.config.switch_on)
    manager.config.theporndb_api_token = "token"
    manager.config.switch_on = [switch for switch in manager.config.switch_on if switch != Switch.THEPORNDB_NO_HASH]
    phash_scene = _series_scene("phash-scene", "2026-02-23", title="Matched By Hash")
    phash_scene["hashes"] = [{"type": "PHASH", "hash": "0123456789abcdee", "duration": 7200}]

    def handle(url: str):
        if "/hash/" in url:
            return None, "HTTP 404"
        if "hashType=PHASH" in url:
            return {"data": [phash_scene]}, ""
        return {"data": []}, ""

    client = RecordingClient(handle)
    try:
        crawler = TheporndbCrawler(client=client)
        res = await crawler.run(_file_input())
    finally:
        manager.config.theporndb_api_token = old_token
        manager.config.switch_on = old_switch_on

    assert res.debug_info.error is None
    assert res.data is not None
    assert res.data.title == "Matched By Hash"
    assert any("hashType=PHASH" in url for url in client.urls)


@pytest.mark.asyncio
async def test_theporndb_crawler_rejects_phash_mismatch(monkeypatch: pytest.MonkeyPatch):
    """PHASH 距离超过阈值时必须拒绝，不能因为哈希查询有返回就接受。"""
    monkeypatch.setattr(oshash, "oshash", lambda file_path: "fakehash")
    monkeypatch.setattr(
        "mdcx.crawlers.theporndb.compute_video_phash",
        lambda file_path: ("0123456789abcdef", 7200),
    )
    old_token = manager.config.theporndb_api_token
    old_switch_on = list(manager.config.switch_on)
    manager.config.theporndb_api_token = "token"
    manager.config.switch_on = [switch for switch in manager.config.switch_on if switch != Switch.THEPORNDB_NO_HASH]
    phash_scene = _series_scene("wrong-phash", "2026-02-23")
    phash_scene["hashes"] = [{"type": "PHASH", "hash": "ffffffffffffffff", "duration": 7200}]

    def handle(url: str):
        if "/hash/" in url:
            return None, "HTTP 404"
        if "hashType=PHASH" in url:
            return {"data": [phash_scene]}, ""
        return {"data": []}, ""

    client = RecordingClient(handle)
    try:
        crawler = TheporndbCrawler(client=client)
        res = await crawler.run(_file_input())
    finally:
        manager.config.theporndb_api_token = old_token
        manager.config.switch_on = old_switch_on

    assert res.debug_info.error is not None
    assert res.data is None


@pytest.mark.asyncio
async def test_theporndb_crawler_computes_phash_once_per_file(monkeypatch: pytest.MonkeyPatch):
    """scenes 失败后 movies 复用同一份感知哈希，不重复抽帧。"""
    monkeypatch.setattr(oshash, "oshash", lambda file_path: "fakehash")
    calls: list[str] = []

    def fake_phash(file_path: str):
        calls.append(file_path)
        return "0123456789abcdef", 7200

    monkeypatch.setattr("mdcx.crawlers.theporndb.compute_video_phash", fake_phash)
    old_token = manager.config.theporndb_api_token
    old_switch_on = list(manager.config.switch_on)
    manager.config.theporndb_api_token = "token"
    manager.config.switch_on = [switch for switch in manager.config.switch_on if switch != Switch.THEPORNDB_NO_HASH]

    def handle(url: str):
        if "/hash/" in url:
            return None, "HTTP 404"
        return {"data": []}, ""

    client = RecordingClient(handle)
    try:
        crawler = TheporndbCrawler(client=client)
        res = await crawler.run(_file_input())
    finally:
        manager.config.theporndb_api_token = old_token
        manager.config.switch_on = old_switch_on

    assert res.debug_info.error is not None
    assert calls == ["D:/Code/Personal/daiguaxiao/nurumassage.26.02.23.ellie.nova.mp4"]
    assert len([url for url in client.urls if "hashType=PHASH" in url]) == 2


@pytest.mark.asyncio
async def test_theporndb_crawler_movies_respect_no_hash_switch(monkeypatch: pytest.MonkeyPatch):
    """勾选「不使用Hash值匹配数据」后，movies 分支也不再请求 /hash/ 或 PHASH。"""
    monkeypatch.setattr(oshash, "oshash", lambda file_path: "fakehash")
    old_token = manager.config.theporndb_api_token
    old_switch_on = list(manager.config.switch_on)
    manager.config.theporndb_api_token = "token"
    manager.config.switch_on = [*manager.config.switch_on, Switch.THEPORNDB_NO_HASH]

    def handle(url: str):
        if "/hash/" in url or "hashType=PHASH" in url:
            # 若误发哈希请求会返回命中数据，用于抓回归
            return {"data": _api_data("by-hash", "movies", title="Hash Should Not Be Used")}, ""
        return {"data": []}, ""

    client = RecordingClient(handle)
    try:
        crawler = TheporndbCrawler(client=client)
        res = await crawler.run(_file_input())
    finally:
        manager.config.theporndb_api_token = old_token
        manager.config.switch_on = old_switch_on

    assert res.debug_info.error is not None
    assert res.data is None
    assert not any("/hash/" in url or "hashType=PHASH" in url for url in client.urls)


@pytest.mark.asyncio
async def test_theporndb_crawler_movies_uses_hash_when_switch_off(monkeypatch: pytest.MonkeyPatch):
    """未勾选该开关时，movies 仍可通过 oshash 命中。"""
    monkeypatch.setattr(oshash, "oshash", lambda file_path: "fakehash")
    old_token = manager.config.theporndb_api_token
    old_switch_on = list(manager.config.switch_on)
    manager.config.theporndb_api_token = "token"
    manager.config.switch_on = [switch for switch in manager.config.switch_on if switch != Switch.THEPORNDB_NO_HASH]

    def handle(url: str):
        if url == "https://api.theporndb.net/movies/hash/fakehash":
            return {"data": _api_data("movie-hash", "movies", title="Movie By Hash")}, ""
        if "/hash/" in url:
            return None, "HTTP 404"
        if "?" in url:
            return {"data": []}, ""
        return None, "HTTP 404"

    client = RecordingClient(handle)
    try:
        crawler = TheporndbCrawler(client=client)
        res = await crawler.run(_file_input())
    finally:
        manager.config.theporndb_api_token = old_token
        manager.config.switch_on = old_switch_on

    assert res.debug_info.error is None
    assert res.data is not None
    assert res.data.title == "Movie By Hash"
    assert any("/movies/hash/fakehash" in url for url in client.urls)


def test_select_phash_match_prefers_clear_distance():
    scene = {
        "slug": "hash-scene",
        "title": "Hash Scene",
        "hashes": [{"type": "PHASH", "hash": "0123456789abcdee", "duration": 7200}],
    }
    matched = select_phash_match([scene], "0123456789abcdef", 7200, "scenes")
    assert matched is not None
    assert matched[0] == "https://api.theporndb.net/scenes/hash-scene"


def test_site_matches_ignores_generic_word_as_site_evidence():
    item = {"site": {"name": "DBM Video", "short_name": "dbmv"}}
    assert _site_matches(item, "video") is False
    assert _site_matches(item, "dbm") is True
