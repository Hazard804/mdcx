import base64
import json
import os
from io import BytesIO

import pytest
from PIL import Image

from mdcx.config.enums import EmbyAction
from mdcx.config.manager import manager
from mdcx.config.resources import resources
from mdcx.tools import emby_actor_image as module
from mdcx.tools.emby_actor_image import (
    _cache_is_fresh,
    _encode_upload_payload,
    _find_gfriends_photo,
    _flatten_filetree,
    _looks_like_non_actress,
    _normalize_repo_url,
    _PhotoContext,
    _process_actor_photo,
    _update_emby_actor_photo_execute,
)


class _FakeClient:
    def __init__(self, events: list[tuple[str, str]], upload_ok: bool = True):
        self.events = events
        self.upload_ok = upload_ok

    async def request(self, method: str, url: str, **_kwargs):
        self.events.append((method, url))
        return object(), ""

    async def get_content(self, url: str, **_kwargs):
        return b"fake", ""

    async def post_content(self, url: str, **_kwargs):
        self.events.append(("POST", url))
        return (b"ok", "") if self.upload_ok else (None, "boom")


class _FakeComputed:
    def __init__(self, client: _FakeClient):
        self.async_client = client


class _FakeLease:
    def __init__(self, client: _FakeClient):
        self._client = client

    async def __aenter__(self):
        return _FakeComputed(self._client)

    async def __aexit__(self, *_args):
        return False


@pytest.fixture
def photo_env(monkeypatch, tmp_path):
    logs: list[str] = []
    monkeypatch.setattr(manager.config, "server_type", "emby")
    monkeypatch.setattr(manager.config, "emby_url", "http://127.0.0.1:8096")
    monkeypatch.setattr(manager.config, "api_key", "test-key")
    monkeypatch.setattr(manager.config, "user_id", "")
    monkeypatch.setattr(resources, "u", lambda relative: tmp_path / str(relative))
    monkeypatch.setattr(module.signal, "show_log_text", logs.append)
    monkeypatch.setattr(module.signal, "show_traceback_log", logs.append)
    return type("Env", (), {"logs": logs, "tmp": tmp_path})()


def _make_context(tmp_path, events, upload_ok=True, emby_on=None) -> _PhotoContext:
    return _PhotoContext(
        emby_on=emby_on or [],
        local_data={},
        net_data={},
        actor_folder=tmp_path / "actor",
        sem_download=module.asyncio.Semaphore(2),
        sem_upload=module.asyncio.Semaphore(2),
        sem_graphis=module.asyncio.Semaphore(1),
        list_has_backdrop=False,
    )


def _make_jpeg(path, size=(300, 450)) -> None:
    Image.new("RGB", size, (120, 90, 60)).save(path, format="JPEG")


@pytest.mark.asyncio
async def test_local_library_photo_does_not_crash_and_uploads_both(photo_env, monkeypatch):
    """回归: 本地头像库给的是文件路径, 老实现会把 str 当 Path 用, 在 with_name 上崩掉。"""
    source = photo_env.tmp / "本地库" / "演员甲.jpg"
    source.parent.mkdir(parents=True)
    _make_jpeg(source)

    events: list[tuple[str, str]] = []
    monkeypatch.setattr(manager, "acquire_computed", lambda: _FakeLease(_FakeClient(events)))
    monkeypatch.setattr(module, "cut_pic", lambda _path: None)

    await _update_emby_actor_photo_execute(
        [{"Name": "演员甲", "Id": "1", "ServerId": "s1", "ImageTags": {}, "BackdropImageTags": []}],
        {"演员甲.jpg": source},
    )

    posts = [url for method, url in events if method == "POST"]
    assert len(posts) == 2
    assert posts[0].endswith("/emby/Items/1/Images/Primary?api_key=test-key")
    assert posts[1].endswith("/emby/Items/1/Images/Backdrop?api_key=test-key")
    # 用户的本地头像库不应该被裁剪或塞进背景图
    assert not (source.parent / "演员甲-big.jpg").exists()


@pytest.mark.asyncio
async def test_backdrop_cleanup_runs_after_upload(photo_env, monkeypatch):
    """回归: 老实现先删光背景再上传, 上传一失败演员会连原有背景一起丢。"""
    pic = photo_env.tmp / "actor.jpg"
    _make_jpeg(pic)
    events: list[tuple[str, str]] = []
    client = _FakeClient(events, upload_ok=False)

    async def fake_upload(url, _path, _max_side=0):
        events.append(("UPLOAD", url))
        return (False, "boom") if "/Backdrop" in url else (True, "")

    monkeypatch.setattr(manager, "acquire_computed", lambda: _FakeLease(client))
    monkeypatch.setattr(module, "_upload_actor_photo", fake_upload)

    ok, _err = await module._upload_backdrop(
        {"BackdropImageTags": ["old1", "old2"]},
        "http://127.0.0.1:8096/emby/Items/1/Images/Backdrop?api_key=k",
        "http://127.0.0.1:8096/emby/Items/1/Images/Backdrop/0?api_key=k",
        pic,
    )

    assert ok is False
    deletes = [index for index, (method, _url) in enumerate(events) if method == "DELETE"]
    uploads = [index for index, (method, _url) in enumerate(events) if method == "UPLOAD"]
    assert uploads, "应当尝试过上传"
    assert all(index > uploads[-1] for index in deletes), "旧背景只能在追加成功后清理"


