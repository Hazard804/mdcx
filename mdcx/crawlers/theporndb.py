#!/usr/bin/env python3
import asyncio
import os.path
import re
from collections.abc import Callable
from datetime import datetime
from difflib import SequenceMatcher
from typing import Literal, override
from urllib.parse import quote, urlencode

import oshash

from ..base.number import remove_escape_string
from ..config.enums import Switch, Website
from ..config.manager import manager
from ..number import long_name
from .base import BaseCrawler, Context, CralwerException, CrawlerData

TheporndbKind = Literal["scenes", "movies"]


def similarity(a, b):
    return SequenceMatcher(None, a, b).ratio()


def is_rate_limited(error) -> bool:
    """
    判断错误是否属于站点限流。

    ThePornDB 的限流由 Cloudflare 计数窗口触发（HTTP 429）；等待窗口恢复超时后，
    `web_async` 返回的是「站点限流冷却中，跳过本次请求」，同样属于限流，
    继续尝试下一个类型只会消耗同一份配额。
    """
    text = str(error or "")
    return "429" in text or "限流" in text


def get_year(release):
    try:
        return re.findall(r"\d{4}", release)[0]
    except Exception:
        return ""


def iter_names(items) -> list[str]:
    """从 `[{name: ...}, ...]` 结构里取出非空名称，容忍 None 与脏数据。"""
    names = []
    for each in items or []:
        name = each.get("name") if isinstance(each, dict) else None
        if name:
            names.append(str(name))
    return names


def day_diff(lhs: str, rhs: str) -> int | None:
    """返回两个 YYYY-MM-DD 日期相差的天数（绝对值），任一侧解析失败返回 None。"""
    try:
        return abs((datetime.strptime(lhs, "%Y-%m-%d") - datetime.strptime(rhs, "%Y-%m-%d")).days)
    except (TypeError, ValueError):
        return None


def get_number(series, release, title):
    try:
        if series and release:
            return series.replace(" ", "") + "." + re.findall(r"\d{2}-\d{2}-\d{2}", release)[0].replace("-", ".")
    except Exception:
        pass
    return title


def read_data(data, kind: TheporndbKind):
    title = data.get("title") or ""
    outline = data.get("description")
    outline = "" if not outline else outline.replace("＜p＞", "").replace("＜/p＞", "")
    release = data.get("date") or ""
    trailer = data.get("trailer") or ""
    try:
        cover = data["background"]["large"]
    except Exception:
        cover = data.get("image")
    cover = cover or ""
    try:
        poster = data["posters"]["large"]
    except Exception:
        poster = data.get("poster")
    poster = poster or ""
    try:
        runtime = str(int(int(data.get("duration")) / 60))
    except Exception:
        runtime = ""
    try:
        series = data["site"]["name"]
    except Exception:
        series = ""
    try:
        studio = data["site"]["network"]["name"]
    except Exception:
        studio = ""
    publisher = studio
    # 接口返回的是 directors 数组（不是 director 对象），早期实现按单数取值导致导演恒空
    directors = iter_names(data.get("directors"))
    tag_list = iter_names(data.get("tags"))
    slug = data.get("slug") or ""
    real_url = f"https://api.theporndb.net/{kind}/{slug}" if slug else ""
    all_actor_list = []
    actor_list = []
    for each in data.get("performers") or []:
        name = each.get("name") if isinstance(each, dict) else None
        if not name:
            continue
        all_actor_list.append(name)
        # 少数早期条目缺少 parent.extras.gender，取不到性别时按演员保留，
        # 避免一条脏数据把后面的演员全部截断
        try:
            gender = each["parent"]["extras"]["gender"]
        except (KeyError, TypeError):
            gender = ""
        if gender != "Male":
            actor_list.append(name)
    number = get_number(series, release, title)
    return CrawlerData(
        number=number,
        title=title,
        originaltitle=title,
        actors=actor_list,
        all_actors=all_actor_list,
        outline=outline,
        originalplot=outline,
        tags=tag_list,
        release=release,
        year=get_year(release),
        runtime=runtime,
        score="",
        series=series,
        directors=directors,
        studio=studio,
        publisher=publisher,
        thumb=cover,
        poster=poster,
        extrafanart=[],
        trailer=trailer,
        image_download=False,
        mosaic="无码",
        external_id=real_url,
        wanted="",
    )


