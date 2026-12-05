import contextlib
import random
import re
import urllib.parse
from typing import Any

import bs4
import zhconv

from ..base.translate import (
    get_translator_skip_reason,
    translate_with_engine,
)
from ..config.enums import EmbyAction, Language
from ..config.manager import manager
from ..config.models import Translator
from ..config.resources import resources
from ..consts import GITHUB_REPO, LOCAL_VERSION
from ..manual import ManualConfig
from ..models.emby import EMbyActressInfo
from ..signals import signal
from ..utils.language import is_english

WIKIDATA_API = "https://www.wikidata.org/w/api.php"
# Wikimedia 的 User-Agent 政策要求客户端明确标识自身并提供联系方式, 否则可能被无通知封禁,
# 同时要求默认请求 gzip 以降低带宽。原来复用浏览器随机 UA 属于冒充浏览器, 大批量补全演员时
# 更容易触发 UA 策略, 这里统一换成项目自己的标识。
# 参考 https://foundation.wikimedia.org/wiki/Policy:Wikimedia_Foundation_User-Agent_Policy
WIKIMEDIA_USER_AGENT = f"MDCx/{LOCAL_VERSION} (+https://github.com/{GITHUB_REPO})"
# 搜索结果里最多验证这么多个候选实体。候选描述里通常前两三个就命中，再多只是增加请求量
CANDIDATE_LIMIT = 5
# 出生地是 Wikidata 条目（P19），一个人名往往指向同一个都道府县条目。
# 缓存后同一批演员只会为每个县请求一次，几百个演员通常只剩 47 次以内。
_BIRTHPLACE_LABEL_CACHE: dict[str, str] = {}


def _wikimedia_headers(base: dict | None = None) -> dict[str, str]:
    """在调用方请求头上覆盖可识别 UA 与 gzip, 满足 Wikimedia 的 UA / 带宽要求。"""
    headers = dict(base or {})
    headers["User-Agent"] = WIKIMEDIA_USER_AGENT
    headers["Accept-Encoding"] = "gzip"
    return headers


def _claim_datavalue(entity: dict, pid: str) -> Any:
    """取某个属性的第一条值。缺属性时返回 None, 不再让整段外链解析一起失败。"""
    for claim in (entity.get("claims") or {}).get(pid) or []:
        datavalue = (claim.get("mainsnak") or {}).get("datavalue") or {}
        if "value" in datavalue:
            return datavalue["value"]
    return None


def _wikidata_birth(entity: dict) -> tuple[str, str]:
    """返回 (YYYY-MM-DD, YYYY)。precision < 日时只给年份, 避免写入非法日期。"""
    value = _claim_datavalue(entity, "P569")
    if not isinstance(value, dict):
        return "", ""
    match = re.match(r"[+-](\d{4})-(\d{2})-(\d{2})", str(value.get("time") or ""))
    if not match:
        return "", ""
    year, month, day = match.groups()
    if year == "0000":
        return "", ""
    try:
        precision = int(value.get("precision") or 11)
    except (TypeError, ValueError):
        precision = 11
    if precision >= 11 and month != "00" and day != "00":
        return f"{year}-{month}-{day}", year
    return "", year


def _wikidata_item_id(entity: dict, pid: str) -> str:
    value = _claim_datavalue(entity, pid)
    return str(value.get("id") or "") if isinstance(value, dict) else ""


def _wikidata_height(entity: dict) -> str:
    """P2048 身高。只接受厘米单位, 其它单位不做换算。"""
    value = _claim_datavalue(entity, "P2048")
    if not isinstance(value, dict):
        return ""
    if not str(value.get("unit") or "").endswith("Q174728"):
        return ""
    amount = str(value.get("amount") or "").lstrip("+")
    try:
        return str(int(float(amount)))
    except (TypeError, ValueError):
        return ""


def _format_birthplace(label: str) -> str:
    place = re.sub(r"^(日本国?|Japan)[·・\s]*", "", str(label or "").strip())
    if not place or place in ("日本", "Japan"):
        return ""
    emby_on = manager.config.emby_on
    if EmbyAction.ACTOR_INFO_JA in emby_on:
        return f"日本·{place}"
    place = place.replace("県", "县")
    if EmbyAction.ACTOR_INFO_ZH_TW in emby_on:
        return f"日本·{zhconv.convert(place, 'zh-hant')}"
    if EmbyAction.ACTOR_INFO_ZH_CN in emby_on:
        return f"日本·{zhconv.convert(place, 'zh-cn')}"
    return f"日本·{place}"