@pytest.mark.asyncio
async def test_missing_backdrop_is_filled_without_reuploading_photo(photo_env, monkeypatch):
    """已有头像但缺背景时, 只补背景, 不重传头像。"""
    pic = photo_env.tmp / "actor.jpg"
    _make_jpeg(pic)
    events: list[tuple[str, str]] = []

    def fake_download(url, file_path, *_args, **_kwargs):
        return None

    async def fake_cache_fresh(_path, _url):
        return True

    monkeypatch.setattr(module, "_find_gfriends_photo", lambda *_args: ("http://x/a.jpg", "演员甲"))
    monkeypatch.setattr(module, "_cache_file_for_url", lambda *_args: pic)
    monkeypatch.setattr(module, "_cache_is_fresh", fake_cache_fresh)

    async def fake_upload(url, _path, _max_side=0):
        events.append(("UPLOAD", url))
        return True, ""

    monkeypatch.setattr(module, "_upload_actor_photo", fake_upload)
    monkeypatch.setattr(module, "fix_pic_async", lambda *_args: _noop())
    monkeypatch.setattr(module, "cut_pic", lambda _path: None)

    ctx = _make_context(photo_env.tmp, events)
    ctx.list_has_backdrop = True
    ctx.net_data = {"演员甲.jpg": "http://x/a.jpg"}
    outcome = await _process_actor_photo(
        {
            "Name": "演员甲",
            "Id": "1",
            "ImageTags": {"Primary": "x"},
            "BackdropImageTags": [],
        },
        ctx,
    )

    assert outcome.status == "success"
    assert "仅补背景" in outcome.detail
    assert len(events) == 1
    assert "/Images/Backdrop" in events[0][1]


async def _noop():
    return None


def test_flatten_filetree_respects_repo_quality_order():
    """仓库把 Content 按质量升序排列, 后出现的目录覆盖前面的, 不能用 sorted() 打乱。"""
    filetree = {
        "Content": {
            "z-LowQuality": {"x.jpg": "x.jpg?t=1"},
            "0-Hand-Storage": {"x.jpg": "x.jpg?t=2"},
        }
    }

    flat = _flatten_filetree(filetree, "https://raw.example", use_ai_fix=True)

    assert flat["x.jpg"].endswith("/0-Hand-Storage/x.jpg?t=2")


def test_flatten_filetree_strips_aifix_when_disabled():
    filetree = {"Content": {"8-GRAPHIS": {"x.jpg": "AI-Fix-x.jpg?t=1"}}}

    with_fix = _flatten_filetree(filetree, "https://raw.example", use_ai_fix=True)
    without_fix = _flatten_filetree(filetree, "https://raw.example", use_ai_fix=False)

    assert with_fix["x.jpg"].endswith("/AI-Fix-x.jpg?t=1")
    assert without_fix["x.jpg"].endswith("/x.jpg?t=1")


@pytest.mark.asyncio
async def test_cache_freshness_uses_version_param(tmp_path):
    pic = tmp_path / "a.jpg"
    pic.write_bytes(b"x")
    os.utime(pic, (1000, 1000))

    assert await _cache_is_fresh(pic, "https://x/a.jpg?t=900") is True
    assert await _cache_is_fresh(pic, "https://x/a.jpg?t=2000") is False


def test_find_photo_falls_back_to_alias():
    name_data = {"has_name": True, "jp": "夢乃あいか", "keyword": ["夢乃あいか", "夢乃あいか2"]}
    data = {"夢乃あいか2.jpg": "https://x/a.jpg"}

    assert _find_gfriends_photo(data, name_data, "梦乃爱华") == ("https://x/a.jpg", "夢乃あいか2")


def test_find_photo_ignores_plain_chinese_alias():
    """映射表里的纯中文泛称不能当头像 key, 否则会给演员贴错人。"""
    name_data = {"has_name": True, "jp": "素人妻", "keyword": ["素人妻", "人妻"]}
    data = {"人妻.jpg": "https://x/人妻.jpg"}

    assert _find_gfriends_photo(data, name_data, "素人妻") is None


def test_normalize_repo_url_supports_mirror():
    assert (
        _normalize_repo_url("https://github.com/gfriends/gfriends")
        == "https://raw.githubusercontent.com/gfriends/gfriends"
    )
    assert (
        _normalize_repo_url("https://gh-proxy.example/https://github.com/gfriends/gfriends/")
        == "https://gh-proxy.example/https://raw.githubusercontent.com/gfriends/gfriends"
    )
    assert (
        _normalize_repo_url("https://raw.githubusercontent.com/gfriends/gfriends")
        == "https://raw.githubusercontent.com/gfriends/gfriends"
    )


