"""TMDb 演员资料补充。"""

import re
from typing import Any

import zhconv

from ..config.enums import EmbyAction
from ..config.manager import manager
from ..config.resources import resources

TMDB_API_BASE = "https://api.themoviedb.org/3"
# 名字预筛没命中时要回退到详情校验, 这里限制次数, 避免每个演员都拉满 5 份详情
MAX_DETAIL_LOOKUPS = 2
# 维基百科已给出 TMDb 人物 id 时直接取详情, 这里做一层缓存, 同一次任务里重复演员不再重复请求
_PERSON_CACHE: dict[str, dict[str, Any]] = {}


def _normalize_name(value: str) -> str:
    return "".join(char.casefold() for char in value if char.isalnum())


def _name_variants(name: str) -> list[str]:
    """简体/繁体写法经常只差一个字(圣/聖、桥/橋), TMDb 返回的写法未必与媒体库一致。

    映射表未收录的演员只能拿媒体库里的名字去搜, 这里补上简繁两种写法参与搜索和比对,
    否则「高橋圣子」会被判成与 TMDb 的「高桥圣子」不同名而漏掉。
    """
    variants = [name, zhconv.convert(name, "zh-cn"), zhconv.convert(name, "zh-hant")]
    return list(dict.fromkeys(value for value in variants if value))


def _language(emby_on: list[EmbyAction]) -> str:
    if EmbyAction.ACTOR_INFO_ZH_TW in emby_on:
        return "zh-TW"
    if EmbyAction.ACTOR_INFO_ZH_CN in emby_on:
        return "zh-CN"
    return "ja-JP"


