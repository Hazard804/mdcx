import base64
from io import BytesIO
from urllib.parse import parse_qs, urlparse

import pytest
from PIL import Image

from mdcx.config.manager import manager
from mdcx.tools import emby_actor_image


@pytest.mark.asyncio
async def test_upload_actor_photo_uses_base64_body_for_emby(monkeypatch: pytest.MonkeyPatch, tmp_path):
    captured: dict = {}
    pic_path = tmp_path / "actor.jpg"
    Image.new("RGB", (200, 300), (10, 20, 30)).save(pic_path, format="JPEG")

    async def fake_post_content(url: str, *, data=None, headers=None, use_proxy=True, **kwargs):
        captured["url"] = url
        captured["data"] = data
        captured["headers"] = headers
        captured["use_proxy"] = use_proxy
        return b"", ""

    monkeypatch.setattr(manager.config, "server_type", "emby")
    monkeypatch.setattr(manager.computed.async_client, "post_content", fake_post_content)
    monkeypatch.setattr(emby_actor_image.signal, "show_log_text", lambda text: None)

    result, error = await emby_actor_image._upload_actor_photo(
        "http://127.0.0.1:8096/emby/Items/1/Images/Primary?api_key=test-token", pic_path, 600
    )

    assert result is True
    assert error == ""
    # 上传内容统一是重新编码后的 JPEG 的 base64, 尺寸在上限内保持不变
    with Image.open(BytesIO(base64.b64decode(captured["data"]))) as image:
        assert image.format == "JPEG"
        assert image.size == (200, 300)
    assert captured["headers"] == {"Content-Type": "image/jpeg"}
    assert captured["use_proxy"] is False


@pytest.mark.asyncio
async def test_get_emby_actor_list_uses_jellyfin_actor_endpoint(monkeypatch: pytest.MonkeyPatch):
    captured: dict = {}

    async def fake_get_json(url: str, *, headers=None, use_proxy=True, **kwargs):
        captured["url"] = url
        captured["headers"] = headers
        captured["use_proxy"] = use_proxy
        return {"Items": [{"Name": "演员A"}]}, ""

    monkeypatch.setattr(manager.config, "server_type", "jellyfin")
    monkeypatch.setattr(manager.config, "emby_url", "http://127.0.0.1:8096")
    monkeypatch.setattr(manager.config, "api_key", "secret-token")
    monkeypatch.setattr(manager.config, "user_id", "user-1")
    monkeypatch.setattr(manager.computed.async_client, "get_json", fake_get_json)
    monkeypatch.setattr(emby_actor_image.signal, "show_log_text", lambda text: None)

    actor_list = await emby_actor_image._get_emby_actor_list()

    parsed = urlparse(captured["url"])
    query = parse_qs(parsed.query)

    assert actor_list == [{"Name": "演员A"}]
    assert parsed.scheme == "http"
    assert parsed.netloc == "127.0.0.1:8096"
    assert parsed.path == "/Persons"
    assert query["personTypes"] == ["Actor"]
    assert query["fields"] == [",".join(emby_actor_image.JELLYFIN_PERSON_FIELDS)]
    assert query["enableImages"] == ["true"]
    assert query["userId"] == ["user-1"]
    assert "api_key" not in query
    assert "ApiKey" not in query
    assert captured["headers"] == {"Authorization": 'MediaBrowser Token="secret-token"'}
    assert captured["use_proxy"] is False


@pytest.mark.asyncio
async def test_upload_actor_photo_uses_base64_body_for_jellyfin(monkeypatch: pytest.MonkeyPatch, tmp_path):
    captured: dict = {}
    pic_path = tmp_path / "actor.jpg"
    Image.new("RGB", (200, 300), (10, 20, 30)).save(pic_path, format="JPEG")

    async def fake_post_content(url: str, *, data=None, headers=None, use_proxy=True, **kwargs):
        captured["url"] = url
        captured["data"] = data
        captured["headers"] = headers
        captured["use_proxy"] = use_proxy
        return b"", ""

    monkeypatch.setattr(manager.config, "server_type", "jellyfin")
    monkeypatch.setattr(manager.config, "api_key", "secret-token")
    monkeypatch.setattr(manager.computed.async_client, "post_content", fake_post_content)
    monkeypatch.setattr(emby_actor_image.signal, "show_log_text", lambda text: None)

    result, error = await emby_actor_image._upload_actor_photo(
        "http://127.0.0.1:8096/Items/1/Images/Primary", pic_path, 600
    )

    assert result is True
    assert error == ""
    with Image.open(BytesIO(base64.b64decode(captured["data"]))) as image:
        assert image.format == "JPEG"
        assert image.size == (200, 300)
    assert captured["headers"] == {
        "Content-Type": "image/jpeg",
        "Authorization": 'MediaBrowser Token="secret-token"',
    }
    assert captured["use_proxy"] is False