async def _get_birthplace_label(place_id: str) -> str:
    if place_id in _BIRTHPLACE_LABEL_CACHE:
        return _BIRTHPLACE_LABEL_CACHE[place_id]
    url = f"{WIKIDATA_API}?action=wbgetentities&ids={place_id}&props=labels&languages=ja|zh|en&format=json"
    async with manager.acquire_computed() as computed:
        res, _error = await computed.async_client.get_json(url, headers=_wikimedia_headers(computed.random_headers))
    label = ""
    if res:
        labels = ((res.get("entities") or {}).get(place_id) or {}).get("labels") or {}
        for lang in ("ja", "zh", "zh-hans", "zh-cn", "en"):
            value = (labels.get(lang) or {}).get("value")
            if value:
                label = str(value)
                break
    _BIRTHPLACE_LABEL_CACHE[place_id] = label
    return label


async def _apply_wikidata_claims(actor_info: EMbyActressInfo, entity: dict) -> None:
    """用 Wikidata 结构化字段兜底 HTML 解析。

    日文维基的资料表经常因为合并单元格、模板改版导致解析失败或字段缺失,
    而同一个条目里的 P569(生日)/P19(出生地)/P2048(身高) 是机器可读的,
    这里在解析网页之前先铺一层底, 网页解析成功时会按原逻辑覆盖。
    """
    birthday, year = _wikidata_birth(entity)
    if birthday and actor_info.birthday == "0000-00-00":
        actor_info.birthday = birthday
        actor_info.year = year or birthday[:4]
    elif year and actor_info.year in ("", "0000"):
        actor_info.year = year

    place_id = _wikidata_item_id(entity, "P19")
    if place_id and (not actor_info.locations or actor_info.locations == ["日本"]):
        location = _format_birthplace(await _get_birthplace_label(place_id))
        if location:
            actor_info.locations = [location]

    height = _wikidata_height(entity)
    # 启用数据库时身高由数据库标签提供, 这里再写会打出两个数值不同的「身高」
    if height and not manager.config.use_database:
        if not any(str(tag).startswith("身高") for tag in actor_info.tags):
            actor_info.tags.append(f"身高: {height}")


async def _search_wiki_candidates(actor_name: str) -> tuple[list[tuple[str, str]], str]:
    """按名字搜索 Wikidata 候选, 返回 [(qid, 描述)]。"""
    url = f"{WIKIDATA_API}?action=wbsearchentities&search={actor_name}&language=zh&format=json"
    async with manager.acquire_computed() as computed:
        res, error = await computed.async_client.get_json(url, headers=_wikimedia_headers(computed.random_headers))
    if res is None:
        return [], f"维基百科搜索结果请求失败: {error}"

    search_results = res.get("search") or []
    if not search_results:
        return [], "维基百科暂未收录"

    candidates: list[tuple[str, str]] = []
    for each_result in search_results:
        wiki_id = each_result.get("id")
        if not wiki_id:
            continue
        description = each_result.get("description") or ""
        # 有描述时按关键词筛掉同名导演/素人等; 无描述的先留着, 后面靠 sitelinks 判定
        if description:
            description_t = description.lower()
            if not any(kw.lower() in description_t for kw in ManualConfig.ACTRESS_WIKI_KEYWORDS):
                continue
        candidates.append((wiki_id, description))
        if len(candidates) >= CANDIDATE_LIMIT:
            break
    if not candidates:
        return [], "未找到匹配的演员信息"
    return candidates, ""


async def _get_wikidata_entities(wiki_ids: list[str]) -> tuple[dict | None, str]:
    """一次取回所有候选实体。

    原来逐个请求 Special:EntityData, 每个都是 301 跳转 + 全量实体(含 400 种语言的
    labels/aliases)。实测改成 wbgetentities 批量拉取后, 单实体 2.6s/80KB 降到 1.6s/70KB,
    候选多时也不再线性叠加。
    """
    if not wiki_ids:
        return {}, ""
    url = (
        f"{WIKIDATA_API}?action=wbgetentities&ids={'|'.join(wiki_ids)}"
        # sitelinks/urls 不能省: 只取 sitelinks 时返回 site/title 而没有 url, 取不到演员页地址
        "&props=claims|sitelinks|sitelinks/urls|descriptions&languages=ja|zh|en"
        "&sitefilter=jawiki|zhwiki|enwiki&format=json"
    )
    async with manager.acquire_computed() as computed:
        res, error = await computed.async_client.get_json(url, headers=_wikimedia_headers(computed.random_headers))
    if res is None:
        return None, error
    entities = res.get("entities")
    if not isinstance(entities, dict):
        return None, "维基百科实体数据格式异常"
    return entities, ""


