"""
补全emby信息及头像
"""

import asyncio
import os
import re
import shutil
import tempfile
import time
import traceback
from pathlib import Path

import aiofiles
import aiofiles.os
from lxml import etree
from PIL import Image

from ..base.web import download_file_with_filepath
from ..config.enums import EmbyAction
from ..config.extend import get_movie_path_setting
from ..config.manager import manager
from ..config.resources import resources
from ..models.emby import EMbyActressInfo
from ..models.flags import Flags
from ..models.log_style import ICON_ERROR, ICON_INFO, ICON_NOTE, ICON_TIME, seconds
from ..signals import signal
from ..utils import get_used_time
from ..utils.file import copy_file_async
from .actress_db import ActressDB
from .emby_actor_image import (
    UPLOAD_FACE_MAX_SIDE,
    _build_jellyfin_headers,
    _generate_server_url,
    _get_actor_detail,
    _get_emby_actor_list,
    _get_gfriends_actor_data,
    _is_jellyfin_server,
    _upload_actor_photo,
    update_emby_actor_photo,
)
from .tmdb_actor import get_tmdb_actor_data, get_tmdb_profile_path, merge_tmdb_actor_data
from .wiki import get_detail, search_wiki

ACTOR_INFO_CONCURRENCY = 8


class ActorTaskStopped(Exception): ...


def _is_stop_requested() -> bool:
    return signal.stop or Flags.stop_requested


def _raise_if_stop_requested() -> None:
    if _is_stop_requested():
        raise ActorTaskStopped("手动停止演员补全")


async def creat_kodi_actors(add: bool) -> None:
    signal.change_buttons_status.emit()
    try:
        _raise_if_stop_requested()
        signal.show_log_text(f"📁 影片目录: {get_movie_path_setting().movie_path}")
        if add:
            signal.show_log_text("ℹ️ 将为待刮削目录中的每个视频创建 .actors 文件夹，并补全演员图片到 .actors 文件夹中\n")
            signal.show_log_text(f"{ICON_NOTE} 开始补全 Kodi/Plex/Jvedio 演员头像")
            gfriends_actor_data = await _get_gfriends_actor_data()
        else:
            signal.show_log_text(f"{ICON_NOTE} 将清除该目录下的所有 .actors 文件夹")
            gfriends_actor_data = True

        _raise_if_stop_requested()
        if gfriends_actor_data:
            await _deal_kodi_actors(gfriends_actor_data, add)
    except ActorTaskStopped:
        signal.show_log_text(f"{ICON_ERROR} 演员头像补全已手动停止")
    finally:
        signal.reset_buttons_status.emit()
        signal.show_log_text("================================================================================")


async def update_emby_actor_info() -> None:
    signal.change_buttons_status.emit()
    start_time = time.time()
    tasks: list[asyncio.Task[tuple[int, str]]] = []
    try:
        _raise_if_stop_requested()
        emby_on = manager.config.emby_on
        server_name = "Emby" if "emby" == manager.config.server_type else "Jellyfin"
        signal.show_log_text(f"{ICON_NOTE} 开始补全 {server_name} 演员信息")

        actor_list = await _get_emby_actor_list()
        _raise_if_stop_requested()

        semaphore = asyncio.Semaphore(ACTOR_INFO_CONCURRENCY)

        async def process_with_limit(actor: dict) -> tuple[int, str]:
            async with semaphore:
                return await _process_actor_async(actor, emby_on)

        for actor in actor_list:
            _raise_if_stop_requested()
            actor_name = actor.get("Name") or ""
            # 名字含有空格时跳过
            if not actor_name:
                continue
            if re.search(r"[ .·・-]", actor_name):
                signal.show_log_text(f"⏭ {actor_name}: 名字含空格等分隔符，识别为非女优，跳过")
                continue
            task = asyncio.create_task(process_with_limit(actor))
            tasks.append(task)

        db = 0
        wiki = 0
        tmdb = 0
        photos = 0
        updated = 0
        for task in asyncio.as_completed(tasks):
            _raise_if_stop_requested()
            flag, msg = await task
            _raise_if_stop_requested()
            updated += flag != 0
            wiki += flag & 1
            db += bool(flag & 2)
            tmdb += bool(flag & 4)
            photos += bool(flag & 8)
            signal.show_log_text(msg)

        signal.show_log_text(
            f"\n🎉🎉🎉 补全完成！！！ 用时 {get_used_time(start_time)} 秒 共更新: {updated} "
            f"Wiki 获取: {wiki} 数据库: {db} TMDb: {tmdb} TMDb头像: {photos}"
        )

        if EmbyAction.ACTOR_INFO_PHOTO in emby_on:
            signal.show_log_text(f"{ICON_TIME} 5 秒后开始补全演员头像")
            for _ in range(5):
                _raise_if_stop_requested()
                await asyncio.sleep(1)
            signal.show_log_text("\n")
            signal.change_buttons_status.emit()
            await update_emby_actor_photo()
            signal.reset_buttons_status.emit()
    except ActorTaskStopped:
        signal.show_log_text(f"{ICON_ERROR} 演员信息补全已手动停止")
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        signal.reset_buttons_status.emit()