@pytest.mark.asyncio
async def test_get_actor_detail_reuses_jellyfin_list_payload(monkeypatch: pytest.MonkeyPatch):
    actor = {
        "Name": "演员A",
        "Id": "1",
        "ServerId": "server-1",
        "Overview": "",
        "ProviderIds": {},
        "ProductionLocations": [],
        "Taglines": [],
        "Genres": [],
        "Tags": [],
    }

    async def fake_get_json(*args, **kwargs):
        raise AssertionError("Jellyfin 演员详情不应再次请求 /Persons/{name}")

    monkeypatch.setattr(manager.config, "server_type", "jellyfin")
    monkeypatch.setattr(manager.computed.async_client, "get_json", fake_get_json)

    result, error = await emby_actor_image._get_actor_detail(actor)

    assert result is actor
    assert error == ""


def test_generate_server_url_uses_new_jellyfin_endpoints(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(manager.config, "server_type", "jellyfin")
    monkeypatch.setattr(manager.config, "emby_url", "http://127.0.0.1:8096/")
    monkeypatch.setattr(manager.config, "api_key", "legacy-key-should-not-appear")
    monkeypatch.setattr(manager.config, "user_id", "user-1")

    homepage, actor_person, pic_url, backdrop_url, backdrop_url_0, update_url = emby_actor_image._generate_server_url(
        {"Name": "梦乃 爱华", "Id": "item-1", "ServerId": "server-1"}
    )

    assert homepage == "http://127.0.0.1:8096/web/index.html#!/details?id=item-1&serverId=server-1"
    assert actor_person.startswith("http://127.0.0.1:8096/Persons/")
    assert "%E6%A2%A6%E4%B9%83%20%E7%88%B1%E5%8D%8E" in actor_person
    assert actor_person.endswith("?userId=user-1")
    assert pic_url == "http://127.0.0.1:8096/Items/item-1/Images/Primary"
    assert backdrop_url == "http://127.0.0.1:8096/Items/item-1/Images/Backdrop"
    assert backdrop_url_0 == "http://127.0.0.1:8096/Items/item-1/Images/Backdrop/0"
    assert update_url == "http://127.0.0.1:8096/Items/item-1"
    assert "api_key" not in actor_person
    assert "api_key" not in pic_url
    assert "api_key" not in backdrop_url
    assert "api_key" not in backdrop_url_0
    assert "api_key" not in update_url


@pytest.mark.asyncio
async def test_get_emby_actor_list_pages_and_requests_detail_fields(monkeypatch: pytest.MonkeyPatch):
    """Emby 列表必须分页并带 Fields, 否则要么一次 90MB, 要么每个演员再请求一次详情。"""
    urls: list[str] = []

    async def fake_get_json(url: str, *, headers=None, use_proxy=True, **kwargs):
        urls.append(url)
        start = int(parse_qs(urlparse(url).query)["StartIndex"][0])
        page = [{"Name": f"演员{start + 1}", "Id": str(start + 1)}, {"Name": f"演员{start + 2}", "Id": str(start + 2)}]
        if start >= 2:
            page = [{"Name": "演员3", "Id": "3"}]
        return {"Items": page, "TotalRecordCount": 3}, ""

    monkeypatch.setattr(manager.config, "server_type", "emby")
    monkeypatch.setattr(manager.config, "emby_url", "http://127.0.0.1:8922")
    monkeypatch.setattr(manager.config, "api_key", "secret-token")
    monkeypatch.setattr(manager.config, "user_id", "")
    monkeypatch.setattr(emby_actor_image, "ACTOR_LIST_PAGE_SIZE", 2)
    monkeypatch.setattr(manager.computed.async_client, "get_json", fake_get_json)
    monkeypatch.setattr(emby_actor_image.signal, "show_log_text", lambda text: None)

    actor_list = await emby_actor_image._get_emby_actor_list()

    assert [item["Name"] for item in actor_list] == ["演员1", "演员2", "演员3"]
    assert len(urls) == 2
    query = parse_qs(urlparse(urls[0]).query)
    assert query["Fields"][0] == ",".join(
        emby_actor_image.PERSON_DETAIL_FIELDS + emby_actor_image.EMBY_EXTRA_PERSON_FIELDS
    )
    assert query["Limit"] == ["2"]
    assert query["StartIndex"] == ["0"]
    assert query["api_key"] == ["secret-token"]


@pytest.mark.asyncio
async def test_get_actor_detail_reuses_emby_list_payload(monkeypatch: pytest.MonkeyPatch):
    actor = {"Name": "演员A", "Id": "1", "Overview": "", "ProviderIds": {}, "Taglines": []}

    async def fake_get_json(*args, **kwargs):
        raise AssertionError("列表已带字段时不应再请求演员详情")

    monkeypatch.setattr(manager.config, "server_type", "emby")
    monkeypatch.setattr(manager.computed.async_client, "get_json", fake_get_json)

    result, error = await emby_actor_image._get_actor_detail(actor)

    assert result is actor
    assert error == ""