async def search_wiki(actor_info: EMbyActressInfo) -> tuple[str | None, str]:
    """
    搜索维基百科演员信息

    Args:
        actor_info: 演员信息, 将填充 wiki 解析结果

    Returns:
        tuple: wiki 详情页 URL, 日志
    """
    try:
        actor_name = actor_info.name
        # 优先用日文去查找，其次繁体。wiki的搜索很烂，因为跨语言的原因，经常找不到演员
        actor_data = resources.get_actor_data(actor_name)
        actor_name_tw = ""
        if actor_data["has_name"]:
            actor_name = actor_data["jp"]
            actor_name_tw = actor_data["zh_tw"]
            if actor_name_tw == actor_name:
                actor_name_tw = ""
        else:
            actor_name = zhconv.convert(actor_name, "zh-hant")

        candidates, error = await _search_wiki_candidates(actor_name)
        if not candidates and actor_name_tw:
            candidates, error = await _search_wiki_candidates(actor_name_tw)
        if not candidates:
            return None, error or "维基百科暂未收录"

        entities, error = await _get_wikidata_entities([wiki_id for wiki_id, _ in candidates])
        if entities is None:
            return None, f"维基百科实体请求失败: {error}"

        for wiki_id, description_en in candidates:
            entity = entities.get(wiki_id)
            if not isinstance(entity, dict) or entity.get("missing") is not None:
                continue
            url, msg = await handle_search_res(entity, wiki_id, actor_info, description_en)
            if url is None:
                continue
            return url, msg
        return None, "未找到匹配的演员信息"
    except Exception as e:
        return None, f"搜索过程发生异常: {str(e)}"


async def get_detail(url: str, url_log: str, actor_info: EMbyActressInfo) -> tuple[bool, str]:
    """异步版本的_get_wiki_detail函数"""
    try:
        ja = "ja." in url
        emby_on = manager.config.emby_on
        async with manager.acquire_computed() as computed:
            res, error = await computed.async_client.get_text(url, headers=_wikimedia_headers(computed.random_headers))
        if res is None:
            return False, f"维基百科演员页请求失败: {error}"
        if "noarticletext mw-content-ltr" in res:
            return False, "维基百科演员页没有该词条"

        av_key = [
            "女优",
            "女優",
            "男优",
            "男優",
            "（AV）导演",
            "AV导演",
            "AV監督",
            "成人电影",
            "成人影片",
            "映画監督",
            "アダルトビデオ監督",
            "电影导演",
            "配音員",
            "配音员",
            "声優",
            "声优",
            "グラビアアイドル",
            "モデル",
        ]
        for key in av_key:
            if key in res:
                break
        else:
            return False, "页面内容未命中关键词，识别为非女优或导演"

        # 处理维基百科内容
        result, error = await parse_detail(res, url, url_log, actor_info, ja, emby_on)
        return result, error
    except Exception as e:
        return False, f"获取维基百科详情时发生异常: {str(e)}"
    finally:
        # 结构化字段在网页解析之后补, 这样资料表里的生日/出生地优先, claims 只兜底
        entity = getattr(actor_info, "wiki_entity", None)
        if isinstance(entity, dict):
            actor_info.wiki_entity = None
            await _apply_wikidata_claims(actor_info, entity)


def _is_av_identity(entity: dict, description_en: str) -> bool:
    """判断维基条目是否是 AV 从业者。

    同名条目里混着电影导演、声优、模特, 描述里只出现「映画監督」这类泛关键词时不能当成本人,
    否则会把别人的简介和生日写到演员身上。Fanza/Pornhub 编号或 AV 类描述才算确认。
    """
    if _claim_datavalue(entity, "P9781") or _claim_datavalue(entity, "P8720"):
        return True
    description = str(description_en or "").lower()
    av_keywords = (
        "av",
        "女优",
        "女優",
        "男优",
        "男優",
        "pornographic",
        "adult video",
        "adult film",
        "成人影片",
        "成人电影",
        "アダルト",
    )
    return any(keyword in description for keyword in av_keywords)