async def _process_actor_async(actor: dict, emby_on: list[EmbyAction]) -> tuple[int, str]:
    """异步处理单个演员信息"""
    actor_name = actor.get("Name") or "Unknown Actor"
    try:
        _raise_if_stop_requested()
        server_id = actor.get("ServerId", "")
        actor_id = actor.get("Id", "")
        # 已有资料时跳过
        actor_homepage, _, _, _, _, update_url = _generate_server_url(actor)
        res, error = await _get_actor_detail(actor)
        _raise_if_stop_requested()
        if res is None:
            return 0, f"❌ {actor_name}: Emby/Jellyfin 获取演员信息错误！\n    错误信息: {error}"

        actor_info = EMbyActressInfo(name=actor_name, server_id=server_id, id=actor_id)
        _preserve_existing_actor_fields(actor_info, res)
        has_image = bool(actor.get("ImageTags"))
        server_overview = actor_info.overview
        server_taglines = list(actor_info.taglines)
        # 已有完整资料且只补缺失时, 不再请求维基, 也不重写服务器上的内容
        skip_info = bool(
            server_overview and "无维基百科信息" not in server_overview and EmbyAction.ACTOR_INFO_MISS in emby_on
        )

        logs: list[str] = []
        wiki_found = 0
        db_exist = 0
        tmdb_found = 0
        photo_uploaded = 0
        tmdb_profile_path = ""

        # 维基与 TMDb 互不依赖; 但 TMDb 能直接用维基带回的人物 id 省掉搜索, 所以等维基"搜索"这一步
        # (通常 0.5~1s) 回来后再发 TMDb 请求, 让它和更耗时的维基页面抓取并行。
        # 已有资料时不需要维基, TMDb 直接开始。
        tmdb_task = None
        if skip_info and manager.config.tmdb_api_key:
            tmdb_task = asyncio.create_task(
                get_tmdb_actor_data(actor_name, emby_on, tmdb_id=str(actor_info.provider_ids.get("Tmdb") or ""))
            )

        if not skip_info:
            wiki_url, msg = await search_wiki(actor_info)
            _raise_if_stop_requested()
            logs.append(msg)
            if manager.config.tmdb_api_key:
                tmdb_task = asyncio.create_task(
                    get_tmdb_actor_data(actor_name, emby_on, tmdb_id=str(actor_info.provider_ids.get("Tmdb") or ""))
                )
            if wiki_url is not None:
                result, detail_msg = await get_detail(wiki_url, msg, actor_info)
                _raise_if_stop_requested()
                if result:  # 成功
                    wiki_found = 1
                    # 服务器本来就有简介时, 只有当维基条目确认是 AV 从业者才替换。
                    # 同名条目里混着导演/声优, 直接覆盖会把别人的人生经历写到演员头上
                    # (实测「森川圭」被 1964 年的同名电影导演顶替)。
                    if server_overview and not actor_info.wiki_av_confirmed:
                        actor_info.overview = server_overview
                        actor_info.taglines = server_taglines
                        wiki_found = 0
                        logs.append(f"{actor_name}: 维基命中的是同类同名条目，已保留原有简介")
                elif detail_msg:
                    logs.append(detail_msg)
            # db
            if manager.config.use_database:
                if "数据库补全" in server_overview and EmbyAction.ACTOR_INFO_MISS in emby_on:  # 已有数据库信息
                    db_exist = 0
                    logs.append(f"{actor_name}: 已有数据库信息")
                else:
                    db_exist, msg = ActressDB.update_actor_info_from_db(actor_info)
                    logs.append(msg)

        tmdb_data, tmdb_msg = None, ""
        if tmdb_task is not None:
            tmdb_data, tmdb_msg = await tmdb_task
            _raise_if_stop_requested()
        # TMDb 只补维基和本地数据库未提供的字段，不覆盖已有资料。
        if tmdb_data:
            tmdb_messages = merge_tmdb_actor_data(actor_info, tmdb_data)
            tmdb_profile_path = get_tmdb_profile_path(tmdb_data)
            # 服务器已有头像时 TMDb 头像用不上, 不因为"只拿到头像"就去重写一遍演员资料
            tmdb_found = int(bool(tmdb_messages or (tmdb_profile_path and not has_image)))
            if tmdb_messages:
                logs.append("TMDb: " + "、".join(tmdb_messages))
            elif tmdb_found:
                logs.append("TMDb: 已匹配演员，待补头像")
        elif tmdb_msg:
            logs.append(tmdb_msg)

        # summary
        update_flag = wiki_found | (int(bool(db_exist)) << 1) | (tmdb_found << 2)
        if update_flag:
            headers = _build_jellyfin_headers() if _is_jellyfin_server() else None
            async with manager.acquire_computed() as computed:
                res, error = await computed.async_client.post_text(
                    update_url, json_data=actor_info.dump(), headers=headers, use_proxy=False
                )
            _raise_if_stop_requested()
            if res is None:
                summary = _render_actor_logs(logs)
                return 0, f"❌ {actor_name} 更新失败: {error}{summary}"

        # TMDb 人物头像是演员肖像；仅在服务器没有主头像时使用，图片通过 Emby/Jellyfin
        # 的主头像接口上传，客户端会像显示其他演员头像一样显示，不写入 TMDb 海报或背景图。
        if tmdb_profile_path and not has_image:
            _, _, pic_url, _, _, _ = _generate_server_url(actor)
            uploaded, photo_msg = await _upload_tmdb_profile_photo(tmdb_profile_path, pic_url)
            _raise_if_stop_requested()
            if uploaded:
                photo_uploaded = 1
                logs.append("TMDb 演员头像已上传")
            else:
                logs.append(f"TMDb 演员头像未上传: {photo_msg}")

        if update_flag or photo_uploaded:
            update_flag |= photo_uploaded << 3
            summary = _render_actor_logs(logs)
            return update_flag, f"✅ {actor_name} 更新成功.{summary}\n主页: {actor_homepage}"
        if skip_info:
            summary = _render_actor_logs(logs)
            return 0, f"✅ {actor_name}: Emby/Jellyfin 已有演员信息！跳过！{summary}"
        summary = _render_actor_logs(logs)
        return 0, f"❌ {actor_name}: 未检索到演员信息！跳过！{summary}"

    except ActorTaskStopped:
        raise
    except Exception:
        return 0, f"❌ {actor_name} 未知异常:\n    {traceback.format_exc()}"


