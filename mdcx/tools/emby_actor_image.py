import asyncio
import base64
import hashlib
import json
import os
import re
import time
import traceback
from collections import Counter
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlencode

import aiofiles
import aiofiles.os
from parsel import Selector
from PIL import Image

from ..config.enums import EmbyAction
from ..config.manager import manager
from ..config.resources import resources
from ..image import cut_pic, fix_pic_async
from ..models.flags import Flags
from ..models.log_buffer import LogBuffer
from ..models.log_style import ICON_DONE, ICON_ERROR, ICON_NOTE, ICON_SKIP, ICON_SUCCESS, ICON_TIME, ICON_WARN
from ..signals import signal
from ..utils import get_used_time
from ..utils.file import copy_file_async

PERSON_DETAIL_FIELDS = ("Overview", "ProviderIds", "ProductionLocations", "Taglines", "Genres", "Tags")
# Emby 的 /emby/Persons 还能返回生日与年份(列表直接给出, 免去逐个演员取详情)。
# Jellyfin 的 ItemFields 未必认这两个名字, 只对 Emby 追加, 避免老版本忽略整串字段。
EMBY_EXTRA_PERSON_FIELDS = ("PremiereDate", "ProductionYear")
# 兼容旧名字, 这批字段两边服务器都要用
JELLYFIN_PERSON_FIELDS = PERSON_DETAIL_FIELDS
# 演员列表分页大小。Emby 10 万演员一次性取回约 90MB, 分页后单页 1.2MB 左右, 内存可控
ACTOR_LIST_PAGE_SIZE = 2000

# 并发与体积控制。这里刻意写成常量而不是配置项: 取值只跟下载源限速和本地服务器的承受能力有关,
# 让用户去调这些参数只会增加出错概率。
PHOTO_TASK_BATCH = 32  # 同时在飞的演员任务数, 限制峰值内存
PHOTO_DOWNLOAD_CONCURRENCY = 5  # raw.githubusercontent 的限速经验值, 调高容易 429
PHOTO_UPLOAD_CONCURRENCY = 8  # 内网 Emby/Jellyfin 的安全区间, NAS 上再高会明显抖动
GRAPHIS_CONCURRENCY = 2  # graphis.ne.jp 是小站, 必须严格限流
UPLOAD_FACE_MAX_SIDE = 600  # 上传前的头像长边上限
UPLOAD_BACKDROP_MAX_SIDE = 1280  # 上传前的背景长边上限
CACHE_FILE_MAX_LENGTH = 120  # 缓存文件名长度上限, 避免触到系统文件名长度限制
GFRIENDS_CHECK_INTERVAL = 6 * 3600  # 索引检查间隔: 头像库一天更新几次, 不必每次启动都联网

_VERSION_PARAM = re.compile(r"[?&]t=(\d+)")
_ILLEGAL_FILE_CHARS = re.compile(r'[\\/:*?"<>|]')
# 与补全演员信息那边的判定保持一致: 带空格/中点/连字符的基本是欧美演员或组合名
_NAME_SEPARATOR = re.compile(r"[ .·・-]")


def _is_jellyfin_server() -> bool:
    return manager.config.server_type == "jellyfin"


def _build_jellyfin_headers(headers: dict[str, str] | None = None) -> dict[str, str]:
    request_headers = dict(headers or {})
    request_headers["Authorization"] = f'MediaBrowser Token="{manager.config.api_key}"'
    return request_headers


def _append_query(url: str, params: dict[str, str | None]) -> str:
    query = urlencode({key: value for key, value in params.items() if value not in ("", None)})
    return f"{url}?{query}" if query else url


class ActorPhotoTaskStopped(Exception): ...


def _is_stop_requested() -> bool:
    return signal.stop or Flags.stop_requested


def _raise_if_stop_requested() -> None:
    if _is_stop_requested():
        raise ActorPhotoTaskStopped("手动停止演员头像补全")


def _looks_like_non_actress(name: str) -> bool:
    """带空格或分隔符的名字视为非女优, 不值得去头像库里查。"""
    return bool(name) and bool(_NAME_SEPARATOR.search(name))


async def _get_actor_detail(actor: dict) -> tuple[dict | None, str]:
    # 列表接口已经带齐补全所需字段时直接复用, 不再逐个演员请求详情。
    # Emby 的 /emby/Persons 支持 Fields 后同样适用: 10 万演员可省掉 10 万次详情请求。
    if any(field in actor for field in PERSON_DETAIL_FIELDS):
        return actor, ""

    _, actor_person, _, _, _, _ = _generate_server_url(actor)
    headers = _build_jellyfin_headers() if _is_jellyfin_server() else None
    async with manager.acquire_computed() as computed:
        return await computed.async_client.get_json(actor_person, headers=headers, use_proxy=False)


async def update_emby_actor_photo() -> None:
    signal.change_buttons_status.emit()
    try:
        _raise_if_stop_requested()
        server_type = manager.config.server_type
        if "emby" == server_type:
            signal.show_log_text(f"{ICON_NOTE} 开始补全 Emby 演员头像")
        else:
            signal.show_log_text(f"{ICON_NOTE} 开始补全 Jellyfin 演员头像")
        actor_list = await _get_emby_actor_list()
        _raise_if_stop_requested()
        gfriends_actor_data = await _get_gfriends_actor_data()
        _raise_if_stop_requested()
        if gfriends_actor_data:
            await _update_emby_actor_photo_execute(actor_list, gfriends_actor_data)
    except ActorPhotoTaskStopped:
        signal.show_log_text(f"{ICON_ERROR} 演员头像补全已手动停止")
    finally:
        signal.reset_buttons_status.emit()


