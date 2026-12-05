from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from mdcx.config.enums import EmbyAction
from mdcx.config.manager import manager
from mdcx.models.emby import EMbyActressInfo
from mdcx.tools import emby_actor_info, tmdb_actor
from mdcx.tools.actress_db import ActressDB


@pytest.mark.asyncio
async def test_tmdb_search_validates_alias_before_returning_person(monkeypatch: pytest.MonkeyPatch):
    calls = []

    async def fake_get_json(path, params):
        calls.append((path, params))
        if path == "/search/person":
            return {"results": [{"id": 42, "name": "夢乃あいか"}]}, ""
        return {
            "id": 42,
            "name": "夢乃あいか",
            "also_known_as": ["Yumeno Aika"],
            "external_ids": {"imdb_id": "nm123"},
            "images": {"profiles": [{"file_path": "/profile.jpg"}]},
        }, ""

    monkeypatch.setattr(manager.config, "tmdb_api_key", "test-key")
    monkeypatch.setattr(
        tmdb_actor.resources,
        "get_actor_data",
        lambda _name: {
            "jp": "夢乃あいか",
            "zh_cn": "梦乃爱华",
            "zh_tw": "夢乃愛華",
            "keyword": ["夢乃あいか", "梦乃爱华"],
        },
    )
    monkeypatch.setattr(tmdb_actor, "_get_json", fake_get_json)

    result, error = await tmdb_actor.get_tmdb_actor_data("梦乃爱华", [EmbyAction.ACTOR_INFO_ZH_CN])

    assert error == ""
    assert result["id"] == 42
    assert calls[0][0] == "/search/person"
    assert calls[0][1]["query"] == "夢乃あいか"
    assert calls[1][0] == "/person/42"


@pytest.mark.asyncio
async def test_tmdb_search_rejects_unmatched_same_name_candidate(monkeypatch: pytest.MonkeyPatch):
    async def fake_get_json(path, _params):
        if path == "/search/person":
            return {"results": [{"id": 7, "name": "Other Person"}]}, ""
        return {"id": 7, "name": "Other Person", "also_known_as": []}, ""

    monkeypatch.setattr(manager.config, "tmdb_api_key", "test-key")
    monkeypatch.setattr(
        tmdb_actor.resources,
        "get_actor_data",
        lambda name: {
            "jp": name,
            "zh_cn": name,
            "zh_tw": name,
            "keyword": [name],
        },
    )
    monkeypatch.setattr(tmdb_actor, "_get_json", fake_get_json)

    result, error = await tmdb_actor.get_tmdb_actor_data("演员甲", [])

    assert result is None
    assert "没有精确匹配" in error


def test_tmdb_merge_fills_missing_fields_and_preserves_existing_values():
    actor = EMbyActressInfo(name="演员甲", server_id="server", id="person")
    actor.overview = "手工简介"
    actor.birthday = "2000-01-02"
    actor.year = "2000"
    actor.locations = ["日本·东京"]
    actor.provider_ids["Tmdb"] = "old-id"

    messages = tmdb_actor.merge_tmdb_actor_data(
        actor,
        {
            "id": 12,
            "birthday": "1999-01-01",
            "place_of_birth": "Osaka, Japan",
            "biography": "TMDb biography",
            "external_ids": {"imdb_id": "nm1", "twitter_id": "actor1", "instagram_id": "actor1"},
        },
    )

    assert actor.overview == "手工简介"
    assert actor.birthday == "2000-01-02"
    assert actor.locations == ["日本·东京"]
    assert actor.provider_ids["Tmdb"] == "old-id"
    assert actor.provider_ids["Imdb"] == "nm1"
    assert actor.provider_ids["Twitter"] == "actor1"
    assert "人物简介已补充" not in messages


def test_tmdb_merge_fills_empty_actor_fields():
    actor = EMbyActressInfo(name="演员甲", server_id="server", id="person")
    messages = tmdb_actor.merge_tmdb_actor_data(
        actor,
        {
            "id": 12,
            "birthday": "1994-08-26",
            "place_of_birth": "Saitama, Japan",
            "biography": "Japanese actor biography",
            "external_ids": {"imdb_id": "nm1", "twitter_id": "actor1"},
        },
    )

    assert actor.birthday == "1994-08-26"
    assert actor.year == "1994"
    assert actor.locations == ["日本·Saitama"]
    assert actor.overview == "Japanese actor biography"
    assert actor.provider_ids == {"Tmdb": "12", "Imdb": "nm1", "Twitter": "actor1"}
    assert messages