def _render_actor_logs(logs: list[str]) -> str:
    """把多行日志统一缩进, 避免维基那段带换行的文本破坏「✅ 演员 更新成功」的对齐。"""
    lines = [line for log in logs for line in str(log).splitlines() if line.strip()]
    if not lines:
        return ""
    return "\n" + "\n".join(f"    {line}" for line in lines)


async def _upload_tmdb_profile_photo(profile_path: str, upload_url: str) -> tuple[bool, str]:
    """下载并验证 TMDb 演员肖像，再复用现有 Emby/Jellyfin 头像上传逻辑。"""
    if not re.fullmatch(r"/[A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp)", profile_path, re.IGNORECASE):
        return False, "TMDb 返回了无效头像路径"
    image_url = f"https://image.tmdb.org/t/p/w500{profile_path}"
    async with manager.acquire_computed() as computed:
        content, error = await computed.async_client.get_content(image_url, retry_count=3)
    if not content:
        return False, error or "头像下载失败"

    try:
        with tempfile.TemporaryDirectory(prefix="mdcx-tmdb-actor-") as temp_dir:
            image_path = Path(temp_dir) / "profile.jpg"
            await asyncio.to_thread(image_path.write_bytes, content)
            with Image.open(image_path) as image:
                image.verify()
            success, error = await _upload_actor_photo(upload_url, image_path, UPLOAD_FACE_MAX_SIDE)
            return success, error
    except Exception as e:
        return False, f"头像图片验证或上传失败: {e}"