async def _get_emby_actor_list() -> list[dict]:
    _raise_if_stop_requested()
    base_url = str(manager.config.emby_url).rstrip("/")
    is_emby = "emby" == manager.config.server_type
    server_name = "Emby" if is_emby else "Jellyfin"
    fields = ",".join(PERSON_DETAIL_FIELDS + (EMBY_EXTRA_PERSON_FIELDS if is_emby else ()))
    headers = None if is_emby else _build_jellyfin_headers()

    signal.show_log_text(f"{ICON_TIME} 正在连接 {server_name} 服务器…")

    if not manager.config.api_key:
        signal.show_log_text(f" {ICON_ERROR} {server_name} API 密钥未填写")
        return []

    # 两边都分页取, 并显式带上补全所需字段:
    # Emby 的 /emby/Persons 支持 Fields, 拿到 Overview 后就不必再给每个演员发详情请求。
    items: list[dict] = []
    total = 0
    while True:
        _raise_if_stop_requested()
        if is_emby:
            params: dict[str, str | int | None] = {
                "api_key": manager.config.api_key,
                "Fields": fields,
                "Limit": ACTOR_LIST_PAGE_SIZE,
                "StartIndex": len(items),
            }
            if manager.config.user_id:
                params["userid"] = manager.config.user_id
            url = _append_query(base_url + "/emby/Persons", params)
        else:
            url = _append_query(
                base_url + "/Persons",
                {
                    "personTypes": "Actor",
                    "fields": fields,
                    "enableImages": "true",
                    "userId": manager.config.user_id,
                    "limit": ACTOR_LIST_PAGE_SIZE,
                    "startIndex": len(items),
                },
            )

        async with manager.acquire_computed() as computed:
            response, error = await computed.async_client.get_json(url, headers=headers, use_proxy=False)
        _raise_if_stop_requested()

        if response is None:
            if items:
                signal.show_log_text(f" {ICON_WARN} {server_name} 演员列表读取中断，已取到 {len(items)} 个\n{error}")
                return items
            signal.show_log_text(f" {ICON_ERROR} {server_name} 连接失败，请检查地址与 API 密钥是否正确\n{error}")
            return []

        page = response.get("Items") or []
        items.extend(page)
        total = int(response.get("TotalRecordCount") or 0) or total

        # 最后一页: 返回不足一页, 或已取满服务器给出的总数
        if len(page) < ACTOR_LIST_PAGE_SIZE or (total and len(items) >= total):
            break
        if len(items) % 10000 < ACTOR_LIST_PAGE_SIZE:
            signal.show_log_text(f"{ICON_TIME} {server_name} 演员列表 {len(items)}/{total or '?'}")

    signal.show_log_text(f" {ICON_SUCCESS} {server_name} 连接成功，共 {len(items)} 个演员")
    if not items:
        signal.show_log_text(f" {ICON_WARN} {server_name} 未返回任何演员")
    return items


def _generate_server_url(actor_js: dict) -> tuple[str, str, str, str, str, str]:
    server_type = manager.config.server_type
    emby_url = str(manager.config.emby_url).rstrip("/")
    api_key = manager.config.api_key
    actor_name = quote(actor_js["Name"], safe="")
    actor_id = actor_js["Id"]
    server_id = actor_js.get("ServerId", "")

    if "emby" == server_type:
        actor_homepage = f"{emby_url}/web/index.html#!/item?id={actor_id}&serverId={server_id}"
        actor_person = f"{emby_url}/emby/Persons/{actor_name}?api_key={api_key}"
        pic_url = f"{emby_url}/emby/Items/{actor_id}/Images/Primary?api_key={api_key}"
        backdrop_url = f"{emby_url}/emby/Items/{actor_id}/Images/Backdrop?api_key={api_key}"
        backdrop_url_0 = f"{emby_url}/emby/Items/{actor_id}/Images/Backdrop/0?api_key={api_key}"
        update_url = f"{emby_url}/emby/Items/{actor_id}?api_key={api_key}"
    else:
        actor_homepage = f"{emby_url}/web/index.html#!/details?id={actor_id}&serverId={server_id}"
        actor_person = _append_query(f"{emby_url}/Persons/{actor_name}", {"userId": manager.config.user_id})
        pic_url = f"{emby_url}/Items/{actor_id}/Images/Primary"
        backdrop_url = f"{emby_url}/Items/{actor_id}/Images/Backdrop"
        backdrop_url_0 = f"{emby_url}/Items/{actor_id}/Images/Backdrop/0"
        update_url = f"{emby_url}/Items/{actor_id}"
    return actor_homepage, actor_person, pic_url, backdrop_url, backdrop_url_0, update_url