async def _get_json(path: str, params: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Use the shared HTTP client so proxy, timeout, retry, and host throttling apply."""
    api_key = manager.config.tmdb_api_key.strip()
    if not api_key:
        return None, "TMDb API 密钥未填写"

    async with manager.acquire_computed() as computed:
        response, error = await computed.async_client.request(
            "GET",
            f"{TMDB_API_BASE}{path}",
            params={**params, "api_key": api_key},
            retry_count=3,
        )
    if response is None:
        return None, error
    try:
        payload = response.json()
    except Exception as e:
        return None, f"TMDb JSON 解析失败: {e}"
    if not isinstance(payload, dict):
        return None, "TMDb 返回了非对象数据"
    return payload, ""


async def get_tmdb_actor_data(
    actor_name: str, emby_on: list[EmbyAction], tmdb_id: str = ""
) -> tuple[dict[str, Any] | None, str]:
    """按本地演员名搜索并校验 TMDb 人物，避免把同名结果写入媒体库。

    `tmdb_id` 来自维基百科 P4985 时直接取详情:
    省掉一次搜索和逐候选校验, 也避免同名结果被误判。
    """
    api_key = manager.config.tmdb_api_key.strip()
    if not api_key:
        return None, ""

    if tmdb_id and str(tmdb_id).strip().isdigit():
        detail, _error = await _get_person(str(tmdb_id).strip(), emby_on)
        if detail is not None:
            return detail, ""
        # 直连失败(人物被合并/删除)时退回搜索, 不直接把错误抛给调用方

    name_data = resources.get_actor_data(actor_name)
    # 映射表命中时用表里的中日文名; 未命中时至少补上简繁两种写法再参与比对
    candidates = [
        actor_name,
        *name_data.get("keyword", []),
        name_data.get("jp"),
        name_data.get("zh_cn"),
        name_data.get("zh_tw"),
    ]
    known_names: set[str] = set()
    for value in candidates:
        if value and str(value).strip():
            known_names.update(_name_variants(str(value).strip()))
    normalized_names = {_normalize_name(value) for value in known_names}
    if not normalized_names:
        return None, "TMDb 未获得有效演员名称"

    preferred_name = str(name_data.get("jp") or actor_name).strip()
    # 只在上一条搜索没有结果时才用下一种写法, 命中即返回, 不额外消耗请求
    queries = list(dict.fromkeys([preferred_name, *_name_variants(actor_name)]))[:3]
    checked_ids: set[str] = set()
    detail_error = ""
    for query in queries:
        result, error = await _get_json(
            "/search/person",
            {"query": query, "include_adult": "true", "language": _language(emby_on)},
        )
        if result is None:
            return None, f"TMDb 搜索失败: {error}"

        search_results = [item for item in result.get("results", []) if isinstance(item, dict)]
        # 先按搜索结果自带的 name/original_name 预筛, 命中才取详情; 未命中再回退少量详情校验
        matched = [item for item in search_results[:5] if _search_item_matches(item, normalized_names)]
        fallback = [item for item in search_results[:MAX_DETAIL_LOOKUPS] if item not in matched]

        for candidate in matched + fallback:
            person_id = candidate.get("id")
            if not person_id or str(person_id) in checked_ids:
                continue
            checked_ids.add(str(person_id))
            detail, detail_error = await _get_person(str(person_id), emby_on)
            if detail is None:
                continue
            if candidate in matched:
                return await _with_profile_images(detail, emby_on)

            candidate_names = [detail.get("name"), detail.get("original_name"), *detail.get("also_known_as", [])]
            if normalized_names.intersection(_normalize_name(str(value)) for value in candidate_names if value):
                return await _with_profile_images(detail, emby_on)

    if detail_error:
        return None, f"TMDb 人物详情请求失败: {detail_error}"
    if not checked_ids:
        return None, "TMDb 暂未收录该演员"
    return None, "TMDb 搜索结果没有精确匹配的演员别名"


def _search_item_matches(item: dict[str, Any], normalized_names: set[str]) -> bool:
    """用搜索结果里的名字做一次廉价预筛, 避免为明显不同名的人拉详情。"""
    names = [item.get("name"), item.get("original_name")]
    return any(_normalize_name(str(value)) in normalized_names for value in names if value)


async def _get_person(person_id: str, emby_on: list[EmbyAction], with_images: bool = False) -> tuple[dict | None, str]:
    cache_key = f"{person_id}:{'img' if with_images else 'base'}:{_language(emby_on)}"
    cached = _PERSON_CACHE.get(cache_key)
    if cached is not None:
        return cached, ""
    params = {
        "language": _language(emby_on),
        "append_to_response": "external_ids,images" if with_images else "external_ids",
    }
    detail, error = await _get_json(f"/person/{person_id}", params)
    if detail is None:
        return None, error
    # 缓存只用于同一轮任务里的重复查找; 人物简介动辄几 KB, 超过上限直接清空, 不让内存随演员数线性增长
    if len(_PERSON_CACHE) > 2000:
        _PERSON_CACHE.clear()
    _PERSON_CACHE[cache_key] = detail
    return detail, ""


async def _with_profile_images(detail: dict[str, Any], emby_on: list[EmbyAction]) -> tuple[dict[str, Any] | None, str]:
    """只有详情里没有主头像时才补 images, 常规情况能少一次请求和一份大响应。"""
    if get_tmdb_profile_path(detail):
        return detail, ""
    more, _error = await _get_person(str(detail.get("id")), emby_on, with_images=True)
    return (more or detail), ""


def merge_tmdb_actor_data(actor_info, tmdb_data: dict[str, Any]) -> list[str]:
    """只补缺失字段，保留维基百科、本地数据库和手工资料已有内容。"""
    messages: list[str] = []
    person_id = tmdb_data.get("id")
    if person_id and "Tmdb" not in actor_info.provider_ids:
        actor_info.provider_ids["Tmdb"] = str(person_id)
        messages.append("TMDb 人物 ID 已添加")

    external_ids = tmdb_data.get("external_ids") or {}
    for source, key in (("Imdb", "imdb_id"), ("Twitter", "twitter_id"), ("Instagram", "instagram_id")):
        value = external_ids.get(key) or tmdb_data.get(key)
        if value and source not in actor_info.provider_ids:
            actor_info.provider_ids[source] = str(value)
            messages.append(f"{source} ID 已添加")

    birthday = _valid_date(tmdb_data.get("birthday"))
    if birthday and actor_info.birthday == "0000-00-00":
        actor_info.birthday = birthday
        actor_info.year = birthday[:4]
        messages.append("生日已补充")
    elif actor_info.year in ("", "0000"):
        # TMDb 有时只给到年份/年月, 这种不能写 PremiereDate(Emby 会判非法), 只补年份
        raw = str(tmdb_data.get("birthday") or "")
        if raw[:4].isdigit() and raw[:4] != "0000":
            actor_info.year = raw[:4]
            messages.append("出生年份已补充")

    place = str(tmdb_data.get("place_of_birth") or "").strip()
    if place and (not actor_info.locations or actor_info.locations == ["日本"]):
        if "japan" in place.casefold() or "日本" in place:
            # "Kyoto Prefecture - Japan" / "Saitama, Japan" 这类后缀要先剥掉
            cleaned = re.sub(r"[\s,，\-]+(japan|日本)$", "", place, flags=re.IGNORECASE).strip(" ,，-·")
            region = cleaned.rsplit(",", 1)[0].strip() if "," in cleaned else cleaned
            # TMDb 只给 "Japan" 时不能写成「日本·Japan」, 也不值得当成补到了出生地
            if region in ("", "日本", "Japan"):
                actor_info.locations = ["日本"]
            else:
                actor_info.locations = [f"日本·{region}"]
                messages.append("出生地已补充")
        else:
            actor_info.locations = [place]
            messages.append("出生地已补充")

    biography = str(tmdb_data.get("biography") or "").strip()
    if biography and not actor_info.overview:
        actor_info.overview = biography.replace("\r\n", "\n").replace("\n", "<br>")
        messages.append("人物简介已补充")

    return messages


def _valid_date(value: Any) -> str:
    """TMDb 的 birthday 可能是 YYYY / YYYY-MM / YYYY-MM-DD, 只有完整日期能写 PremiereDate。"""
    text = str(value or "").strip()
    return text if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text) else ""


def get_tmdb_profile_path(tmdb_data: dict[str, Any]) -> str:
    """返回 TMDb 人物头像路径，调用方负责仅在服务器缺少头像时上传。"""
    profile_path = tmdb_data.get("profile_path")
    if not profile_path:
        images = tmdb_data.get("images") or {}
        profiles = images.get("profiles") or []
        profile_path = next((item.get("file_path") for item in profiles if item.get("file_path")), None)
    return str(profile_path or "")