def test_non_actress_heuristic_matches_info_module():
    assert _looks_like_non_actress("夢乃あいか") is False
    assert _looks_like_non_actress("Jane Doe") is True
    assert _looks_like_non_actress("ジル・ケリー") is True


def test_encode_upload_payload_downscales(tmp_path):
    pic = tmp_path / "big.png"
    Image.new("RGB", (1600, 2400), (200, 100, 50)).save(pic)

    content, content_type = _encode_upload_payload(pic, 600)

    assert content_type == "image/jpeg"
    with Image.open(BytesIO(base64.b64decode(content))) as image:
        assert max(image.size) <= 600


@pytest.mark.asyncio
async def test_actor_processing_runs_concurrently(photo_env, monkeypatch):
    """回归: 老实现是单个 for 循环全程串行, 几千个演员要跑一两个小时。"""
    pic = photo_env.tmp / "actor.jpg"
    _make_jpeg(pic, (60, 90))
    delay = 0.03

    monkeypatch.setattr(module, "_find_gfriends_photo", lambda *_args: ("http://x/a.jpg", "x"))
    monkeypatch.setattr(module, "_cache_file_for_url", lambda *_args: pic)

    async def fake_cache_fresh(*_args):
        return True

    async def fake_upload(_url, _path, _max_side=0):
        await module.asyncio.sleep(delay)
        return True, ""

    async def fake_fix(*_args, **_kwargs):
        return None

    monkeypatch.setattr(module, "_cache_is_fresh", fake_cache_fresh)
    monkeypatch.setattr(module, "_upload_actor_photo", fake_upload)
    monkeypatch.setattr(module, "fix_pic_async", fake_fix)
    monkeypatch.setattr(module, "cut_pic", lambda _path: None)

    actors = [{"Name": f"演员{i}", "Id": str(i), "ImageTags": {}} for i in range(40)]
    started = module.time.monotonic()
    await _update_emby_actor_photo_execute(actors, {"演员.jpg": "http://x/a.jpg"})
    elapsed = module.time.monotonic() - started

    # 串行需要 40 个演员 × 2 次上传 × delay, 并发窗口下应远低于该值
    assert elapsed < 40 * 2 * delay / 3


@pytest.mark.asyncio
async def test_gfriends_reuses_cache_when_check_is_recent(photo_env, monkeypatch):
    json_path = photo_env.tmp / "gfriends.json"
    json_path.write_text(json.dumps({"a.jpg": "https://x/a.jpg"}), encoding="utf-8")
    repo = _normalize_repo_url(str(manager.config.gfriends_github))
    meta_path = photo_env.tmp / "gfriends.meta.json"
    meta_path.write_text(
        json.dumps(
            {"etag": "abc", "base": f"{repo}/master", "ai_fix": False, "count": 1, "checked_at": module.time.time()}
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(manager.config, "emby_on", [EmbyAction.ACTOR_PHOTO_NET])

    async def fail_fetch(_url):
        raise AssertionError("检查间隔内不应该再联网")

    monkeypatch.setattr(module, "_fetch_remote_etag", fail_fetch)

    data = await module._get_gfriends_actor_data()

    assert data == {"a.jpg": "https://x/a.jpg"}


@pytest.mark.asyncio
async def test_gfriends_reuses_cache_when_etag_matches(photo_env, monkeypatch):
    json_path = photo_env.tmp / "gfriends.json"
    json_path.write_text(json.dumps({"a.jpg": "https://x/a.jpg"}), encoding="utf-8")
    repo = _normalize_repo_url(str(manager.config.gfriends_github))
    meta_path = photo_env.tmp / "gfriends.meta.json"
    meta_path.write_text(
        json.dumps({"etag": "abc", "base": f"{repo}/master", "ai_fix": False, "checked_at": 0}), encoding="utf-8"
    )
    monkeypatch.setattr(manager.config, "emby_on", [EmbyAction.ACTOR_PHOTO_NET])

    async def fake_fetch(_url):
        return "abc"

    monkeypatch.setattr(module, "_fetch_remote_etag", fake_fetch)

    data = await module._get_gfriends_actor_data()

    assert data == {"a.jpg": "https://x/a.jpg"}
    assert json.loads(meta_path.read_text(encoding="utf-8"))["checked_at"] > 0


@pytest.mark.asyncio
async def test_local_first_source_prefers_local_over_network(photo_env, monkeypatch, tmp_path):
    """本地优先模式: 同名用本地图, 本地没有的才用网络补。"""
    local_pic = tmp_path / "a.jpg"
    local_pic.write_bytes(b"x")
    monkeypatch.setattr(manager.config, "emby_on", [EmbyAction.ACTOR_PHOTO_LOCAL_NET])
    monkeypatch.setattr(module, "_get_local_actor_photo", lambda _quiet=False: {"a.jpg": local_pic})

    async def fake_net():
        return {"a.jpg": "https://x/a.jpg", "b.jpg": "https://x/b.jpg"}

    monkeypatch.setattr(module, "_load_gfriends_network_index", fake_net)

    data = await module._get_gfriends_actor_data()

    assert data["a.jpg"] == local_pic
    assert data["b.jpg"] == "https://x/b.jpg"