def _encode_upload_payload(path: Path, max_side: int) -> tuple[bytes, str]:
    """把图片读成上传用的 base64 内容, 超长边先等比缩小。

    Emby/Jellyfin 的头像接口只接受 base64 文本, 而仓库原图动辄 1 MB; 头像在界面上
    也就几百像素, 先缩到显示尺寸能把请求体压到原来的 1/5, 服务端解码也跟着变快。
    """
    with Image.open(path) as source:
        source.load()
        image = source
        if max_side and max(image.size) > max_side:
            image = image.copy()
            image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        if image.mode != "RGB":
            image = image.convert("RGB")
        buffer = BytesIO()
        image.save(buffer, format="JPEG", quality=88, optimize=True)
    return base64.b64encode(buffer.getvalue()), "image/jpeg"


async def _upload_actor_photo(url: str, pic_path: Path, max_side: int) -> tuple[bool, str]:
    try:
        content, content_type = await asyncio.to_thread(_encode_upload_payload, pic_path, max_side)
        header = {"Content-Type": content_type}
        if _is_jellyfin_server():
            header = _build_jellyfin_headers(header)
        async with manager.acquire_computed() as computed:
            r, err = await computed.async_client.post_content(url=url, data=content, headers=header, use_proxy=False)
        return r is not None, err
    except Exception as e:
        signal.show_traceback_log(traceback.format_exc())
        return False, f"上传头像失败: {url} {pic_path} {e!s}"


async def _cleanup_backdrop(actor_js: dict, backdrop_url_0: str) -> None:
    """清掉旧背景, 只保留刚追加的那张。

    追加的图排在末尾, 因此从头删 N 次(index 每次都会前移)正好留下最后一张。
    """
    count = len(actor_js.get("BackdropImageTags") or [])
    headers = _build_jellyfin_headers() if _is_jellyfin_server() else None
    for _ in range(count):
        async with manager.acquire_computed() as computed:
            await computed.async_client.request("DELETE", backdrop_url_0, headers=headers, use_proxy=False)


async def _upload_backdrop(
    actor_js: dict, backdrop_url: str, backdrop_url_0: str, backdrop_path: Path
) -> tuple[bool, str]:
    """上传背景图。

    已有背景时优先按 index 0 覆盖: 数量不变, 也就无需先删后传 —— 老实现先把背景删光再上传,
    一旦上传失败演员会连原有背景一起丢。覆盖失败才退回「追加 + 清理旧图」。
    """
    has_backdrop = bool(actor_js.get("BackdropImageTags"))
    if has_backdrop:
        ok, _err = await _upload_actor_photo(backdrop_url_0, backdrop_path, UPLOAD_BACKDROP_MAX_SIDE)
        if ok:
            return True, ""

    ok, err = await _upload_actor_photo(backdrop_url, backdrop_path, UPLOAD_BACKDROP_MAX_SIDE)
    if ok and has_backdrop:
        await _cleanup_backdrop(actor_js, backdrop_url_0)
    return ok, err


def _normalize_repo_url(raw: str) -> str:
    """把配置里的仓库地址归一成 raw 内容基址。

    默认配置是 github.com 形式, 需要换成 raw.githubusercontent.com; 用户自己填的镜像
    (ghproxy 反代、自建 raw 服务等) 保持原样, 不能二次替换。
    """
    url = str(raw).rstrip("/")
    if "raw.githubusercontent.com" in url or "github.com" not in url:
        return url
    # 只替换域名前缀, 不要动 mirror 域名里出现的 github.com 字样
    url = url.replace("://www.github.com/", "://raw.githubusercontent.com/")
    return url.replace("://github.com/", "://raw.githubusercontent.com/")


GFRIENDS_CDN_TEMPLATE = "https://cdn.jsdelivr.net/gh/{owner}/{repo}@master"


def _resolve_content_base() -> str:
    """当前该用的内容基址(raw 或 jsDelivr CDN), Filetree 与图片都拼在这后面。"""
    repo_url = _normalize_repo_url(str(manager.config.gfriends_github))
    if EmbyAction.ACTOR_PHOTO_CDN in manager.config.emby_on:
        parts = repo_url.rstrip("/").split("/")
        if len(parts) >= 2 and parts[-2] and parts[-1]:
            # jsDelivr 的路径形态是 /gh/{owner}/{repo}@master, 与 raw 的 /master 位置不同
            return GFRIENDS_CDN_TEMPLATE.format(owner=parts[-2], repo=parts[-1])
    return f"{repo_url}/master"


def _flatten_filetree(filetree: dict, content_base: str, *, use_ai_fix: bool) -> dict[str, str]:
    """把 Filetree 拍平成「名字 -> 头像地址」。

    必须按 Filetree 的原始键顺序遍历: 仓库把 Content 按头像质量升序排列, 人工存储目录
    (0-Hand-Storage) 排在最后, 靠后写覆盖才能取到质量最高的一张。早先的实现对目录名做了
    sorted(), 字母序把 z- 系列顶到最后, 优先级正好被反转, 约 9% 的演员会取到次优图。
    """
    content = filetree.get("Content") or {}
    flat: dict[str, str] = {}
    for folder, items in content.items():
        for name, value in items.items():
            if not name or not value:
                continue
            relative = str(value)
            if not use_ai_fix:
                # 仓库对同一张图保留了未经 AI 放大的原件, 去掉前缀即指向原件
                relative = relative.replace("AI-Fix-", "")
            flat[name] = f"{content_base}/Content/{folder}/{relative}"
    return flat