def get_real_url(
    res_search,
    file_path: str,
    series_ex: str,
    date: str,
    kind: TheporndbKind,
    *,
    debug: Callable[[str], None] | None = None,
) -> tuple[str, dict] | None:
    """
    从搜索结果里挑出与当前文件最匹配的一条。

    Returns:
        (详情地址, 条目数据)；未匹配返回 None。条目数据与详情接口返回的字段一致
        （只少 markers/movies/scenes，均未被使用），调用方可以直接复用，省掉详情请求。
    """
    search_data = res_search.get("data") if isinstance(res_search, dict) else None
    if not search_data:
        return None

    file_name = os.path.split(file_path)[1].lower()
    new_file_name = re.findall(r"[\.-_]\d{2}\.\d{2}\.\d{2}(.+)", file_name)
    new_file_name = new_file_name[0] if new_file_name else file_name
    actor_number = len(new_file_name.replace(".and.", "&").split("&"))
    temp_file_path_space = re.sub(r"[\W_]", " ", file_path.lower()).replace("  ", " ").replace("  ", " ")
    temp_file_path_nospace = temp_file_path_space.replace(" ", "")

    # 候选按可信度分层：日期完全命中 > 日期相差一天 > 标题命中 > 演员全命中
    res_date_list: list[tuple[str, str, dict]] = []
    res_near_date_list: list[tuple[str, str, dict]] = []
    res_title_list: list[tuple[str, str, dict]] = []
    res_actor_list: list[tuple[str, str, dict]] = []

    for each in search_data:
        # 单条数据缺字段不应影响其余候选，逐条兜住并把原因记到调试日志
        try:
            res_id_url = f"https://api.theporndb.net/{kind}/{each['slug']}"
            try:
                res_series = each["site"]["short_name"]
            except Exception:
                res_series = ""
            try:
                res_url = each["site"]["url"].replace("-", "")
            except Exception:
                res_url = ""
            res_date = each.get("date") or ""
            res_title_space = re.sub(r"[\W_]", " ", (each.get("title") or "").lower())
            res_title_nospace = res_title_space.replace(" ", "")
            actor_names = []
            for a in each.get("performers") or []:
                name = a.get("name") if isinstance(a, dict) else None
                if name:
                    actor_names.append(re.sub(r"[\W_]", " ", name.lower()))
            actor_list_nospace = [name.replace(" ", "") for name in actor_names]
            res_actor_title_space = (" ".join(actor_names) + " " + res_title_space).replace("  ", " ")

            if series_ex:
                if series_ex == res_series or series_ex in res_url:
                    # 文件名日期与站点收录日期常差一天（发布日/收录日），放宽到 ±1 天
                    diff = day_diff(date, res_date) if date and res_date else None
                    if diff == 0:
                        res_date_list.append((res_id_url, res_actor_title_space, each))
                    elif diff == 1:
                        res_near_date_list.append((res_id_url, res_actor_title_space, each))
                    elif res_title_nospace in temp_file_path_nospace:
                        res_title_list.append((res_id_url, res_actor_title_space, each))
                    elif actor_list_nospace and len(actor_list_nospace) >= actor_number:
                        for a in actor_list_nospace:
                            if a not in temp_file_path_nospace:
                                break
                        else:
                            res_actor_list.append((res_id_url, res_actor_title_space, each))
                elif date and res_date == date and res_title_nospace in temp_file_path_nospace:
                    res_title_list.append((res_id_url, res_actor_title_space, each))
            elif kind == "scenes" or res_title_nospace in temp_file_path_nospace:
                res_title_list.append((res_id_url, res_actor_title_space, each))
        except Exception as e:
            if debug:
                slug = each.get("slug") if isinstance(each, dict) else ""
                debug(f"候选匹配失败，已跳过（{slug or '未知条目'}）: {e}")
            continue

    for candidate_list in (res_date_list, res_near_date_list, res_title_list, res_actor_list):
        if len(candidate_list) == 1:
            return candidate_list[0][0], candidate_list[0][2]
        if len(candidate_list):
            best = max(candidate_list, key=lambda item: similarity(item[1], temp_file_path_space))
            return best[0], best[2]
    return None