async def handle_search_res(
    entity: dict, wiki_id: str, actor_info: EMbyActressInfo, description_en: str
) -> tuple[str | None, str]:
    # 更新 descriptions
    description_zh = ""
    description_ja = ""
    try:
        descriptions = entity.get("descriptions") or {}
        if descriptions:
            try:
                description_zh = descriptions["zh"]["value"]
                description_ja = descriptions["ja"]["value"]
            except Exception:
                pass
            if description_en:
                if not description_zh:
                    en_zh = {
                        "Japanese AV idol": "日本AV女优",
                        "Japanese pornographic actress": "日本AV女优",
                        "Japanese idol": "日本偶像",
                        "Japanese pornographic film director": "日本AV影片导演",
                        "Japanese film director": "日本电影导演",
                        "pornographic actress": "日本AV女优",
                        "Japanese actress": "日本AV女优",
                        "gravure idol": "日本写真偶像",
                    }
                    temp_zh = en_zh.get(description_en)
                    if temp_zh:
                        description_zh = temp_zh
                if not description_ja:
                    en_ja: dict[str, str] = {
                        "Japanese AV idol": "日本のAVアイドル",
                        "Japanese pornographic actress": "日本のポルノ女優",
                        "Japanese idol": "日本のアイドル",
                        "Japanese pornographic film director": "日本のポルノ映画監督",
                        "Japanese film director": "日本の映画監督",
                        "pornographic actress": "日本のAVアイドル",
                        "Japanese actress": "日本のAVアイドル",
                        "gravure idol": "日本のグラビアアイドル",
                    }
                    temp_ja = en_ja.get(description_en)
                    if temp_ja:
                        description_ja = temp_ja
    except Exception:
        pass

    # 获取 Tmdb，Imdb，Twitter，Instagram等id
    # 逐个属性取值: 原来把 6 个属性塞进一个 try, 只要某个 id 缺失就会中断后面的属性,
    # 例如没有 Twitter 的演员会连带丢掉 Fanza 与 xHamster。
    url_log = ""
    provider_claims = (
        ("Tmdb", "P4985", "TheMovieDb: https://www.themoviedb.org/person/{} \n"),
        ("Imdb", "P345", "IMDb: https://www.imdb.com/name/{} \n"),
        ("Twitter", "P2002", "Twitter: https://twitter.com/{} \n"),
        ("Instagram", "P2003", "Instagram: https://www.instagram.com/{} \n"),
        ("Fanza", "P9781", "Fanza: https://actress.dmm.co.jp/-/detail/=/actress_id={} \n"),
    )
    for source, pid, template in provider_claims:
        value = _claim_datavalue(entity, pid)
        if not value or source in actor_info.provider_ids:
            continue
        value = str(value)
        actor_info.provider_ids[source] = value
        url_log += template.format(value)

    xhamster_id = _claim_datavalue(entity, "P8720")
    if xhamster_id and "xHamster" not in actor_info.provider_ids:
        actor_info.provider_ids["xHamster"] = f"https://xhamster.com/pornstars/{xhamster_id}"
        url_log += f"xHamster: https://xhamster.com/pornstars/{xhamster_id} \n"

    # 获取 wiki url 和 description
    try:
        sitelinks = entity.get("sitelinks") or {}
        if sitelinks:
            jawiki = sitelinks.get("jawiki")
            zhwiki = sitelinks.get("zhwiki")
            ja_url: str = jawiki.get("url") if jawiki else ""
            zh_url: str = zhwiki.get("url") if zhwiki else ""
            url_final = ""
            emby_on = manager.config.emby_on
            if EmbyAction.ACTOR_INFO_ZH_CN in emby_on:
                if zh_url:
                    url_final = zh_url.replace("zh.wikipedia.org/wiki/", "zh.m.wikipedia.org/zh-cn/")
                elif ja_url:
                    url_final = ja_url.replace("ja.", "ja.m.")

                if description_zh:
                    description_zh = zhconv.convert(description_zh, "zh-cn")
                    actor_info.taglines = [f"{description_zh}"]
                else:
                    if description_ja:
                        actor_info.taglines = [f"{description_ja}"]
                    elif description_en:
                        actor_info.taglines = [f"{description_en}"]
                    if EmbyAction.ACTOR_INFO_TRANSLATE in emby_on and (description_ja or description_en):
                        actor_info.taglines_translate = True

            elif EmbyAction.ACTOR_INFO_ZH_TW in emby_on:
                if zh_url:
                    url_final = zh_url.replace("zh.wikipedia.org/wiki/", "zh.m.wikipedia.org/zh-tw/")
                elif ja_url:
                    url_final = ja_url.replace("ja.", "ja.m.")

                if description_zh:
                    description_zh = zhconv.convert(description_zh, "zh-hant")
                    actor_info.taglines = [f"{description_zh}"]
                else:
                    if description_ja:
                        actor_info.taglines = [f"{description_ja}"]
                    elif description_en:
                        actor_info.taglines = [f"{description_en}"]

                    if EmbyAction.ACTOR_INFO_TRANSLATE in emby_on and (description_ja or description_en):
                        actor_info.taglines_translate = True

            elif ja_url:
                url_final = ja_url.replace("ja.", "ja.m.")
                if description_ja:
                    actor_info.taglines = [f"{description_ja}"]
                elif description_zh:
                    actor_info.taglines = [f"{description_zh}"]
                elif description_en:
                    actor_info.taglines = [f"{description_en}"]

            if url_final:
                # 结构化字段留到页面解析之后再补(见 get_detail), 保证网页里的资料优先
                actor_info.wiki_entity = entity
                # 走到这里说明候选已确认命中, 描述才能安全地当成标签写入
                if not actor_info.taglines and description_en:
                    actor_info.taglines = [description_en]
                actor_info.wiki_av_confirmed = _is_av_identity(entity, description_en)
                url_unquote = urllib.parse.unquote(url_final)
                url_log += f"Wikipedia: {url_unquote}"
                return url_final, url_log
            else:
                return None, "维基百科未获取到演员页 url"
        return None, "维基百科处理失败"
    except Exception:
        return None, "维基百科数据处理异常"