def test_tmdb_profile_path_uses_actor_portrait_only():
    assert tmdb_actor.get_tmdb_profile_path({"profile_path": "/actor.jpg"}) == "/actor.jpg"
    assert tmdb_actor.get_tmdb_profile_path({"images": {"profiles": [{"file_path": "/portrait.jpg"}]}}) == (
        "/portrait.jpg"
    )


def test_preserve_existing_actor_fields_before_source_enrichment():
    actor = EMbyActressInfo(name="演员甲", server_id="server", id="person")
    emby_actor_info._preserve_existing_actor_fields(
        actor,
        {
            "PremiereDate": "1995-03-04T00:00:00.0000000Z",
            "ProductionYear": 1995,
            "Overview": "Existing overview",
            "Taglines": ["Existing tagline"],
            "Genres": ["Drama"],
            "Tags": ["Existing tag"],
            "ProductionLocations": ["日本·东京"],
            "ProviderIds": {"Tmdb": "123"},
        },
    )

    assert actor.birthday == "1995-03-04"
    assert actor.year == "1995"
    assert actor.overview == "Existing overview"
    assert actor.taglines == ["Existing tagline"]
    assert actor.genres == ["Drama"]
    assert actor.tags == ["Existing tag"]
    assert actor.locations == ["日本·东京"]
    assert actor.provider_ids == {"Tmdb": "123"}


def test_actress_db_uses_parameterized_name_queries_and_preserves_richer_fields(tmp_path):
    import sqlite3

    database = sqlite3.connect(tmp_path / "actress.db")
    database.executescript(
        "create table Names (Name text, Alias text);"
        "create table Info (Href text, Cup text, Height text, Bust text, Waist text, Hip text, "
        "Birthday text, Birthplace text, Account text, CareerPeriod text, Name text);"
    )
    database.execute("insert into Names values (?, ?)", ("Name1", "演员甲"))
    database.execute(
        "insert into Info values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("https://example.test/a", "F", "160", "90", "58", "88", "1990-01-02", "东京", "", "2010-2020", "Name1"),
    )
    ActressDB.DB = database
    actor = EMbyActressInfo(name="演员甲", server_id="server", id="person")
    actor.birthday = "1994-08-26"
    actor.year = "1994"
    actor.locations = ["日本·宫城"]

    try:
        result, message = ActressDB.update_actor_info_from_db(actor)
    finally:
        ActressDB.DB = None
        database.close()

    assert result == 1
    assert "数据库命中" in message
    assert actor.birthday == "1994-08-26"
    assert actor.locations == ["日本·宫城"]
    assert "身高: 160" in actor.tags
    assert tmdb_actor.get_tmdb_profile_path({"images": {"posters": [{"file_path": "/movie.jpg"}]}}) == ""


@pytest.mark.asyncio
async def test_tmdb_profile_photo_is_verified_then_uploaded(monkeypatch: pytest.MonkeyPatch):
    image_buffer = BytesIO()
    Image.new("RGB", (50, 80), color="red").save(image_buffer, format="JPEG")
    uploads = []

    class FakeClient:
        async def get_content(self, url, **_kwargs):
            assert url == "https://image.tmdb.org/t/p/w500/profile.jpg"
            return image_buffer.getvalue(), ""

    class FakeLease:
        async def __aenter__(self):
            return SimpleNamespace(async_client=FakeClient())

        async def __aexit__(self, *_args):
            return None

    async def fake_upload(url, path, max_side):
        uploads.append((url, path.read_bytes(), max_side))
        return True, ""

    monkeypatch.setattr(manager, "acquire_computed", lambda: FakeLease())
    monkeypatch.setattr(emby_actor_info, "_upload_actor_photo", fake_upload)

    success, error = await emby_actor_info._upload_tmdb_profile_photo("/profile.jpg", "http://server/person")

    assert success is True
    assert error == ""
    assert uploads[0][0] == "http://server/person"
    assert uploads[0][2] == emby_actor_info.UPLOAD_FACE_MAX_SIDE
    assert uploads[0][1].startswith(b"\xff\xd8")


@pytest.mark.asyncio
async def test_tmdb_profile_photo_rejects_untrusted_path(monkeypatch: pytest.MonkeyPatch):
    async def unexpected(*_args, **_kwargs):
        raise AssertionError("invalid TMDb image path must not be requested")

    monkeypatch.setattr(emby_actor_info.manager, "acquire_computed", unexpected)
    success, error = await emby_actor_info._upload_tmdb_profile_photo("https://example.com/a.jpg", "upload")
    assert success is False
    assert "无效头像路径" in error