def get_search_keyword(file_path):
    file_path = remove_escape_string(file_path)
    file_name = os.path.basename(file_path.replace("\\", "/")).replace(",", ".")
    file_name = os.path.splitext(file_name)[0]

    temp_number = re.findall(r"(([A-Z0-9-\.]{2,})[-_\. ]{1}2?0?(\d{2}[-\.]\d{2}[-\.]\d{2}))", file_path)
    keyword_list = []
    series_ex = ""
    date = ""
    if temp_number:
        full_number, series_ex, date = temp_number[0]
        series_ex = long_name(series_ex.lower().replace("-", "").replace(".", ""))
        date = "20" + date.replace(".", "-")
        keyword_list.append(series_ex + " " + date)
        temp_title = re.sub(r"[-_&\.]", " ", file_name.replace(full_number, "")).strip()
        temp_title_list = []
        [temp_title_list.append(i) for i in temp_title.split(" ") if i and i != series_ex]
        keyword_list.append(series_ex + " " + " ".join(temp_title_list[:2]))
    else:
        keyword_list.append(" ".join(file_name.split(".")[:2]).replace("-", " "))
    # 清理空白与重复关键词：系列名后没有标题时会拼出尾随空格，
    # 两个关键词相同也只会白白多打一次请求
    keyword_list = [keyword.strip() for keyword in keyword_list]
    keyword_list = [keyword for keyword in keyword_list if keyword]
    return list(dict.fromkeys(keyword_list)), series_ex, date