async def parse_detail(
    res: str, url: str, url_log: str, actor_info: EMbyActressInfo, ja: bool, emby_on: list[EmbyAction]
) -> tuple[bool, str]:
    """处理维基百科页面内容的辅助函数"""
    try:
        res = re.sub(r"<a href=\"#cite_note.*?</a>", "", res)  # 替换[1],[2]等注释
        soup = bs4.BeautifulSoup(res, "lxml")
        actor_output = soup.find(class_="mw-parser-output")

        if not actor_output or not isinstance(actor_output, bs4.Tag):
            return False, "无法解析维基百科页面内容"

        # 开头简介
        overview = _extract_introduction(actor_output)

        # 个人资料
        # 只在没有出生地时兜底成「日本」: 结构化字段或数据库已经给出具体都道府县时不能覆盖
        if not actor_info.locations:
            actor_info.locations = ["日本"]
        try:
            overview = _process_personal_profile(actor_output, actor_info, overview, url, ja, emby_on)
        except ValueError as e:
            return False, str(e)

        # 提取人物介绍和个人经历
        actor_introduce_0 = actor_output.find(id="mf-section-0")

        # 人物
        with contextlib.suppress(Exception):
            overview += _extract_section_content(actor_output, actor_introduce_0, "人物", "人物介绍")

        # 简历
        try:
            keywords = [
                "简历",
                "簡歷",
                "个人简历",
                "個人簡歷",
                "略歴",
                "経歴",
                "来歴",
                "生平",
                "生平与职业生涯",
                "略歴・人物",
            ]
            for keyword in keywords:
                content = _extract_section_content(actor_output, actor_introduce_0, keyword, "个人经历")
                if content:
                    overview += content
                    break
        except Exception:
            pass

        # 翻译
        try:
            overview = await _process_translation(actor_info, overview, ja, emby_on)
        except Exception as e:
            return False, f"翻译处理过程中发生异常: {str(e)}"

        # 外部链接和最终处理
        overview = _finalize_overview(overview, url_log, res, actor_info, emby_on)
        actor_info.overview = overview

        return True, ""

    except Exception as e:
        return False, f"处理维基百科页面内容时发生异常: {str(e)}"