@pytest.mark.asyncio
async def test_tmdb_uses_wikidata_person_id_without_search(monkeypatch: pytest.MonkeyPatch):
    calls: list[str] = []

    async def fake_get_json(path, params):
        calls.append(path)
        return {"id": 2625813, "name": "高橋しょう子", "profile_path": "/p.jpg"}, ""

    monkeypatch.setattr(manager.config, "tmdb_api_key", "test-key")
    monkeypatch.setattr(tmdb_actor, "_get_json", fake_get_json)

    result, error = await tmdb_actor.get_tmdb_actor_data("高橋圣子", [], tmdb_id="2625813")

    assert error == ""
    assert result["id"] == 2625813
    assert calls == ["/person/2625813"]


@pytest.mark.asyncio
async def test_tmdb_search_only_fetches_details_for_name_matches(monkeypatch: pytest.MonkeyPatch):
    detail_calls: list[str] = []

    async def fake_get_json(path, _params):
        if path == "/search/person":
            return {
                "results": [
                    {"id": 1, "name": "Other One"},
                    {"id": 2, "name": "Other Two"},
                    {"id": 3, "name": "夢乃あいか"},
                    {"id": 4, "name": "Other Three"},
                ]
            }, ""
        detail_calls.append(path)
        return {"id": 3, "name": "夢乃あいか", "profile_path": "/p.jpg", "external_ids": {}}, ""

    monkeypatch.setattr(manager.config, "tmdb_api_key", "test-key")
    monkeypatch.setattr(
        tmdb_actor.resources,
        "get_actor_data",
        lambda _name: {"jp": "夢乃あいか", "zh_cn": "梦乃爱华", "zh_tw": "夢乃愛華", "keyword": ["夢乃あいか"]},
    )
    monkeypatch.setattr(tmdb_actor, "_get_json", fake_get_json)

    result, error = await tmdb_actor.get_tmdb_actor_data("梦乃爱华", [])

    assert error == ""
    assert result["id"] == 3
    assert detail_calls == ["/person/3"]


def test_tmdb_merge_skips_partial_birthday():
    actor = EMbyActressInfo(name="演员甲", server_id="server", id="person")
    tmdb_actor.merge_tmdb_actor_data(actor, {"id": 12, "birthday": "1994-08", "external_ids": {}})

    assert actor.birthday == "0000-00-00"
    assert actor.year == "1994"


def test_tmdb_merge_does_not_write_country_only_place():
    actor = EMbyActressInfo(name="演员甲", server_id="server", id="person")
    tmdb_actor.merge_tmdb_actor_data(actor, {"id": 12, "place_of_birth": "Japan", "external_ids": {}})

    assert actor.locations == ["日本"]


@pytest.mark.asyncio
async def test_tmdb_matches_simplified_traditional_variant(monkeypatch: pytest.MonkeyPatch):
    """媒体库里的「高橋圣子」(繁简混写) 要能匹配 TMDb 的「高桥圣子」。"""

    async def fake_get_json(path, _params):
        if path == "/search/person":
            return {"results": [{"id": 2625813, "name": "高桥圣子", "original_name": "高橋しょう子"}]}, ""
        return {"id": 2625813, "name": "高桥圣子", "profile_path": "/p.jpg", "external_ids": {}}, ""

    monkeypatch.setattr(manager.config, "tmdb_api_key", "test-key")
    monkeypatch.setattr(
        tmdb_actor.resources,
        "get_actor_data",
        lambda name: {"keyword": [], "jp": "", "zh_cn": "", "zh_tw": ""},
    )
    monkeypatch.setattr(tmdb_actor, "_get_json", fake_get_json)

    result, error = await tmdb_actor.get_tmdb_actor_data("高橋圣子", [])

    assert error == ""
    assert result["id"] == 2625813


def test_dump_skips_unknown_fields_to_avoid_clearing_server_data():
    actor = EMbyActressInfo(name="演员甲", server_id="server", id="person")
    actor.overview = "简介"
    actor.provider_ids["Tmdb"] = "12"

    payload = actor.dump()

    # 空 Genres/Tags/出生日期不能提交, 否则 Emby 会把服务器已有值清掉
    assert "Genres" not in payload
    assert "Tags" not in payload
    assert "PremiereDate" not in payload
    assert "ProductionYear" not in payload
    assert payload["Overview"] == "简介"
    assert payload["ProviderIds"] == {"Tmdb": "12"}


def test_dump_writes_valid_date_and_tags():
    actor = EMbyActressInfo(name="演员甲", server_id="server", id="person")
    actor.birthday = "1993-05-13"
    actor.year = "1993"
    actor.tags = ["身高: 161"]
    actor.locations = ["日本·东京都"]

    payload = actor.dump()

    assert payload["PremiereDate"] == "1993-05-13"
    assert payload["ProductionYear"] == "1993"
    assert payload["Tags"] == ["身高: 161"]
    assert payload["ProductionLocations"] == ["日本·东京都"]