class TheporndbCrawler(BaseCrawler):
    @classmethod
    @override
    def site(cls) -> Website:
        return Website.THEPORNDB

    @classmethod
    @override
    def prefer_site_number(cls) -> bool:
        # 欧美内容没有固定番号体系, 文件名识别出的「番号」往往就是整串文件名,
        # 站点用「系列.日期」生成的编号才是可用于命名的标识
        return True

    @classmethod
    @override
    def base_url_(cls) -> str:
        return "https://api.theporndb.net"

    def _headers(self):
        api_token = manager.config.theporndb_api_token
        if not api_token:
            raise CralwerException("请添加 API Token 后刮削！（「设置」-「网络」-「API Token」）")
        return {
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/111.0.0.202 Safari/537.36",
        }

    @override
    async def _run(self, ctx: Context):
        errors = []
        # 指定了详情地址时直接抓取，不需要文件哈希；否则每个文件只算一次，两个类型共用
        file_hash = "" if ctx.input.appoint_url else await self._compute_file_hash(ctx)
        for kind in ("scenes", "movies"):
            try:
                data = await self._scrape_kind(ctx, kind, file_hash)
                result = data.to_result()
                result.source = self.site().value
                ctx.debug("数据获取成功！")
                return result
            except Exception as e:
                errors.append(f"{kind}: {e}")
                ctx.debug(f"{kind} 获取失败，尝试下一类型: {e}")
                # 两个类型打的是同一主机、同一份配额，命中限流时换类型只会在
                # 同一个限流窗口内再消耗一轮请求，直接终止并让上层记录失败
                if is_rate_limited(e):
                    ctx.debug("命中站点限流，跳过剩余类型")
                    break
        raise CralwerException("；".join(errors))

    async def _compute_file_hash(self, ctx: Context) -> str:
        """
        计算文件 oshash，供 scenes / movies 两个分支共用。

        计算需要读文件头尾各 64KB，同步调用会阻塞事件循环，放到线程里执行；
        文件不存在或过小时返回空串，退回文件名搜索，与原有行为一致。
        """
        file_path = str(ctx.input.file_path or f"{ctx.input.number}.mp4")
        try:
            return await asyncio.to_thread(oshash.oshash, file_path)
        except Exception:
            return ""

    async def _scrape_kind(self, ctx: Context, kind: TheporndbKind, file_hash: str) -> CrawlerData:
        headers = self._headers()
        file_path = str(ctx.input.file_path or f"{ctx.input.number}.mp4")
        real_url = ctx.input.appoint_url.replace("//theporndb", "//api.theporndb")
        real_url = real_url.replace("/scenes/", f"/{kind}/").replace("/movies/", f"/{kind}/") if real_url else ""
        hash_data = None
        matched_data = None

        if not real_url:
            use_hash = kind == "movies" or Switch.THEPORNDB_NO_HASH not in manager.config.switch_on
            if use_hash and file_hash:
                try:
                    hash_url = f"{self.base_url}/{kind}/hash/{file_hash}"
                    ctx.debug(f"请求地址: {hash_url}")
                    ctx.debug_info.search_urls = [*(ctx.debug_info.search_urls or []), hash_url]
                    hash_search, error = await self.async_client.get_json(hash_url, headers=headers)
                    if hash_search is None:
                        if "HTTP 401" in str(error):
                            raise CralwerException(f"请检查 API Token 是否正确: {manager.config.theporndb_api_token}")
                        if is_rate_limited(error):
                            # 限流时继续文件名搜索只会消耗同一份配额，直接交给上层判定失败
                            raise CralwerException(f"请求错误: {error}")
                        ctx.debug(f"Hash 请求失败，继续文件名搜索: {error}")
                        hash_search = {}
                    hash_data = hash_search.get("data")
                    if hash_data:
                        return read_data(hash_data, kind)
                except CralwerException:
                    raise
                except Exception:
                    pass

            search_keyword_list, series_ex, date = get_search_keyword(file_path)
            if not search_keyword_list:
                raise CralwerException(f"无法从文件名提取搜索关键词: {file_path}")
            last_search_url = ""
            matched_url = ""
            for index, search_keyword in enumerate(search_keyword_list):
                query = "parse" if kind == "scenes" else "q"
                # 关键词含空格（系列名 + 日期），必须编码后再拼接，
                # 否则会被 URL 校验当作异常字符串，刷出大量无意义的清理日志
                # per_page 上限为 25：接口对超过 25 的取值直接返回 422，整个搜索会失败
                params = urlencode({query: search_keyword, "per_page": 25}, quote_via=quote)
                last_search_url = f"{self.base_url}/{kind}?{params}"
                ctx.debug(f"请求地址: {last_search_url}")
                ctx.debug_info.search_urls = [*(ctx.debug_info.search_urls or []), last_search_url]
                res_search, error = await self.async_client.get_json(last_search_url, headers=headers)
                if res_search is None:
                    if "HTTP 401" in str(error):
                        raise CralwerException(f"请检查 API Token 是否正确: {manager.config.theporndb_api_token}")
                    raise CralwerException(f"请求错误: {error}")

                matched = get_real_url(res_search, file_path, series_ex, date, kind, debug=ctx.debug)
                if matched:
                    matched_url, matched_data = matched
                    break
                # 首个关键词已有结果但没有匹配项，说明站点确实没有对应内容；
                # 第二个关键词更宽泛，继续搜只会多消耗一次配额（站点有请求数配额）
                if index == 0 and isinstance(res_search, dict) and res_search.get("data"):
                    break
            if matched_data is None:
                raise CralwerException(f"未找到匹配的内容: {last_search_url}")
            real_url = matched_url

        ctx.debug(f"番号地址: {real_url}")
        ctx.debug_info.detail_urls = [*(ctx.debug_info.detail_urls or []), real_url]
        if matched_data is not None:
            # 搜索接口返回的条目已包含详情页全部字段（多出的 markers/movies/scenes 均未使用），
            # 直接复用，省掉一次详情请求
            return read_data(matched_data, kind)
        res_real, error = await self.async_client.get_json(real_url, headers=headers)
        if res_real is None:
            if "HTTP 401" in str(error):
                raise CralwerException(f"请检查 API Token 是否正确: {manager.config.theporndb_api_token}")
            raise CralwerException(f"请求错误: {error}")

        real_data = res_real.get("data")
        if not real_data:
            raise CralwerException(f"未获取正确数据: {real_url}")
        return read_data(real_data, kind)

    @override
    async def _generate_search_url(self, ctx: Context) -> list[str] | str | None:
        return None

    @override
    async def _parse_search_page(self, ctx: Context, html, search_url: str) -> list[str] | str | None:
        return None

    @override
    async def _parse_detail_page(self, ctx: Context, html, detail_url: str) -> CrawlerData | None:
        return None