def _extract_introduction(actor_output: bs4.Tag) -> str:
    """提取开头简介"""
    actor_introduce_0 = actor_output.find(id="mf-section-0")
    overview = ""
    if not actor_introduce_0 or not isinstance(actor_introduce_0, bs4.Tag):
        return overview

    begin_intro = actor_introduce_0.find_all("p")
    for each in begin_intro:
        if isinstance(each, bs4.Tag):
            info = each.get_text("", strip=True)
            overview += info + "\n"
    return overview


def _collect_profile_pairs(table: bs4.Tag, depth: int = 0) -> list[tuple[str, str]]:
    """把资料表展开成 (标签, 值) 列表。

    资料表里常见「身高／体重」「三围」这类行, 值是一个嵌套子表格(公制/英制换算)。
    直接取外层 td 的文本会把子表格的标签和值黏成一整串, 这里递归进子表格按行取值。
    """
    pairs: list[tuple[str, str]] = []
    for row in table.find_all("tr"):
        if row.find_parent("table") is not table:
            continue
        key_cell = row.find(attrs={"scope": "row"}) or row.find("th")
        value_cells = row.find_all("td", recursive=False) or row.find_all("td")
        if not isinstance(key_cell, bs4.Tag) or not value_cells:
            continue

        key = key_cell.get_text().strip()
        value_cell = value_cells[0]
        nested = value_cell.find("table") if depth < 2 else None
        if isinstance(nested, bs4.Tag):
            inner = _collect_profile_pairs(nested, depth + 1)
            if inner:
                pairs.extend(inner)
                continue

        value = value_cell.get_text("", strip=True)
        if key and value:
            pairs.append((key, value))
    return pairs


def _process_personal_profile(
    actor_output: bs4.Tag, actor_info: EMbyActressInfo, overview: str, url: str, ja: bool, emby_on: list[EmbyAction]
) -> str:
    """处理个人资料表格。

    原来靠「th[scope=row] 数量 == 无合并单元格的 td 数量」对齐, 一旦页面出现合并单元格
    或模板改版就直接 raise ValueError, 导致整篇 wiki(简介/生日/外链)全部作废。
    改成按 tr 行取 key/value, 缺行跳过, 页面改版只会少几个字段而不会整体失败。
    """
    actor_profile = actor_output.find("table", class_=["infobox", "infobox vcard plainlist"])
    if not actor_profile or not isinstance(actor_profile, bs4.Tag):
        return overview

    pairs = _collect_profile_pairs(actor_profile)
    if not pairs:
        return overview

    bday_element = actor_output.find(class_="bday")
    bday = f"({bday_element.get_text('', strip=True)})" if bday_element and isinstance(bday_element, bs4.Tag) else ""

    overview += "\n===== 个人资料 =====\n"
    for info_left, raw_value in pairs:
        info_right = raw_value.replace(bday, "")
        overview += f"{info_left}: {info_right}\n"

        _process_birth_info(info_left, info_right, actor_info)
        _process_location_info(info_left, info_right, actor_info, ja, emby_on)

    return overview


def _process_birth_info(info_left: str, info_right: str, actor_info: EMbyActressInfo) -> None:
    """处理出生信息。

    只在生日未知时补: 服务器/数据库已有生日时, 同名条目的生日往往是另一个人的,
    写进去会把原来的正确值覆盖掉(实测「森川圭」被 1964 年的同名导演顶替)。
    """
    if "出生" not in info_left and "生年" not in info_left:
        return
    if actor_info.birthday != "0000-00-00":
        return

    result = re.findall(r"(\d+)年(\d+)月(\d+)日", info_right)
    if not result:
        return

    result = result[0]
    year = str(result[0]) if len(result[0]) == 4 else "19" + str(result[0]) if len(result[0]) == 2 else "1970"
    month = str(result[1]) if len(result[1]) == 2 else "0" + str(result[1])
    day = str(result[2]) if len(result[2]) == 2 else "0" + str(result[2])
    birthday = f"{year}-{month}-{day}"
    actor_info.birthday = birthday
    actor_info.year = year