def test_preserve_existing_actor_fields_reads_emby_tag_items():
    actor = EMbyActressInfo(name="演员甲", server_id="server", id="person")

    emby_actor_info._preserve_existing_actor_fields(
        actor,
        {
            "Overview": "已有简介",
            "TagItems": [{"Name": "罩杯: G", "Id": 3872}, {"Name": "身高: 159"}],
            "PremiereDate": "1993-08-16T00:00:00.0000000Z",
            "ProductionYear": 1993,
        },
    )

    assert actor.tags == ["罩杯: G", "身高: 159"]
    assert actor.birthday == "1993-08-16"
    assert actor.year == "1993"


@pytest.mark.asyncio
async def test_namesake_wiki_hit_keeps_existing_overview(monkeypatch: pytest.MonkeyPatch):
    """维基命中的是同类同名条目时, 不能覆盖服务器已有简介。"""
    actor = {
        "Name": "森川圭",
        "Id": "1",
        "ServerId": "srv",
        "Overview": "无维基百科信息, 从 minnano-av 数据库补全女优信息",
        "Taglines": ["日本AV女优"],
        "ProviderIds": {},
        "ImageTags": {"Primary": "tag"},
    }
    posted: list[dict] = []

    async def fake_list_detail(_actor):
        return actor, ""

    async def fake_search(info):
        info.wiki_av_confirmed = False
        return "https://ja.m.wikipedia.org/wiki/x", "维基命中"

    async def fake_get_detail(_url, _log, info):
        info.overview = "同名电影导演的简介"
        info.taglines = ["日本电影导演"]
        return True, ""

    async def fake_post(url, json_data=None, headers=None, use_proxy=True, **_kw):
        posted.append(json_data)
        return "", ""

    monkeypatch.setattr(manager.config, "tmdb_api_key", "")
    monkeypatch.setattr(manager.config, "use_database", False)
    monkeypatch.setattr(manager.config, "server_type", "emby")
    monkeypatch.setattr(manager.config, "emby_url", "http://127.0.0.1:8922")
    monkeypatch.setattr(manager.config, "api_key", "k")
    monkeypatch.setattr(emby_actor_info, "_get_actor_detail", fake_list_detail)
    monkeypatch.setattr(emby_actor_info, "search_wiki", fake_search)
    monkeypatch.setattr(emby_actor_info, "get_detail", fake_get_detail)
    monkeypatch.setattr(manager.computed.async_client, "post_text", fake_post)

    flag, msg = await emby_actor_info._process_actor_async(actor, [EmbyAction.ACTOR_INFO_MISS])

    assert flag == 0
    assert posted == []
    assert "同类同名条目" in msg


@pytest.mark.asyncio
async def test_confirmed_av_wiki_hit_replaces_database_marker(monkeypatch: pytest.MonkeyPatch):
    """确认是 AV 从业者时, 数据库标记应被维基简介替换。"""
    actor = {
        "Name": "演员甲",
        "Id": "1",
        "ServerId": "srv",
        "Overview": "无维基百科信息, 从 minnano-av 数据库补全女优信息",
        "ProviderIds": {},
        "ImageTags": {"Primary": "tag"},
    }
    posted: list[dict] = []

    async def fake_list_detail(_actor):
        return actor, ""

    async def fake_search(info):
        info.wiki_av_confirmed = True
        return "https://ja.m.wikipedia.org/wiki/x", "维基命中"

    async def fake_get_detail(_url, _log, info):
        info.overview = "维基简介"
        return True, ""

    async def fake_post(url, json_data=None, headers=None, use_proxy=True, **_kw):
        posted.append(json_data)
        return "", ""

    monkeypatch.setattr(manager.config, "tmdb_api_key", "")
    monkeypatch.setattr(manager.config, "use_database", False)
    monkeypatch.setattr(manager.config, "server_type", "emby")
    monkeypatch.setattr(manager.config, "emby_url", "http://127.0.0.1:8922")
    monkeypatch.setattr(manager.config, "api_key", "k")
    monkeypatch.setattr(emby_actor_info, "_get_actor_detail", fake_list_detail)
    monkeypatch.setattr(emby_actor_info, "search_wiki", fake_search)
    monkeypatch.setattr(emby_actor_info, "get_detail", fake_get_detail)
    monkeypatch.setattr(manager.computed.async_client, "post_text", fake_post)

    flag, _msg = await emby_actor_info._process_actor_async(actor, [EmbyAction.ACTOR_INFO_MISS])

    assert flag & 1
    assert posted and posted[0]["Overview"] == "维基简介"