async def _load_json_file(path: Path) -> dict | None:
    if not await aiofiles.os.path.isfile(path):
        return None
    try:
        async with aiofiles.open(path, encoding="utf-8") as f:
            data = json.loads(await f.read())
    except Exception:
        return None
    return data if isinstance(data, dict) else None


async def _write_text_atomic(path: Path, text: str) -> None:
    """先写临时文件再替换, 避免中途失败留下半个 JSON 让下次启动读到坏缓存。"""
    tmp_path = path.with_name(path.name + ".tmp")
    async with aiofiles.open(tmp_path, "w", encoding="utf-8") as f:
        await f.write(text)
    await asyncio.to_thread(os.replace, tmp_path, path)


async def _fetch_remote_etag(url: str) -> str | None:
    """用 HEAD 拿索引的 ETag, 判断远端有没有变化。

    老实现去抓 github.com 的 commits 页面(实测 447KB / 2.5~4.8 秒)只为读一个提交时间;
    HEAD 只有几百字节, 而且走同一套代理与重试。
    """
    try:
        async with manager.acquire_computed() as computed:
            response, _error = await computed.async_client.request("HEAD", url)
    except Exception:
        return None
    if response is None or response.status_code >= 400:
        return None
    for key, value in response.headers.items():
        name = str(key).lower()
        if name in ("etag", "last-modified"):
            return str(value).strip()
    return None


async def _get_gfriends_actor_data() -> dict[str, str | Path] | Literal[False]:
    _raise_if_stop_requested()
    emby_on = set(manager.config.emby_on)
    want_local = bool({EmbyAction.ACTOR_PHOTO_LOCAL, EmbyAction.ACTOR_PHOTO_LOCAL_NET} & emby_on)
    want_net = bool({EmbyAction.ACTOR_PHOTO_NET, EmbyAction.ACTOR_PHOTO_LOCAL_NET} & emby_on)

    local_data: dict[str, Path] | Literal[False] = False
    if want_local:
        # 本地优先模式允许不配本地目录, 缺了就用网络补, 不必报错打断
        quiet = EmbyAction.ACTOR_PHOTO_LOCAL_NET in emby_on
        local_data = await asyncio.to_thread(_get_local_actor_photo, quiet)

    if not want_net:
        return local_data

    net_data = await _load_gfriends_network_index()
    if isinstance(local_data, dict) and isinstance(net_data, dict):
        # 同名 key 用本地图覆盖网络结果, 实现「本地优先、网络兜底」
        return {**net_data, **local_data}
    return local_data if isinstance(local_data, dict) else net_data