def _process_location_info(
    info_left: str, info_right: str, actor_info: EMbyActressInfo, ja: bool, emby_on: list[EmbyAction]
) -> None:
    """处理出身地信息。

    同样只补缺: 已经有具体都道府县时不再覆盖, 避免同名条目把出生地改到别处。
    """
    if "出身地" not in info_left and "出道地点" not in info_left:
        return
    if actor_info.locations and actor_info.locations != ["日本"]:
        return

    location = re.findall(r"[^ →]+", info_right)
    if not location:
        return

    location = location[0]
    if location == "日本":
        return

    if ja and EmbyAction.ACTOR_INFO_TRANSLATE in emby_on and EmbyAction.ACTOR_INFO_JA not in emby_on:
        location = location.replace("県", "县")
        if EmbyAction.ACTOR_INFO_ZH_CN in emby_on:
            location = zhconv.convert(location, "zh-cn")
        elif EmbyAction.ACTOR_INFO_ZH_TW in emby_on:
            location = zhconv.convert(location, "zh-hant")

    location = "日本·" + location.replace("日本・", "").replace("日本·", "").replace("日本", "")
    actor_info.locations = [f"{location}"]


def _extract_section_content(
    actor_output: bs4.Tag, actor_introduce_0: Any, section_name: str, section_title: str
) -> str:
    """提取指定章节内容的通用函数"""
    if not actor_introduce_0 or not isinstance(actor_introduce_0, bs4.Tag):
        return ""

    toctext_element = actor_introduce_0.find(class_="toctext", string=section_name)
    if not toctext_element or not isinstance(toctext_element, bs4.Tag):
        return ""

    sibling = toctext_element.find_previous_sibling()
    if not sibling or not isinstance(sibling, bs4.Tag) or not hasattr(sibling, "string") or not sibling.string:
        return ""

    s = sibling.string
    if not s:
        return ""

    ff = actor_output.find(id=f"mf-section-{s}")
    if not ff or not isinstance(ff, bs4.Tag):
        return ""

    content = f"\n===== {section_title} =====\n"
    actor_1 = ff.find_all(["p", "li"])
    for each in actor_1:
        if isinstance(each, bs4.Tag):
            info = each.get_text("", strip=True)
            content += info + "\n"

    return content


async def _process_translation(actor_info: EMbyActressInfo, overview: str, ja: bool, emby_on: list[EmbyAction]) -> str:
    """处理翻译逻辑"""
    tag_trans = actor_info.taglines_translate
    if not (ja or tag_trans) or EmbyAction.ACTOR_INFO_TRANSLATE not in emby_on or EmbyAction.ACTOR_INFO_JA in emby_on:
        return overview

    translate_by_list = manager.config.translate_config.translate_by.copy()
    random.shuffle(translate_by_list)

    if not translate_by_list:
        return overview

    overview_req = overview if ja and overview else ""
    tag_req = actor_info.taglines[0] if tag_trans else ""

    # 英文标签单独翻译
    if tag_req and is_english(tag_req):
        tag_req = await _translate_english_tag(tag_req, translate_by_list, actor_info)

    # 翻译内容
    if overview_req or tag_req:
        overview = await _translate_content(tag_req, overview_req, translate_by_list, actor_info, overview)

    return overview


def _get_actor_info_translate_language(emby_on: list[EmbyAction]) -> Language:
    if EmbyAction.ACTOR_INFO_ZH_TW in emby_on:
        return Language.ZH_TW
    return Language.ZH_CN


async def _translate_english_tag(tag_req: str, translate_by_list: list[Translator], actor_info: EMbyActressInfo) -> str:
    """翻译英文标签"""
    target_language = _get_actor_info_translate_language(manager.config.emby_on)
    for each in translate_by_list:
        if skip_reason := get_translator_skip_reason(each):
            signal.add_log(f"⚠️ 翻译跳过 ({each}) {skip_reason}")
            continue

        result = await translate_with_engine(
            each,
            tag_req,
            "",
            title_language=target_language,
            outline_language=target_language,
        )
        if not result.translated_title:
            reason = result.title_error or result.error or "未获得有效翻译结果"
            signal.add_log(f"❌ 翻译失败 ({each}) {reason}")
            continue
        actor_info.taglines = [result.title]
        return ""  # 清空tag_req表示已翻译
    return tag_req


async def _translate_content(
    tag: str, overview_req: str, translators: list[Translator], info: EMbyActressInfo, overview: str
) -> str:
    """翻译主要内容"""
    target_language = _get_actor_info_translate_language(manager.config.emby_on)
    for each in translators:
        if skip_reason := get_translator_skip_reason(each):
            signal.add_log(f"⚠️ 翻译跳过 ({each}) {skip_reason}")
            continue

        result = await translate_with_engine(
            each,
            tag,
            overview_req,
            title_language=target_language,
            outline_language=target_language,
        )
        if not (result.translated_title or result.translated_outline):
            signal.add_log(f"❌ 翻译失败 ({each}) {result.error}")
            continue
        translated = False
        if tag and result.translated_title:
            info.taglines = [result.title]
            translated = True
        if overview_req and result.translated_outline:
            overview = _clean_translated_overview(result.outline)
            translated = True
        if translated:
            break
    return overview


