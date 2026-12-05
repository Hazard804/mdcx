import bs4
import pytest

from mdcx.config.enums import EmbyAction
from mdcx.config.manager import manager
from mdcx.models.emby import EMbyActressInfo
from mdcx.tools import wiki


def _claim(value):
    return [{"mainsnak": {"datavalue": {"value": value}}}]


def _entity(**claims):
    return {"claims": claims, "descriptions": {}, "sitelinks": {}}


@pytest.mark.asyncio
async def test_wikidata_claims_fill_fields_missing_from_html(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(manager.config, "emby_on", [EmbyAction.ACTOR_INFO_ZH_CN])
    monkeypatch.setattr(manager.config, "use_database", False)

    async def fake_label(_qid: str) -> str:
        return "東京都"

    monkeypatch.setattr(wiki, "_get_birthplace_label", fake_label)
    actor = EMbyActressInfo(name="高橋しょう子", server_id="", id="")
    entity = _entity(
        P569=_claim({"time": "+1993-05-13T00:00:00Z", "precision": 11}),
        P19=_claim({"id": "Q11751"}),
        P2048=_claim({"amount": "+161", "unit": "http://www.wikidata.org/entity/Q174728"}),
    )

    await wiki._apply_wikidata_claims(actor, entity)

    assert actor.birthday == "1993-05-13"
    assert actor.year == "1993"
    assert actor.locations == ["日本·东京都"]
    assert "身高: 161" in actor.tags


@pytest.mark.asyncio
async def test_wikidata_claims_keep_existing_values(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(manager.config, "emby_on", [EmbyAction.ACTOR_INFO_ZH_CN])
    monkeypatch.setattr(manager.config, "use_database", True)
    actor = EMbyActressInfo(name="演员甲", server_id="", id="")
    actor.birthday = "1990-01-02"
    actor.year = "1990"
    actor.locations = ["日本·宫城县"]

    async def unexpected(_qid: str) -> str:
        raise AssertionError("已有出生地时不应再查 P19 标签")

    monkeypatch.setattr(wiki, "_get_birthplace_label", unexpected)
    actor.tags.append("身高: 158")

    await wiki._apply_wikidata_claims(
        actor,
        _entity(
            P569=_claim({"time": "+1993-05-13T00:00:00Z", "precision": 11}),
            P19=_claim({"id": "Q11751"}),
            P2048=_claim({"amount": "+161", "unit": "http://www.wikidata.org/entity/Q174728"}),
        ),
    )

    assert actor.birthday == "1990-01-02"
    assert actor.locations == ["日本·宫城县"]
    assert actor.tags == ["身高: 158"]


def test_wikidata_birth_ignores_year_only_precision():
    birthday, year = wiki._wikidata_birth(_entity(P569=_claim({"time": "+1993-00-00T00:00:00Z", "precision": 9})))
    assert birthday == ""
    assert year == "1993"


def test_personal_profile_tolerates_mismatched_cells(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(manager.config, "emby_on", [])
    html = """
    <div class="mw-parser-output">
      <table class="infobox">
        <tr><th scope="row">出生</th><td>1993年8月16日<span class="bday">1993-08-16</span></td></tr>
        <tr><th scope="row">出身地</th><td colspan="2">神奈川県</td></tr>
        <tr><td>没有 key 的行</td><td>x</td></tr>
        <tr><th scope="row">身長</th><td>159 cm</td></tr>
      </table>
    </div>
    """
    actor_output = bs4.BeautifulSoup(html, "lxml").find(class_="mw-parser-output")
    assert isinstance(actor_output, bs4.Tag)
    actor = EMbyActressInfo(name="演员甲", server_id="", id="")

    overview = wiki._process_personal_profile(actor_output, actor, "", "https://example.test", False, [])

    assert "出生: 1993年8月16日" in overview
    assert "身長: 159 cm" in overview
    assert "没有 key 的行" not in overview
    assert actor.birthday == "1993-08-16"
    assert actor.locations == ["日本·神奈川県"]


@pytest.mark.asyncio
async def test_search_wiki_batches_candidates_into_one_entity_request(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(wiki.resources, "get_actor_data", lambda name: {"has_name": False, "jp": name, "zh_tw": ""})
    requested: list[list[str]] = []

    async def fake_candidates(_name: str):
        return [("Q1", "日本のAV女優"), ("Q2", "日本のAV女優")], ""

    async def fake_entities(ids: list[str]):
        requested.append(list(ids))
        empty = {"claims": {}, "descriptions": {}, "sitelinks": {}}
        return {
            "Q1": empty,
            "Q2": {
                "claims": {},
                "descriptions": {},
                "sitelinks": {"jawiki": {"url": "https://ja.wikipedia.org/wiki/X"}},
            },
        }, ""

    monkeypatch.setattr(wiki, "_search_wiki_candidates", fake_candidates)
    monkeypatch.setattr(wiki, "_get_wikidata_entities", fake_entities)
    actor = EMbyActressInfo(name="演员甲", server_id="", id="")

    url, _msg = await wiki.search_wiki(actor)

    assert requested == [["Q1", "Q2"]]
    assert url == "https://ja.m.wikipedia.org/wiki/X"
    assert actor.taglines == ["日本のAV女優"]


@pytest.mark.asyncio
async def test_search_wiki_does_not_leave_stale_tagline_when_no_candidate_matches(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(wiki.resources, "get_actor_data", lambda name: {"has_name": False, "jp": name, "zh_tw": ""})

    async def fake_candidates(_name: str):
        return [("Q1", "日本のAV監督")], ""

    async def fake_entities(_ids: list[str]):
        return {"Q1": {"claims": {}, "descriptions": {}, "sitelinks": {}}}, ""

    monkeypatch.setattr(wiki, "_search_wiki_candidates", fake_candidates)
    monkeypatch.setattr(wiki, "_get_wikidata_entities", fake_entities)
    actor = EMbyActressInfo(name="演员甲", server_id="", id="")

    url, _msg = await wiki.search_wiki(actor)

    assert url is None
    assert actor.taglines == []


@pytest.mark.asyncio
async def test_provider_ids_do_not_abort_when_some_claims_are_missing(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(manager.config, "emby_on", [EmbyAction.ACTOR_INFO_JA])
    entity = {
        "claims": {"P9781": _claim("1034355")},
        "descriptions": {},
        "sitelinks": {"jawiki": {"url": "https://ja.wikipedia.org/wiki/Y"}},
    }
    actor = EMbyActressInfo(name="演员甲", server_id="", id="")

    url, msg = await wiki.handle_search_res(entity, "Q1", actor, "")

    assert url == "https://ja.m.wikipedia.org/wiki/Y"
    assert actor.provider_ids == {"Fanza": "1034355"}
    assert "actress.dmm.co.jp/-/detail/=/actress_id=1034355" in msg


def test_personal_profile_expands_nested_measurement_table(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(manager.config, "emby_on", [])
    html = """
    <div class="mw-parser-output">
      <table class="infobox">
        <tr><th scope="row">身長 / 体重</th><td>159cm/ 40kg</td></tr>
        <tr><th scope="row">単位換算</th><td>
          <table>
            <tr><th scope="row">身長 / 体重</th><td>5ft3in/ 88lb</td></tr>
            <tr><th scope="row">スリーサイズ</th><td>35 - 22 - 33 in</td></tr>
          </table>
        </td></tr>
      </table>
    </div>
    """
    actor_output = bs4.BeautifulSoup(html, "lxml").find(class_="mw-parser-output")
    assert isinstance(actor_output, bs4.Tag)

    overview = wiki._process_personal_profile(
        actor_output, EMbyActressInfo(name="演员甲", server_id="", id=""), "", "url", True, []
    )

    assert "身長 / 体重: 5ft3in/ 88lb" in overview
    assert "スリーサイズ: 35 - 22 - 33 in" in overview
    assert "単位換算:" not in overview


def test_birth_and_location_are_fill_only(monkeypatch: pytest.MonkeyPatch):
    """服务器/数据库已有生日与出生地时, 维基不能覆盖(实测被同名导演改掉过生日)。"""
    monkeypatch.setattr(manager.config, "emby_on", [])
    actor = EMbyActressInfo(name="森川圭", server_id="", id="")
    actor.birthday = "1984-05-28"
    actor.year = "1984"
    actor.locations = ["日本·神奈川县"]

    wiki._process_birth_info("出生", "1964年5月3日", actor)
    wiki._process_location_info("出身地", "京都府", actor, False, [])

    assert actor.birthday == "1984-05-28"
    assert actor.locations == ["日本·神奈川县"]


def test_av_identity_requires_av_marker():
    assert wiki._is_av_identity({"claims": {"P9781": _claim("1034355")}}, "") is True
    assert wiki._is_av_identity({}, "Japanese AV actress") is True
    assert wiki._is_av_identity({}, "Japanese film director") is False
    assert wiki._is_av_identity({}, "Japanese voice actor") is False