async def _load_gfriends_network_index() -> dict[str, str] | Literal[False]:
    content_base = _resolve_content_base()
    use_ai_fix = EmbyAction.ACTOR_PHOTO_AI_FIX in manager.config.emby_on
    filetree_url = f"{content_base}/Filetree.json"
    json_path = resources.u("gfriends.json")
    meta_path = resources.u("gfriends.meta.json")

    cached = await _load_json_file(json_path)
    meta = await _load_json_file(meta_path) or {}
    # 只有基址和 AI 优化开关都一致时, 本地缓存才算可用
    cache_matches = bool(cached) and meta.get("base") == content_base and meta.get("ai_fix") == use_ai_fix

    # 刚检查过就直接用本地缓存, 省掉一次到 GitHub 的往返(实测 2.6 秒左右的 TLS + RTT)
    if cache_matches and cached:
        checked_at = float(meta.get("checked_at") or 0)
        if time.time() - checked_at < GFRIENDS_CHECK_INTERVAL:
            checked_text = time.strftime("%m-%d %H:%M", time.localtime(checked_at))
            signal.show_log_text(f" {ICON_SUCCESS} Gfriends 索引已是最新，共 {len(cached)} 条（{checked_text} 检查过）")
            return cached

    signal.show_log_text(f"{ICON_TIME} 正在检查 Gfriends 网络头像库…")
    remote_etag = await _fetch_remote_etag(filetree_url)
    _raise_if_stop_requested()

    if cache_matches and cached and remote_etag and meta.get("etag") == remote_etag:
        try:
            await _write_text_atomic(
                meta_path, json.dumps({**meta, "checked_at": int(time.time())}, ensure_ascii=False)
            )
        except OSError:
            pass
        signal.show_log_text(f" {ICON_SUCCESS} Gfriends 索引已是最新，共 {len(cached)} 条")
        return cached

    if not remote_etag:
        if cached:
            # 基址或开关变了时缓存语义不完全对, 但仍好过直接中止补全
            signal.show_log_text(f" {ICON_WARN} Gfriends 索引检查失败，继续使用本地缓存（{len(cached)} 条）")
            return cached
        signal.show_log_text(f" {ICON_ERROR} Gfriends 索引检查失败，补全已停止")
        return False

    signal.show_log_text(f"{ICON_TIME} 正在下载 Gfriends 索引…")
    async with manager.acquire_computed() as computed:
        content, error = await computed.async_client.get_content(filetree_url)
    _raise_if_stop_requested()

    if not content:
        if cached:
            signal.show_log_text(f" {ICON_WARN} Gfriends 索引下载失败，继续使用本地缓存（{len(cached)} 条）\n{error}")
            return cached
        signal.show_log_text(f" {ICON_ERROR} Gfriends 索引下载失败，补全已停止\n{error}")
        return False

    try:
        data = _flatten_filetree(json.loads(content.decode("utf-8")), content_base, use_ai_fix=use_ai_fix)
    except Exception:
        signal.show_traceback_log(traceback.format_exc())
        if cached:
            signal.show_log_text(f" {ICON_WARN} Gfriends 索引解析失败，继续使用本地缓存（{len(cached)} 条）")
            return cached
        signal.show_log_text(f" {ICON_ERROR} Gfriends 索引解析失败，补全已停止")
        return False

    if not data:
        signal.show_log_text(f" {ICON_ERROR} Gfriends 索引为空，补全已停止")
        return False

    # 缓存写失败只影响下次的检查间隔, 不该把这一轮补全也带崩
    try:
        await _write_text_atomic(json_path, json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        await _write_text_atomic(
            meta_path,
            json.dumps(
                {
                    "etag": remote_etag,
                    "base": content_base,
                    "ai_fix": use_ai_fix,
                    "count": len(data),
                    "checked_at": int(time.time()),
                },
                ensure_ascii=False,
            ),
        )
    except OSError as e:
        signal.show_log_text(f" {ICON_WARN} Gfriends 索引缓存写入失败（{e}），本次仍继续补全")
    signal.show_log_text(f" {ICON_SUCCESS} Gfriends 索引已更新，共 {len(data)} 条")
    return data


def _cache_file_for_url(url: str, actor_folder: Path) -> Path:
    """头像缓存文件名取自 URL 末段; 过长时用短哈希兜底, 避免触到文件名长度限制。"""
    clean_url = url.split("?")[0]
    name = _ILLEGAL_FILE_CHARS.sub("_", clean_url.rsplit("/", 1)[-1])
    if not name:
        digest = hashlib.blake2b(clean_url.encode("utf-8"), digest_size=8).hexdigest()
        return actor_folder / f"{digest}.jpg"
    if len(name) > CACHE_FILE_MAX_LENGTH:
        digest = hashlib.blake2b(clean_url.encode("utf-8"), digest_size=6).hexdigest()
        suffix = name.rsplit(".", 1)[-1] if "." in name else "jpg"
        name = f"{name[: CACHE_FILE_MAX_LENGTH - 20]}-{digest}.{suffix}"
    return actor_folder / name


async def _cache_is_fresh(path: Path, url: str) -> bool:
    """用索引自带的 ?t= 版本号判断本地缓存是否还需要重下。

    落盘后文件 mtime 必然晚于远端 t, 所以 mtime >= t 说明缓存不旧; 远端换图后 t 变新,
    缓存自然失效。这样不必额外维护一份版本清单。
    """
    if not await aiofiles.os.path.isfile(path):
        return False
    match = _VERSION_PARAM.search(url)
    if not match:
        return True
    try:
        mtime = await aiofiles.os.path.getmtime(path)
    except OSError:
        return False
    return mtime + 60 >= int(match.group(1))


async def _download_to(url: str, file_path: Path, folder: Path, sem: asyncio.Semaphore) -> bool:
    """一次 GET 直接落盘。

    不走 download_file_with_filepath, 因为那条路径会先发 HEAD 取文件大小再决定是否分块;
    头像普遍远小于 2MB 不需要分块, 省下的往返在几千个演员上就是十几分钟。
    """
    if not url:
        return False
    if not await aiofiles.os.path.exists(folder):
        await aiofiles.os.makedirs(folder)
    async with sem:
        async with manager.acquire_computed() as computed:
            content, error = await computed.async_client.get_content(url)
    if not content:
        LogBuffer.log().write(f"\n    头像下载失败: {url}（{error}）")
        return False
    try:
        async with aiofiles.open(file_path, "wb") as f:
            await f.write(content)
    except OSError as e:
        LogBuffer.log().write(f"\n    头像写入失败: {file_path}（{e}）")
        return False
    return True


async def _stage_local_photo(source: Path, actor_folder: Path) -> Path | None:
    """本地头像库的图先复制到缓存目录再处理。

    裁剪会原地改写文件, 直接处理会动到用户自己维护的头像库; 复制出去也顺带把
    背景图生成在缓存目录里, 不往用户目录塞一堆 -big.jpg。
    """
    if not await aiofiles.os.path.exists(actor_folder):
        await aiofiles.os.makedirs(actor_folder)
    target = actor_folder / source.name
    try:
        if not await aiofiles.os.path.isfile(target):
            ok, _err = await copy_file_async(source, target)
            if not ok:
                return None
        elif await aiofiles.os.path.getmtime(source) > await aiofiles.os.path.getmtime(target):
            # 用户换过本地库里的同名图, 缓存要跟着更新
            await copy_file_async(source, target)
    except OSError:
        return None
    return target


def _is_reliable_alias(name: str) -> bool:
    """别名兜底只接受含假名或拉丁字母的候选。

    映射表里不少纯中文别名是译名混乱或泛称(比如「人妻」「千鹤」), 直接拿去当仓库 key
    容易匹配到另一位演员头上 —— 宁可漏补, 也不能贴错头像。
    """
    for char in name:
        if "\u3040" <= char <= "\u30ff":
            return True
        if char.isascii() and char.isalpha():
            return True
    return False


def _find_gfriends_photo[T: str | Path](data: dict[str, T], name_data: dict, actor_name: str) -> tuple[T, str] | None:
    """按「日文名 -> Emby 原名 -> 去括号原名 -> 可靠别名」的顺序找头像。

    只认日文名会漏掉映射表未收录的演员: 这类演员在 Emby 里存的是中文译名, 而仓库的 key
    是日文原名, 必须靠别名字段才有机会命中。

    返回值可能是网络 URL 也可能是本地头像库的文件路径, 由调用方区分处理。
    """
    candidates: list[str] = []
    if name_data.get("has_name") and name_data.get("jp"):
        candidates.append(name_data["jp"])
    candidates.append(actor_name)
    cleaned = re.sub(r"[（(].*?[)）]", "", actor_name).strip()
    if cleaned and cleaned != actor_name:
        candidates.append(cleaned)
    # 别名只是兜底: 优先级低于日文名与原名, 且必须通过可靠性过滤
    candidates.extend(str(name) for name in (name_data.get("keyword") or []) if _is_reliable_alias(str(name)))

    seen: set[str] = set()
    for name in candidates:
        if not name or name in seen:
            continue
        seen.add(name)
        for ext in (".jpg", ".png"):
            url = data.get(f"{name}{ext}")
            if url:
                return url, name
    return None


async def _get_graphis_pic(actor_name: str, sem_download: asyncio.Semaphore) -> tuple[Path | None, Path | None, str]:
    _raise_if_stop_requested()
    emby_on = manager.config.emby_on

    # 生成图片路径和请求地址
    actor_folder = resources.u("actor/graphis")
    pic_old = actor_folder / f"{actor_name}-org-old.jpg"
    fix_old = actor_folder / f"{actor_name}-fix-old.jpg"
    big_old = actor_folder / f"{actor_name}-big-old.jpg"
    pic_new = actor_folder / f"{actor_name}-org-new.jpg"
    fix_new = actor_folder / f"{actor_name}-fix-new.jpg"
    big_new = actor_folder / f"{actor_name}-big-new.jpg"
    if EmbyAction.GRAPHIS_NEW in emby_on:
        pic_path = pic_new
        backdrop_path = big_new
        if EmbyAction.GRAPHIS_BACKDROP not in emby_on:
            backdrop_path = fix_new
        url = f"https://graphis.ne.jp/monthly/?K={actor_name}"
    else:
        pic_path = pic_old
        backdrop_path = big_old
        if EmbyAction.GRAPHIS_BACKDROP not in emby_on:
            backdrop_path = fix_old
        url = f"https://graphis.ne.jp/monthly/?S=1&K={actor_name}"  # https://graphis.ne.jp/monthly/?S=1&K=夢乃あいか

    # 查看本地有没有缓存
    logs = ""
    has_pic = False
    has_backdrop = False
    if await aiofiles.os.path.isfile(pic_path):
        has_pic = True
    if await aiofiles.os.path.isfile(backdrop_path):
        has_backdrop = True
    if EmbyAction.GRAPHIS_FACE not in emby_on:
        pic_path = None
        if has_backdrop:
            logs += "graphis 本地背景"
            return None, backdrop_path, logs
    elif EmbyAction.GRAPHIS_BACKDROP not in emby_on:
        if has_pic:
            logs += "graphis 本地头像"
            return pic_path, None, logs
    elif has_pic and has_backdrop:
        return pic_path, backdrop_path, ""

    # 请求图片
    async with manager.acquire_computed() as computed:
        res, error = await computed.async_client.get_text(url)
    _raise_if_stop_requested()
    if res is None:
        logs += f"graphis 请求失败：{error}"
        return None, None, logs
    html = Selector(res)
    src = html.xpath("//div[@class='gp-model-box']/ul/li/a/img/@src").getall()
    jp_name = html.xpath("//li[@class='name-jp']/span/text()").getall()
    if actor_name not in jp_name:
        return None, None, logs
    small_pic = src[jp_name.index(actor_name)]
    big_pic = small_pic.replace("/prof.jpg", "/model.jpg")

    # 保存图片
    if not has_pic and pic_path:
        if await _download_to(small_pic, pic_path, actor_folder, sem_download):
            logs += "graphis 头像"
            if EmbyAction.GRAPHIS_BACKDROP not in emby_on:
                if not has_backdrop:
                    await fix_pic_async(pic_path, backdrop_path)
                return pic_path, backdrop_path, logs
        else:
            logs += "graphis 头像获取失败 "
    if not has_backdrop and EmbyAction.GRAPHIS_BACKDROP in emby_on:
        if await _download_to(big_pic, backdrop_path, actor_folder, sem_download):
            logs += "graphis 背景"
            await fix_pic_async(backdrop_path, backdrop_path)
        else:
            logs += "graphis 背景获取失败 "
    return pic_path, backdrop_path, logs


@dataclass(slots=True)
class _PhotoOutcome:
    status: str  # success / partial / kept / fail / skip
    actor_name: str
    detail: str = ""
    homepage: str = ""


@dataclass(slots=True)
class _PhotoContext:
    emby_on: list[EmbyAction]
    local_data: dict[str, Path]
    net_data: dict[str, str]
    actor_folder: Path
    sem_download: asyncio.Semaphore
    sem_upload: asyncio.Semaphore
    sem_graphis: asyncio.Semaphore
    list_has_backdrop: bool = False


async def _process_actor_photo(actor_js: dict, ctx: _PhotoContext) -> _PhotoOutcome:
    _raise_if_stop_requested()
    actor_name = str(actor_js.get("Name") or "")
    if not actor_name:
        return _PhotoOutcome("skip", "(无名演员)", "缺少演员名")

    has_pic = bool(actor_js.get("ImageTags"))
    has_backdrop = bool(actor_js.get("BackdropImageTags"))

    # 仅补缺失: 已有头像且已有背景才跳过。服务端不返回背景标记时退回只看头像,
    # 否则每个演员都会被判成"缺背景", 整个任务退化为每次全量重跑。
    if EmbyAction.ACTOR_PHOTO_MISS in ctx.emby_on and has_pic:
        if not ctx.list_has_backdrop or has_backdrop:
            return _PhotoOutcome("skip", actor_name, "已有头像")
    only_backdrop = has_pic and not has_backdrop and ctx.list_has_backdrop

    name_data = resources.get_actor_data(actor_name)
    # 映射表没收录、名字又带空格或分隔符的, 基本是欧美演员或组合名, 仓库里不会有日文名头像;
    # 映射表命中时即使名字带「・」也照常处理, 避免漏掉外国人风格的正规日文名
    if not name_data["has_name"] and _looks_like_non_actress(actor_name):
        return _PhotoOutcome("skip", actor_name, "名字含分隔符，视为非女优")

    actor_homepage, _actor_person, pic_url, backdrop_url, backdrop_url_0, _update_url = _generate_server_url(actor_js)

    jp_name = name_data["jp"] if name_data["has_name"] else actor_name
    allow_net = EmbyAction.ACTOR_PHOTO_NET in ctx.emby_on or EmbyAction.ACTOR_PHOTO_LOCAL_NET in ctx.emby_on

    pic_path: Path | None = None
    backdrop_path: Path | None = None
    source = ""

    # 本地优先: 先只查本地库, 命中的话连 graphis 都不必请求
    if ctx.local_data:
        found = _find_gfriends_photo(ctx.local_data, name_data, actor_name)
        if found:
            pic_path = await _stage_local_photo(found[0], ctx.actor_folder)
            if pic_path:
                source = f"本地头像库 · {found[1]}"

    # graphis 只属于网络来源, 本地库里没有再试, 它提供演员不同时期的官方图
    if (
        not pic_path
        and allow_net
        and name_data["has_name"]
        and (EmbyAction.GRAPHIS_BACKDROP in ctx.emby_on or EmbyAction.GRAPHIS_FACE in ctx.emby_on)
    ):
        async with ctx.sem_graphis:
            pic_path, backdrop_path, logs = await _get_graphis_pic(jp_name, ctx.sem_download)
        if logs:
            source = logs.strip()
        _raise_if_stop_requested()

    # 本地优先没命中或本来就是网络模式时, 再去仓库找
    if not pic_path and ctx.net_data:
        found = _find_gfriends_photo(ctx.net_data, name_data, actor_name)
        if found:
            photo_url, matched_name = found
            cached = _cache_file_for_url(photo_url, ctx.actor_folder)
            if await _cache_is_fresh(cached, photo_url):
                pic_path = cached
            elif await _download_to(photo_url, cached, ctx.actor_folder, ctx.sem_download):
                pic_path = cached
            if pic_path:
                source = f"Gfriends · {matched_name}"

    if not pic_path:
        if has_pic:
            return _PhotoOutcome("kept", actor_name, "没有找到头像，保留原有头像")
        return _PhotoOutcome("fail", actor_name, source or "没有找到头像", actor_homepage)

    # 背景统一由头像图生成, 找不到就让服务器保留原有背景
    if not backdrop_path:
        backdrop_path = pic_path.with_name(f"{pic_path.stem}-big.jpg")
        if not await aiofiles.os.path.isfile(backdrop_path):
            await fix_pic_async(pic_path, backdrop_path)
    _raise_if_stop_requested()

    # 检查图片尺寸并裁剪为 2:3
    await asyncio.to_thread(cut_pic, pic_path)
    _raise_if_stop_requested()

    if only_backdrop:
        async with ctx.sem_upload:
            backdrop_ok, backdrop_err = await _upload_backdrop(actor_js, backdrop_url, backdrop_url_0, backdrop_path)
        if backdrop_ok:
            detail = f"仅补背景 · {source}" if source else "仅补背景"
            return _PhotoOutcome("success", actor_name, detail)
        return _PhotoOutcome("fail", actor_name, f"背景上传失败：{backdrop_err}", actor_homepage)

    # 头像与背景分开上传, 避免头像成功时背景被整体判失败
    async with ctx.sem_upload:
        pic_ok, pic_err = await _upload_actor_photo(pic_url, pic_path, UPLOAD_FACE_MAX_SIDE)
        _raise_if_stop_requested()
        backdrop_ok, backdrop_err = await _upload_backdrop(actor_js, backdrop_url, backdrop_url_0, backdrop_path)
    _raise_if_stop_requested()

    if pic_ok and backdrop_ok:
        return _PhotoOutcome("success", actor_name, source)
    if pic_ok:
        return _PhotoOutcome("partial", actor_name, f"头像已更新，背景失败：{backdrop_err}", actor_homepage)
    if backdrop_ok:
        return _PhotoOutcome("partial", actor_name, f"背景已更新，头像失败：{pic_err}", actor_homepage)
    return _PhotoOutcome("fail", actor_name, f"头像与背景均失败：{pic_err} | {backdrop_err}", actor_homepage)


def _render_outcome(outcome: _PhotoOutcome, index: int, total: int) -> str:
    prefix = f"[{index}/{total}]"
    if outcome.status == "skip":
        # 已有头像是最常见的跳过原因, 几千个演员逐个打日志会把真正有用的信息淹掉
        if outcome.detail == "已有头像":
            return ""
        return f"{ICON_SKIP} {prefix} {outcome.detail} · {outcome.actor_name}"
    if outcome.status == "success":
        body = f"{ICON_SUCCESS} {prefix} 头像已更新 · {outcome.actor_name}"
        if outcome.detail:
            body += f" · {outcome.detail}"
    elif outcome.status == "partial":
        body = f"{ICON_WARN} {prefix} 部分成功 · {outcome.actor_name} · {outcome.detail}"
    elif outcome.status == "kept":
        body = f"{ICON_SUCCESS} {prefix} 未找到头像，保留原有 · {outcome.actor_name}"
    else:
        body = f"{ICON_ERROR} {prefix} {outcome.detail} · {outcome.actor_name}"
    if outcome.homepage and outcome.status in ("fail", "partial"):
        body += f"\n    {outcome.homepage}"
    return body


async def _update_emby_actor_photo_execute(actor_list: list[dict], gfriends_actor_data: dict[str, str | Path]) -> None:
    start_time = time.time()
    count_all = len(actor_list)
    if not count_all:
        signal.show_log_text(f" {ICON_WARN} 没有需要处理的演员")
        return

    # 本地图是 Path、网络图是 URL, 拆开后才能实现「本地优先」的独立查找顺序
    local_data = {name: value for name, value in gfriends_actor_data.items() if isinstance(value, Path)}
    net_data = {name: value for name, value in gfriends_actor_data.items() if isinstance(value, str)}

    ctx = _PhotoContext(
        emby_on=manager.config.emby_on,
        local_data=local_data,
        net_data=net_data,
        actor_folder=resources.u("actor"),
        sem_download=asyncio.Semaphore(PHOTO_DOWNLOAD_CONCURRENCY),
        sem_upload=asyncio.Semaphore(PHOTO_UPLOAD_CONCURRENCY),
        sem_graphis=asyncio.Semaphore(GRAPHIS_CONCURRENCY),
        # Emby 的 Persons 列表不保证返回 BackdropImageTags, 全列表都没有就当服务端不提供
        list_has_backdrop=any(bool(a.get("BackdropImageTags")) for a in actor_list),
    )

    counts: Counter[str] = Counter()
    completed = 0
    pending: set[asyncio.Task[_PhotoOutcome]] = set()
    iterator = iter(actor_list)
    exhausted = False

    try:
        while True:
            _raise_if_stop_requested()
            # 滑动窗口: 只放行固定数量的任务, 避免一次性铺开上千个协程
            while not exhausted and len(pending) < PHOTO_TASK_BATCH:
                try:
                    actor_js = next(iterator)
                except StopIteration:
                    exhausted = True
                    break
                pending.add(asyncio.create_task(_process_actor_photo(actor_js, ctx)))

            if not pending:
                break

            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                completed += 1
                try:
                    outcome = task.result()
                except (ActorPhotoTaskStopped, asyncio.CancelledError):
                    raise
                except Exception:
                    counts["fail"] += 1
                    signal.show_log_text(f"{ICON_ERROR} [{completed}/{count_all}] 处理异常\n{traceback.format_exc()}")
                    continue
                counts[outcome.status] += 1
                line = _render_outcome(outcome, completed, count_all)
                if line:
                    signal.show_log_text(line)
    except ActorPhotoTaskStopped:
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        raise

    signal.show_log_text(
        f"\n{ICON_DONE} 演员头像补全完成 · 用时 {get_used_time(start_time)} 秒 · 共 {count_all} 个演员\n"
        f"   成功 {counts['success']} · 部分成功 {counts['partial']} · 保留原有 {counts['kept']}"
        f" · 失败 {counts['fail']} · 跳过 {counts['skip']}"
    )


def _get_local_actor_photo(quiet: bool = False) -> dict[str, Path] | Literal[False]:
    """This function is intended to be sync."""
    actor_photo_folder = manager.config.actor_photo_folder
    if not actor_photo_folder or not os.path.isdir(actor_photo_folder):
        if not quiet:
            signal.show_log_text(f" {ICON_ERROR} 本地头像库文件夹不存在，补全已停止")
        return False

    local_actor_photo_dic: dict[str, Path] = {}
    for root, _dirs, files in os.walk(actor_photo_folder):
        for file in files:
            if file in local_actor_photo_dic or not file.lower().endswith((".jpg", ".jpeg", ".png")):
                continue
            local_actor_photo_dic[file] = Path(root) / file

    if not local_actor_photo_dic:
        if not quiet:
            signal.show_log_text(f" {ICON_ERROR} 本地头像库文件夹未发现头像图片，请把图片放到文件夹中")
        return False
    signal.show_log_text(f" {ICON_SUCCESS} 本地头像库载入 {len(local_actor_photo_dic)} 张图片")
    return local_actor_photo_dic


if __name__ == "__main__":
    asyncio.run(_get_gfriends_actor_data())