def _clean_translated_overview(overview: str) -> str:
    """清理翻译后的概述文本"""
    replacements = [
        ("\n= = = = = = = = = =个人资料\n", "\n===== 个人资料 =====\n"),
        ("\n=====人物介绍\n", "\n===== 人物介绍 =====\n"),
        ("\n= = = = =个人鉴定= = = = =\n", "\n===== 个人经历 =====\n"),
        ("\n=====个人日历=====\n", "\n===== 个人经历 =====\n"),
        ("\n=====个人费用=====\n", "\n===== 个人资料 =====\n"),
        ("\n===== 个人协助 =====\n", "\n===== 人物介绍 =====\n"),
        ("\n===== 个人经济学 =====\n", "\n===== 个人经历 =====\n"),
        ("\n===== 个人信息 =====\n", "\n===== 个人资料 =====\n"),
        ("\n===== 简介 =====\n", "\n===== 人物介绍 =====\n"),
        (":", ": "),
    ]

    for old, new in replacements:
        overview = overview.replace(old, new)

    overview += "\n"

    if "=====\n" not in overview:
        overview = overview.replace(" ===== 个人资料 ===== ", "\n===== 个人资料 =====\n")
        overview = overview.replace(" ===== 人物介绍 ===== ", "\n===== 人物介绍 =====\n")
        overview = overview.replace(" ===== 个人经历 ===== ", "\n===== 个人经历 =====\n")

    return overview


def _finalize_overview(
    overview: str, url_log: str, res: str, actor_info: EMbyActressInfo, emby_on: list[EmbyAction]
) -> str:
    """最终处理概述信息"""
    # 外部链接
    overview += f"\n===== 外部链接 =====\n{url_log}"
    overview = overview.replace("\n", "<br>").replace("这篇报道有多个问题。请协助改善和在笔记页上的讨论。", "").strip()

    # 设置默认标签
    if not actor_info.taglines:
        if "AV監督" in res:
            if EmbyAction.ACTOR_INFO_ZH_CN in emby_on:
                actor_info.taglines = ["日本成人影片导演"]
            elif EmbyAction.ACTOR_INFO_ZH_TW in emby_on:
                actor_info.taglines = ["日本成人影片導演"]
            elif EmbyAction.ACTOR_INFO_JA in emby_on:
                actor_info.taglines = ["日本のAV監督"]
        elif "女優" in res or "女优" in res:
            if EmbyAction.ACTOR_INFO_ZH_CN in emby_on:
                actor_info.taglines = ["日本AV女优"]
            elif EmbyAction.ACTOR_INFO_ZH_TW in emby_on:
                actor_info.taglines = ["日本AV女優"]
            elif EmbyAction.ACTOR_INFO_JA in emby_on:
                actor_info.taglines = ["日本のAV女優"]

    # 语言特定处理
    if EmbyAction.ACTOR_INFO_ZH_TW in emby_on and overview:
        overview = zhconv.convert(overview, "zh-hant")
    elif EmbyAction.ACTOR_INFO_ZH_CN in emby_on and overview:
        overview = zhconv.convert(overview, "zh-cn")

    if EmbyAction.ACTOR_INFO_ZH_TW in emby_on and actor_info.taglines:
        actor_info.taglines = [zhconv.convert(each, "zh-hant") for each in actor_info.taglines]
    elif EmbyAction.ACTOR_INFO_ZH_CN in emby_on and actor_info.taglines:
        actor_info.taglines = [zhconv.convert(each, "zh-cn") for each in actor_info.taglines]
    elif EmbyAction.ACTOR_INFO_JA in emby_on:
        overview = overview.replace("== 个人资料 ==", "== 個人情報 ==")
        overview = overview.replace("== 人物介绍 ==", "== 人物紹介 ==")
        overview = overview.replace("== 个人经历 ==", "== 個人略歴 ==")
        overview = overview.replace("== 外部链接 ==", "== 外部リンク ==")

    return overview