def _preserve_existing_actor_fields(actor_info: EMbyActressInfo, server_data: dict) -> None:
    """保留服务端已有字段，让维基和 TMDb 只替换其实际提供的内容。"""
    premiere_date = str(server_data.get("PremiereDate") or "")
    if premiere_date[:4].isdigit() and int(premiere_date[:4]) > 1900:
        actor_info.birthday = premiere_date[:10]
        actor_info.year = str(server_data.get("ProductionYear") or premiere_date[:4])
    elif server_data.get("ProductionYear"):
        actor_info.year = str(server_data["ProductionYear"])

    actor_info.overview = str(server_data.get("Overview") or "")
    actor_info.taglines = list(server_data.get("Taglines") or [])
    actor_info.genres = list(server_data.get("Genres") or [])
    # Emby 的演员列表把标签放在 TagItems 里(每项 {Name: ...}), 不取回来会在写回时丢掉
    tags = server_data.get("Tags") or [
        item.get("Name") for item in server_data.get("TagItems") or [] if isinstance(item, dict)
    ]
    actor_info.tags = [str(tag) for tag in tags if tag]
    actor_info.locations = list(server_data.get("ProductionLocations") or [])
    actor_info.provider_ids.update(server_data.get("ProviderIds") or {})


async def show_emby_actor_list(mode: int) -> None:
    signal.change_buttons_status.emit()
    start_time = time.time()
    try:
        _raise_if_stop_requested()
        mode += 1
        if mode == 1:
            signal.show_log_text(f"{ICON_INFO} 开始查询所有演员列表")
        elif mode == 2:
            signal.show_log_text(f"{ICON_INFO} 开始查询 有头像，有信息 的演员列表...")
        elif mode == 3:
            signal.show_log_text(f"{ICON_INFO} 开始查询 没头像，有信息 的演员列表...")
        elif mode == 4:
            signal.show_log_text(f"{ICON_INFO} 开始查询 有头像，没信息 的演员列表...")
        elif mode == 5:
            signal.show_log_text(f"{ICON_INFO} 开始查询 没信息，没头像 的演员列表...")
        elif mode == 6:
            signal.show_log_text(f"{ICON_INFO} 开始查询 有信息 的演员列表...")
        elif mode == 7:
            signal.show_log_text(f"{ICON_INFO} 开始查询 没信息 的演员列表...")
        elif mode == 8:
            signal.show_log_text(f"{ICON_INFO} 开始查询 有头像 的演员列表...")
        elif mode == 9:
            signal.show_log_text(f"{ICON_INFO} 开始查询 没头像 的演员列表...")

        actor_list = await _get_emby_actor_list()
        _raise_if_stop_requested()
        if not actor_list:
            return

        count = 1
        succ_pic = 0
        fail_pic = 0
        succ_info = 0
        fail_info = 0
        succ = 0
        fail_noinfo = 0
        fail_nopic = 0
        fail = 0
        total = len(actor_list)
        actor_list_temp = ""
        logs = ""
        for actor_js in actor_list:
            _raise_if_stop_requested()
            actor_name = actor_js["Name"]
            actor_imagetages = actor_js.get("ImageTags")
            actor_homepage, _, _, _, _, _ = _generate_server_url(actor_js)
            # http://192.168.5.191:8096/web/index.html#!/item?id=2146&serverId=57cdfb2560294a359d7778e7587cdc98

            if actor_imagetages:
                succ_pic += 1
                actor_list_temp = f"\n✅ {count}/{total} 已有头像！ 👩🏻 {actor_name} \n{actor_homepage}"
            else:
                fail_pic += 1
                actor_list_temp = f"\n❌ {count}/{total} 没有头像！ 👩🏻 {actor_name} \n{actor_homepage}"

            if mode > 7:
                if mode == 8 and actor_imagetages:
                    actor_list_temp = f"\n✅ {succ_pic}/{total} 已有头像！ 👩🏻 {actor_name} \n{actor_homepage}"
                    logs += actor_list_temp + "\n"
                elif mode == 9 and not actor_imagetages:
                    actor_list_temp = f"\n❌ {fail_pic}/{total} 没有头像！ 👩🏻 {actor_name} \n{actor_homepage}"
                    logs += actor_list_temp + "\n"
                if count % 100 == 0 or (succ_pic + fail_pic) == total:
                    signal.show_log_text(logs)
                    logs = ""
                count += 1
            else:
                # http://192.168.5.191:8096/emby/Persons/梦乃爱华?api_key=ee9a2f2419704257b1dd60b975f2d64e
                res, error = await _get_actor_detail(actor_js)
                _raise_if_stop_requested()
                if res is None:
                    signal.show_log_text(
                        f"\n❌ {count}/{total} Emby/Jellyfin 获取演员信息错误！👩🏻 {actor_name} \n    错误信息: {error}"
                    )
                    continue
                overview = res.get("Overview")

                if overview:
                    succ_info += 1
                else:
                    fail_info += 1

                if mode == 1:
                    if actor_imagetages and overview:
                        signal.show_log_text(
                            f"\n✅ {count}/{total} 已有信息！已有头像！ 👩🏻 {actor_name} \n{actor_homepage}"
                        )
                        succ += 1
                    elif actor_imagetages:
                        signal.show_log_text(
                            f"\n❌ {count}/{total} 没有信息！已有头像！ 👩🏻 {actor_name} \n{actor_homepage}"
                        )
                        fail_noinfo += 1
                    elif overview:
                        signal.show_log_text(
                            f"\n❌ {count}/{total} 已有信息！没有头像！ 👩🏻 {actor_name} \n{actor_homepage}"
                        )
                        fail_nopic += 1
                    else:
                        signal.show_log_text(
                            f"\n❌ {count}/{total} 没有信息！没有头像！ 👩🏻 {actor_name} \n{actor_homepage}"
                        )
                        fail += 1
                    count += 1
                elif mode == 2 and actor_imagetages and overview:
                    signal.show_log_text(
                        f"\n✅ {count}/{total} 已有信息！已有头像！ 👩🏻 {actor_name} \n{actor_homepage}"
                    )
                    count += 1
                    succ += 1
                elif mode == 3 and not actor_imagetages and overview:
                    signal.show_log_text(
                        f"\n❌ {count}/{total} 已有信息！没有头像！ 👩🏻 {actor_name} \n{actor_homepage}"
                    )
                    count += 1
                    fail_nopic += 1
                elif mode == 4 and actor_imagetages and not overview:
                    signal.show_log_text(
                        f"\n❌ {count}/{total} 没有信息！已有头像！ 👩🏻 {actor_name} \n{actor_homepage}"
                    )
                    count += 1
                    fail_noinfo += 1
                elif mode == 5 and not actor_imagetages and not overview:
                    signal.show_log_text(
                        f"\n❌ {count}/{total} 没有信息！没有头像！ 👩🏻 {actor_name} \n{actor_homepage}"
                    )
                    count += 1
                    fail += 1
                elif mode == 6 and overview:
                    signal.show_log_text(f"\n✅ {count}/{total} 已有信息 {actor_name}\n{actor_homepage}")
                    count += 1
                elif mode == 7 and not overview:
                    signal.show_log_text(f"\n❌ {count}/{total} 没有信息 {actor_name}\n{actor_homepage}")
                    count += 1

        signal.show_log_text(f"\n\n🎉 查询完成，用时 {seconds(get_used_time(start_time))}")
        if mode == 1:
            signal.show_log_text(
                f"👩🏻 演员数量: {total} ✅ 有头像有信息: {succ} ❌ 有头像没信息: {fail_noinfo} ❌ 没头像有信息: {fail_nopic} ❌ 没头像没信息: {fail}\n"
            )
        elif mode == 2:
            other = total - succ
            signal.show_log_text(f"ℹ️ 演员总数 {total} · 有头像有信息 {succ} · 其他 {other}")
        elif mode == 3:
            signal.show_log_text(f"ℹ️ 演员总数 {total} · 有信息没头像 {fail_nopic}")
        elif mode == 4:
            signal.show_log_text(f"ℹ️ 演员总数 {total} · 有头像没信息 {fail_noinfo}")
        elif mode == 5:
            signal.show_log_text(f"ℹ️ 演员总数 {total} · 没信息没头像 {fail}")
        elif mode == 6 or mode == 7:
            signal.show_log_text(f"ℹ️ 演员总数 {total} · 已有信息 {succ_info} · 没有信息 {fail_info}")
        else:
            signal.show_log_text(f"ℹ️ 演员总数 {total} · 已有头像 {succ_pic} · 没有头像 {fail_pic}")
        signal.show_log_text("================================================================================")
    except ActorTaskStopped:
        signal.show_log_text(f"{ICON_ERROR} 演员列表查询已手动停止")
    finally:
        signal.reset_buttons_status.emit()


async def _deal_kodi_actors(gfriends_actor_data, add):
    vedio_path = get_movie_path_setting().movie_path
    if vedio_path == "" or not await aiofiles.os.path.isdir(vedio_path):
        signal.show_log_text(f"{ICON_ERROR} 影片目录不存在，任务已停止")
        return False
    else:
        actor_folder = resources.u("actor")
        emby_on = manager.config.emby_on
        all_files = await asyncio.to_thread(os.walk, vedio_path)
        all_actor = set()
        success = set()
        failed = set()
        download_failed = set()
        no_pic = set()
        actor_clear = set()
        for root, dirs, files in all_files:
            _raise_if_stop_requested()
            if not add:
                for each_dir in dirs:
                    _raise_if_stop_requested()
                    if each_dir == ".actors":
                        kodi_actor_folder = os.path.join(root, each_dir)
                        await asyncio.to_thread(shutil.rmtree, kodi_actor_folder, ignore_errors=True)
                        signal.show_log_text(f"✅ 头像文件夹已清理 {kodi_actor_folder}")
                        actor_clear.add(kodi_actor_folder)
                continue
            for file in files:
                _raise_if_stop_requested()
                if file.lower().endswith(".nfo"):
                    nfo_path = os.path.join(root, file)
                    vedio_actor_folder = os.path.join(root, ".actors")
                    try:
                        async with aiofiles.open(nfo_path, encoding="utf-8") as f:
                            content = await f.read()
                        parser = etree.HTMLParser(encoding="utf-8")
                        xml_nfo = etree.HTML(content.encode("utf-8"), parser)
                        actor_list = xml_nfo.xpath("//actor/name/text()")
                        for each in actor_list:
                            _raise_if_stop_requested()
                            all_actor.add(each)
                            actor_name_list = resources.get_actor_data(each)["keyword"]
                            for actor_name in actor_name_list:
                                _raise_if_stop_requested()
                                if actor_name:
                                    net_pic_path = gfriends_actor_data.get(f"{actor_name}.jpg")
                                    if net_pic_path:
                                        vedio_actor_path = os.path.join(vedio_actor_folder, each + ".jpg")
                                        if await aiofiles.os.path.isfile(vedio_actor_path):
                                            if "actor_replace" not in emby_on:
                                                success.add(each)
                                                continue
                                        # 网络库给的是 URL, 本地库给的是 Path
                                        if isinstance(net_pic_path, str) and net_pic_path.startswith("http"):
                                            net_file_name = net_pic_path.split("/")[-1]
                                            net_file_name = re.findall(r"^[^?]+", net_file_name)[0]
                                            local_file_path = actor_folder / net_file_name
                                            if not await aiofiles.os.path.isfile(local_file_path):
                                                if not await download_file_with_filepath(
                                                    net_pic_path, local_file_path, actor_folder
                                                ):
                                                    signal.show_log_text(
                                                        f"❌ {actor_name} 头像下载失败！{net_pic_path}"
                                                    )
                                                    failed.add(each)
                                                    download_failed.add(each)
                                                    continue
                                        else:
                                            local_file_path = net_pic_path
                                        if not await aiofiles.os.path.isdir(vedio_actor_folder):
                                            await aiofiles.os.mkdir(vedio_actor_folder)
                                        await copy_file_async(local_file_path, vedio_actor_path)
                                        signal.show_log_text(f"✅ {actor_name} 头像已创建 {vedio_actor_path}")
                                        success.add(each)
                                        break
                            else:
                                signal.show_log_text(f"❌ {each} 没有头像资源")
                                failed.add(each)
                                no_pic.add(each)
                    except Exception:
                        signal.show_traceback_log(traceback.format_exc())
        if add:
            signal.show_log_text(
                f"\n🎉 操作已完成! 共有演员: {len(all_actor)}, 已有头像: {len(success)}, 没有头像: {len(failed)}, 下载失败: {len(download_failed)}, 没有资源: {len(no_pic)}"
            )
        else:
            signal.show_log_text(f"\n🎉 操作已完成! 共清理了 {len(actor_clear)} 个 .actors 文件夹!")
        return
