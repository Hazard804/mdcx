#!/usr/bin/env python3
import asyncio
import itertools
import os.path
import re
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date as date_type
from datetime import datetime
from difflib import SequenceMatcher
from typing import Literal, override
from urllib.parse import quote, urlencode

import oshash
from rapidfuzz import fuzz

from ..base.number import remove_escape_string
from ..config.enums import Switch, Website
from ..config.manager import manager
from ..utils.phash import compute_video_phash, hamming_distance
from ..utils.western import (
    WesternName,
    clean_western_name,
    normalize_match_text,
    normalize_site,
    parse_western_path,
)
from .base import BaseCrawler, Context, CralwerException, CrawlerData

TheporndbKind = Literal["scenes", "movies"]

API_BASE = "https://api.theporndb.net"
# 名称模糊匹配阈值，对齐 namer 的经验值；达到阈值才认为是同一个作品
MATCH_THRESHOLD = 94.9
# 满分/高置信后不再生成 first-name 幂集
FALLBACK_SIMILARITY_THRESHOLD = 89.9
# 站点/日期无法同时确认时，仅凭标题命中需要更高的相似度
TITLE_OVERRIDE_THRESHOLD = 98.0
# 感知哈希 64bit 的汉明距离上限：随机碰撞概率极低，重编码/重封装仍能命中
PHASH_MAX_DISTANCE = 10
# 候选哈希条目自带时长时的容差（秒），抵消容器时长取整差异
PHASH_DURATION_TOLERANCE = 2
MAX_PERFORMER_NAMES = 6
# 录屏/相机默认文件名（video_2024-02-04_21-54-49.mp4）里的这类通用词不能当站点证据，
# 否则 "video" 会通过包含匹配命中 DBM Video、Sensational Video 等无关片商并被误认为命中
GENERIC_SITE_WORDS = frozenset(
    {
        "video",
        "videos",
        "movie",
        "movies",
        "scene",
        "scenes",
        "clip",
        "clips",
        "film",
        "films",
        "xxx",
        "porn",
        "new",
        "full",
        "sample",
        "preview",
        "final",
        "part",
    }
)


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


def _parse_iso_date(value: object) -> date_type | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def day_diff(lhs: str, rhs: str) -> int | None:
    """返回两个 YYYY-MM-DD 日期相差的天数（绝对值），任一侧解析失败返回 None。"""
    left = _parse_iso_date(lhs)
    right = _parse_iso_date(rhs)
    if left is None or right is None:
        return None
    return abs((left - right).days)


# 番号后缀（TPDB slug 派生的标题标识）最大长度：避免超过常见文件名/文件夹名限制后
# 被渲染层从尾部截断（恰好丢掉末尾的摘要）导致同站同日多作品再次撞名；
# 总长度按常见 60 字符上限留出余量，超长时截断并在末尾附 slug 摘要
MAX_NUMBER_TOTAL_LENGTH = 56
MAX_NUMBER_DISCRIMINATOR_LENGTH = 40


def _number_discriminator(
    slug: object,
    series: object,
    title: object,
    max_length: int = MAX_NUMBER_DISCRIMINATOR_LENGTH,
) -> str:
    """由 TPDB slug 派生稳定且可读的后缀，用于区分同站同日发布的多部作品."""
    slug_text = str(slug or "").strip()
    parts = [part for part in re.split(r"[^A-Za-z0-9]+", slug_text) if part]
    site_key = normalize_site(str(series or ""))
    if site_key and parts and parts[0].lower() == site_key:
        parts = parts[1:]
    if not parts and title:
        parts = [part for part in re.split(r"[^A-Za-z0-9]+", str(title)) if part][:6]
    if not parts:
        return ""
    discriminator = "".join(part.capitalize() for part in parts)
    max_length = max(8, max_length)
    if len(discriminator) > max_length:
        source = slug_text or str(title or "")
        suffix = f"{zlib.crc32(source.encode('utf-8')) & 0xFFFFFFFF:08x}"[:4]
        discriminator = discriminator[: max_length - 4] + suffix
    return discriminator


def get_base_number(series, release) -> str:
    """站点基础番号「系列.YY.MM.DD」，用于标题模板展示，保持原有短番号样式."""
    try:
        if series and release:
            return series.replace(" ", "") + "." + re.findall(r"\d{2}-\d{2}-\d{2}", release)[0].replace("-", ".")
    except Exception:
        pass
    return ""


def get_number(series, release, title, slug=""):
    base = get_base_number(series, release)
    if base:
        # 站点同一天可能发布多部作品（如 Evil Angel 同日两场），仅「系列.日期」
        # 会撞号并导致输出路径相同；附加 slug 派生的标题标识保证番号唯一。
        # 后缀预算随「系列.日期」长度收缩，保证总长不超过常见命名上限，避免摘要被截掉
        budget = max(12, MAX_NUMBER_TOTAL_LENGTH - len(base) - 1)
        discriminator = _number_discriminator(slug, series, title, min(MAX_NUMBER_DISCRIMINATOR_LENGTH, budget))
        return f"{base}.{discriminator}" if discriminator else base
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
    # 站点层级：network 为顶层厂牌，parent 为上级站点；独立站点两者都可能为空，
    # 此时回退到站点名本身，避免 studio / publisher 字段恒空
    studio = ""
    site_obj = data.get("site") if isinstance(data.get("site"), dict) else {}
    network = site_obj.get("network")
    parent = site_obj.get("parent")
    if isinstance(network, dict) and network.get("name"):
        studio = str(network["name"])
    elif isinstance(parent, dict) and parent.get("name"):
        studio = str(parent["name"])
    elif series:
        studio = str(series)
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
        # 性别优先取 parent.extras.gender；部分演员 parent 为空（如男演员 Milan），
        # 真实性别在顶层 extra.gender，取不到时才按演员保留，避免脏数据截断后续演员
        gender = ""
        parent = each.get("parent")
        if isinstance(parent, dict):
            extras = parent.get("extras")
            if isinstance(extras, dict):
                gender = str(extras.get("gender") or "")
        if not gender:
            extra = each.get("extra")
            if isinstance(extra, dict):
                gender = str(extra.get("gender") or "")
        if gender.lower() != "male":
            actor_list.append(name)
    base_number = get_base_number(series, release)
    number = get_number(series, release, title, data.get("slug") or "")
    return CrawlerData(
        number=number,
        base_number=base_number,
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


@dataclass
class _QueryInfo:
    """一次匹配所依据的结构化文件名信息."""

    site_norm: str = ""
    date: date_type | None = None
    name: str = ""

    def describe(self) -> str:
        date_text = self.date.strftime("%Y-%m-%d") if self.date else ""
        return f"site={self.site_norm or '-'} date={date_text or '-'} name={self.name or '-'}"


@dataclass
class _CandidateEvaluation:
    item: dict
    url: str
    site_match: bool
    date_diff: int | None
    name_score: float
    slug: str = ""

    def describe(self) -> str:
        score = f"{self.name_score:.1f}" if self.name_score else "-"
        diff = "-" if self.date_diff is None else str(self.date_diff)
        return f"{self.slug or '?'}(site={self.site_match}, diff={diff}, name={score})"


@dataclass
class _MatchDecision:
    matched: tuple[str, dict] | None = None
    ambiguous: bool = False
    notes: list[str] = field(default_factory=list)


def _fallback_query_name(file_path: str, series_ex: str) -> str:
    """无法结构化解析时，至少从文件名里裁出可搜索的标题片段."""
    basename = os.path.basename(str(file_path or "").replace("\\", "/"))
    stem = os.path.splitext(basename)[0]
    stem = remove_escape_string(stem)
    # 去掉日期串
    stem = re.sub(r"(?:19|20)?\d{2}[._\- ]+\d{2}[._\- ]+\d{2}", " ", stem)
    text = re.sub(r"[._]+", " ", stem).strip(" -_")
    if series_ex:
        prefix = normalize_match_text(series_ex)
        if prefix and normalize_match_text(text).startswith(prefix):
            text = text[len(text.split()[0]) :] if text.split() else ""
    return clean_western_name(text)


def _build_query_info(
    file_path: str,
    parsed: WesternName | None = None,
    *,
    series_ex: str = "",
    date_text: str = "",
) -> _QueryInfo:
    parsed = parsed or parse_western_path(file_path, escape_strings=manager.computed.escape_string_list)
    site_raw = series_ex or (parsed.site if parsed else "")
    site_norm = normalize_site(site_raw) if site_raw else ""
    query_date: date_type | None = None
    if date_text:
        query_date = _parse_iso_date(date_text)
    elif parsed and parsed.date:
        query_date = _parse_iso_date(parsed.date)
    name = parsed.name if parsed else ""
    if not name:
        name = _fallback_query_name(file_path, site_raw)
    return _QueryInfo(site_norm=site_norm, date=query_date, name=name)


def _candidate_site_names(item: dict) -> list[str]:
    site = item.get("site")
    if not isinstance(site, dict):
        return []
    names: list[str] = []
    for key in ("name", "short_name", "url"):
        value = site.get(key)
        if value:
            names.append(str(value))
    for parent_key in ("parent", "network"):
        parent = site.get(parent_key)
        if isinstance(parent, dict) and parent.get("name"):
            names.append(str(parent["name"]))
    return names


def _site_matches(item: dict, site_norm: str) -> bool:
    """站点名归一化后做包含匹配（双向包含，展开缩写并去掉域名后缀）."""
    if not site_norm:
        return True
    if site_norm in GENERIC_SITE_WORDS:
        # 通用词（常见于录屏/相机默认文件名）不构成站点证据
        return False
    for raw_name in _candidate_site_names(item):
        candidate = normalize_site(raw_name)
        if not candidate:
            continue
        if site_norm == candidate:
            return True
        if len(site_norm) >= 3 and len(candidate) >= 3 and (site_norm in candidate or candidate in site_norm):
            return True
    return False


def _candidate_terms(item: dict) -> list[str]:
    """候选侧用于幂集匹配的词：标题 + 演员名（幂集组合数与词数都受限）."""
    terms: list[str] = []
    title = item.get("title")
    if title:
        terms.append(str(title))
    performers = [each for each in (item.get("performers") or []) if isinstance(each, dict)]
    performer_names: list[str] = []
    for performer in performers:
        value = performer.get("name")
        if value and str(value) not in performer_names:
            performer_names.append(str(value))
        parent = performer.get("parent")
        if isinstance(parent, dict) and parent.get("name") and str(parent["name"]) not in performer_names:
            performer_names.append(str(parent["name"]))
        # 多人场景只取前 6 个演员词，避免丢弃演员信息也让幂集保持在可控范围
        if len(performer_names) >= MAX_PERFORMER_NAMES:
            break
    for name in performer_names:
        if name not in terms:
            terms.append(name)
    return terms[: 1 + MAX_PERFORMER_NAMES]


def _powerset_similarity(query: str, terms: list[str]) -> float:
    normalized: list[str] = []
    seen: set[str] = set()
    for term in terms:
        text = normalize_match_text(term)
        if text and text not in seen:
            seen.add(text)
            normalized.append(text)
    if not query or not normalized:
        return 0.0
    max_size = min(len(normalized), MAX_PERFORMER_NAMES)
    best_score = 0.0
    for size in range(1, max_size + 1):
        for combo in itertools.combinations(normalized, size):
            score = float(fuzz.WRatio(query, " ".join(combo)))
            if score > best_score:
                best_score = score
                if best_score >= 99.99:
                    return 100.0
    return best_score


def match_name_similarity(query_name: str, terms: list[str]) -> float:
    """文件名标题段与候选（标题+演员）幂集的相似度，0~100；低于阈值时退化为只看名字首词."""
    if not query_name or not terms:
        return 0.0
    query = normalize_match_text(query_name)
    if not query:
        return 0.0
    score = _powerset_similarity(query, terms)
    if score < FALLBACK_SIMILARITY_THRESHOLD:
        first_terms = []
        for index, term in enumerate(terms):
            words = str(term).split()
            if not words:
                continue
            first_terms.append(term if index == 0 else words[0])
        if first_terms:
            score = max(score, _powerset_similarity(query, first_terms))
    return score


def _evaluate_candidate(item: dict, kind: TheporndbKind, query: _QueryInfo) -> _CandidateEvaluation | None:
    if not isinstance(item, dict):
        return None
    slug = item.get("slug")
    if not slug:
        return None
    url = f"{API_BASE}/{kind}/{slug}"
    site_match = _site_matches(item, query.site_norm)
    item_date = _parse_iso_date(item.get("date"))
    date_diff = abs((item_date - query.date).days) if (item_date and query.date) else None
    # 站点对不上的候选不会进入任何匹配分支，跳过开销较大的幂集模糊匹配
    if query.name and site_match:
        name_score = match_name_similarity(query.name, _candidate_terms(item))
    else:
        name_score = 0.0
    return _CandidateEvaluation(
        item=item,
        url=url,
        site_match=site_match,
        date_diff=date_diff,
        name_score=name_score,
        slug=str(slug),
    )


def _matched_result(evaluation: _CandidateEvaluation) -> tuple[str, dict]:
    return evaluation.url, evaluation.item


def _pick_winner(qualified: list[_CandidateEvaluation], notes: list[str]) -> _MatchDecision:
    """在达到阈值的候选里选明显最优的一条；前两名拉不开差距时按歧义处理."""
    qualified = sorted(
        qualified, key=lambda item: (-item.name_score, item.date_diff if item.date_diff is not None else 99)
    )
    top = qualified[0]
    if len(qualified) == 1:
        return _MatchDecision(matched=_matched_result(top), notes=notes)
    second = qualified[1]
    if top.name_score >= 99.5 or (top.name_score - second.name_score) >= 3.0:
        return _MatchDecision(matched=_matched_result(top), notes=notes)
    notes.append(f"候选歧义: {', '.join(each.describe() for each in qualified[:3])}")
    return _MatchDecision(ambiguous=True, notes=notes)


def select_best_match(
    items: list,
    query: _QueryInfo,
    kind: TheporndbKind,
    *,
    debug: Callable[[str], None] | None = None,
) -> _MatchDecision:
    """在搜索结果中按 站点+日期+标题 三层证据挑选最可信的一条候选."""
    evaluations: list[_CandidateEvaluation] = []
    for item in items or []:
        try:
            evaluation = _evaluate_candidate(item, kind, query)
        except Exception as e:  # 单条脏数据不影响其余候选
            slug = item.get("slug") if isinstance(item, dict) else ""
            if debug:
                debug(f"候选匹配失败，已跳过（{slug or '未知条目'}）: {e}")
            continue
        if evaluation is not None:
            evaluations.append(evaluation)

    if not evaluations:
        return _MatchDecision()

    notes: list[str] = []
    exact = [each for each in evaluations if each.site_match and each.date_diff == 0]
    near = [each for each in evaluations if each.site_match and each.date_diff == 1]
    unconstrained = [each for each in evaluations if each.site_match and each.date_diff is None]
    far = [each for each in evaluations if each.site_match and each.date_diff is not None and each.date_diff > 1]

    if query.name:
        # 第一优先：日期精确 + 标题达到阈值（同分时站点/日期已在同一层）
        qualified_exact = [each for each in exact if each.name_score >= MATCH_THRESHOLD]
        if qualified_exact:
            return _pick_winner(qualified_exact, notes)
        # 同日同站只有一个候选时保留旧行为（标题可能是别名或本地化写法）
        if len(exact) == 1:
            if debug:
                debug(f"同日同站唯一候选，按站点+日期命中: {exact[0].describe()}")
            return _MatchDecision(matched=_matched_result(exact[0]), notes=notes)
        if len(exact) > 1:
            notes.append(f"同日候选标题均未达阈值: {', '.join(each.describe() for each in exact[:3])}")
        # 次优：日期 ±1 天 + 标题达到阈值
        qualified_near = [each for each in near if each.name_score >= MATCH_THRESHOLD]
        if qualified_near:
            return _pick_winner(qualified_near, notes)
        # 最后：日期对不上/缺失，仅凭站点+高相似标题兜底
        override_candidates = [each for each in (*far, *unconstrained) if each.name_score >= TITLE_OVERRIDE_THRESHOLD]
        if override_candidates:
            return _pick_winner(override_candidates, notes)
        if debug and evaluations:
            top = sorted(evaluations, key=lambda each: -each.name_score)[:3]
            debug(f"候选均未命中，最高分: {', '.join(each.describe() for each in top)}")
        return _MatchDecision(notes=notes)

    # 文件名没有标题段时只依赖站点+日期：必须唯一
    if exact:
        if len(exact) == 1:
            return _MatchDecision(matched=_matched_result(exact[0]), notes=notes)
        notes.append(f"同日多候选无法区分: {', '.join(each.describe() for each in exact[:3])}")
        return _MatchDecision(ambiguous=True, notes=notes)
    if near:
        if len(near) == 1:
            return _MatchDecision(matched=_matched_result(near[0]), notes=notes)
        notes.append(f"邻近日期多候选无法区分: {', '.join(each.describe() for each in near[:3])}")
        return _MatchDecision(ambiguous=True, notes=notes)
    if unconstrained:
        if len(unconstrained) == 1:
            return _MatchDecision(matched=_matched_result(unconstrained[0]), notes=notes)
        notes.append(f"无日期候选取舍不清: {', '.join(each.describe() for each in unconstrained[:3])}")
        return _MatchDecision(ambiguous=True, notes=notes)
    return _MatchDecision(notes=notes)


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
    if isinstance(search_data, dict):
        search_data = [search_data]
    query = _build_query_info(file_path, series_ex=series_ex, date_text=date)
    decision = select_best_match(search_data, query, kind, debug=debug)
    if decision.notes and debug:
        for note in decision.notes:
            debug(note)
    return decision.matched


def get_search_keyword(file_path):
    """兼容旧调用：返回 (关键词列表, 系列名, 日期)。新流程直接使用结构化解析."""
    parsed = parse_western_path(file_path, escape_strings=manager.computed.escape_string_list)
    if parsed is None:
        file_name = os.path.splitext(os.path.basename(str(file_path).replace("\\", "/")))[0]
        return [file_name], "", ""
    keywords = []
    date_text = parsed.date
    if parsed.site_norm and date_text:
        keywords.append(f"{parsed.site_norm} {date_text}")
    if parsed.site_norm and parsed.name:
        keywords.append(f"{parsed.site_norm} {parsed.name}")
    if not keywords and parsed.name:
        keywords.append(parsed.name)
    return list(dict.fromkeys(keywords)), parsed.site_norm, date_text


def search_query_variants(query: _QueryInfo) -> list[str]:
    """按「信息最全 → 逐级放宽」生成 parse 查询串，命中即止."""
    variants: list[str] = []

    def add(value: str) -> None:
        if value and value not in variants:
            variants.append(value)

    date_text = query.date.strftime("%Y-%m-%d") if query.date else ""
    # 与 TPDB parse 语法 / namer 生产实现保持一致：缺少后段时用点号占位收尾，
    # 如 site.date. / site.，否则服务端可能无法按 site/date 正确解析
    if query.site_norm and date_text and query.name:
        add(f"{query.site_norm}.{date_text}.{query.name}")
    if query.site_norm and date_text:
        add(f"{query.site_norm}.{date_text}.")
    if query.site_norm and query.name:
        add(f"{query.site_norm}.{query.name}")
    if query.site_norm:
        add(f"{query.site_norm}.")
    if not query.site_norm and query.name:
        # 站点未知时才单独用标题检索，避免在已知站点下放大范围误匹配
        add(query.name)
    return variants


def select_phash_match(
    items: list,
    phash: str,
    duration: int,
    kind: TheporndbKind,
    *,
    debug: Callable[[str], None] | None = None,
) -> tuple[str, dict] | None:
    """在 PHASH 查询结果里按汉明距离 + 时长确认命中；无法区分时拒绝."""
    if not isinstance(items, list):
        items = [items] if isinstance(items, dict) else []
    if not items:
        return None
    verified: list[tuple[int, str, dict]] = []
    unverified: list[dict] = []
    for item in items:
        if not isinstance(item, dict) or not item.get("slug"):
            continue
        distances = []
        has_phash_hash = False
        for entry in item.get("hashes") or []:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("type") or "").upper() != "PHASH":
                continue
            stored = entry.get("hash")
            if not stored:
                continue
            has_phash_hash = True
            distance = hamming_distance(str(stored), phash)
            entry_duration = entry.get("duration")
            if entry_duration:
                try:
                    if abs(int(float(entry_duration)) - duration) > PHASH_DURATION_TOLERANCE:
                        continue
                except (TypeError, ValueError):
                    pass
            distances.append(distance)
        if has_phash_hash:
            # 条目自带 PHASH 时只认距离 + 时长都通过的哈希，不能退化成按服务端查询结果直接信任
            if distances and min(distances) <= PHASH_MAX_DISTANCE:
                verified.append((min(distances), f"{API_BASE}/{kind}/{item['slug']}", item))
            continue
        item_duration = item.get("duration")
        if item_duration:
            try:
                if abs(int(float(item_duration)) - duration) > max(30, int(duration * 0.05)):
                    continue
            except (TypeError, ValueError):
                pass
        unverified.append(item)

    if verified:
        verified.sort(key=lambda entry: entry[0])
        if len(verified) == 1:
            return verified[0][1], verified[0][2]
        if verified[0][0] + 2 <= verified[1][0]:
            return verified[0][1], verified[0][2]
        if debug:
            debug(f"PHASH 命中但距离接近，拒绝自动匹配: {[entry[0] for entry in verified[:3]]}")
        return None
    if len(unverified) == 1:
        return f"{API_BASE}/{kind}/{unverified[0]['slug']}", unverified[0]
    if unverified and debug:
        debug(f"PHASH 返回 {len(unverified)} 条且无哈希可用于区分，拒绝自动匹配")
    return None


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
        return API_BASE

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
        phash_state: dict[str, object] = {}
        for kind in ("scenes", "movies"):
            try:
                data = await self._scrape_kind(ctx, kind, file_hash, phash_state)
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

    async def _get_phash(self, ctx: Context, file_path: str, state: dict[str, object]) -> tuple[str, int] | None:
        """按需计算并缓存视频感知哈希（同一文件 scenes/movies 共用一次计算）."""
        if "phash" in state:
            return state["phash"]  # type: ignore[return-value]
        ctx.debug("文件名匹配未命中，尝试计算感知哈希...")
        try:
            phash = await asyncio.to_thread(compute_video_phash, file_path)
        except Exception:
            phash = None
        state["phash"] = phash
        if phash:
            ctx.debug(f"感知哈希: {phash[0]} 时长: {phash[1]}s")
        else:
            ctx.debug("感知哈希计算失败或不可用")
        return phash

    async def _check_auth_or_rate(self, error, ctx: Context) -> None:
        if "HTTP 401" in str(error):
            raise CralwerException(f"请检查 API Token 是否正确: {manager.config.theporndb_api_token}")
        if is_rate_limited(error):
            raise CralwerException(f"请求错误: {error}")

    async def _search_hash(
        self,
        ctx: Context,
        headers: dict,
        url: str,
    ) -> dict | None:
        ctx.debug(f"请求地址: {url}")
        ctx.debug_info.search_urls = [*(ctx.debug_info.search_urls or []), url]
        res, error = await self.async_client.get_json(url, headers=headers)
        if res is None:
            await self._check_auth_or_rate(error, ctx)
            ctx.debug(f"Hash 请求失败，继续文件名搜索: {error}")
            return None
        return res

    async def _scrape_kind(
        self,
        ctx: Context,
        kind: TheporndbKind,
        file_hash: str,
        phash_state: dict[str, object],
    ) -> CrawlerData:
        headers = self._headers()
        file_path = str(ctx.input.file_path or f"{ctx.input.number}.mp4")
        real_url = ctx.input.appoint_url.replace("//theporndb", "//api.theporndb")
        real_url = real_url.replace("/scenes/", f"/{kind}/").replace("/movies/", f"/{kind}/") if real_url else ""
        matched_data = None

        if not real_url:
            # 开关「不使用Hash值匹配数据」对 scenes / movies 一视同仁，
            # 包括 oshash 与感知哈希兜底
            use_hash = Switch.THEPORNDB_NO_HASH not in manager.config.switch_on
            if use_hash and file_hash:
                hash_url = f"{self.base_url}/{kind}/hash/{file_hash}"
                hash_search = await self._search_hash(ctx, headers, hash_url)
                if hash_search:
                    hash_data = hash_search.get("data")
                    if isinstance(hash_data, list):
                        hash_data = hash_data[0] if len(hash_data) == 1 else None
                    if hash_data:
                        return read_data(hash_data, kind)

            parsed = parse_western_path(file_path, escape_strings=manager.computed.escape_string_list)
            query = _build_query_info(file_path, parsed)
            if parsed and parsed.source != "文件名":
                ctx.debug(f"使用{parsed.source}解析欧美信息: {query.describe()}")
            ctx.debug(f"解析结果: {query.describe()}")
            variants = search_query_variants(query)
            if not variants:
                raise CralwerException(f"无法从文件名提取搜索关键词: {file_path}")

            last_search_url = ""
            ambiguous = False
            for variant in variants:
                params = urlencode({"parse": variant, "per_page": 25}, quote_via=quote)
                last_search_url = f"{self.base_url}/{kind}?{params}"
                ctx.debug(f"请求地址: {last_search_url}")
                ctx.debug_info.search_urls = [*(ctx.debug_info.search_urls or []), last_search_url]
                res_search, error = await self.async_client.get_json(last_search_url, headers=headers)
                if res_search is None:
                    await self._check_auth_or_rate(error, ctx)
                    raise CralwerException(f"请求错误: {error}")
                decision = _decision_from_response(res_search, query, kind, ctx.debug)
                if decision.matched:
                    real_url, matched_data = decision.matched
                    break
                ambiguous = ambiguous or decision.ambiguous

            # 文件名匹配失败或存在歧义时，用感知哈希再试一次（对改名/重编码文件尤其有效）
            if matched_data is None and use_hash:
                phash_result = await self._get_phash(ctx, file_path, phash_state)
                if phash_result:
                    phash, duration = phash_result
                    params = urlencode({"hash": phash, "hashType": "PHASH", "per_page": 25}, quote_via=quote)
                    phash_url = f"{self.base_url}/{kind}?{params}"
                    res_search, error = await self.async_client.get_json(phash_url, headers=headers)
                    ctx.debug(f"PHASH 查询地址: {phash_url}")
                    ctx.debug_info.search_urls = [*(ctx.debug_info.search_urls or []), phash_url]
                    if res_search is None:
                        await self._check_auth_or_rate(error, ctx)
                        ctx.debug(f"PHASH 请求失败: {error}")
                    else:
                        data = res_search.get("data") if isinstance(res_search, dict) else None
                        items = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
                        found = select_phash_match(items, phash, duration, kind, debug=ctx.debug)
                        if found:
                            real_url, matched_data = found
                            ctx.debug("通过感知哈希确认匹配")

            if matched_data is None:
                if ambiguous:
                    raise CralwerException(f"候选存在歧义，未自动匹配: {last_search_url}")
                raise CralwerException(f"未找到匹配的内容: {last_search_url}")

        ctx.debug(f"番号地址: {real_url}")
        ctx.debug_info.detail_urls = [*(ctx.debug_info.detail_urls or []), real_url]
        if matched_data is not None:
            # 搜索接口返回的条目已包含详情页全部字段（多出的 markers/movies/scenes 均未使用），
            # 直接复用，省掉一次详情请求
            return read_data(matched_data, kind)
        res_real, error = await self.async_client.get_json(real_url, headers=headers)
        if res_real is None:
            await self._check_auth_or_rate(error, ctx)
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


def _decision_from_response(res_search, query: _QueryInfo, kind: TheporndbKind, debug) -> _MatchDecision:
    data = res_search.get("data") if isinstance(res_search, dict) else None
    if isinstance(data, dict):
        data = [data]
    if not data:
        return _MatchDecision()
    decision = select_best_match(data, query, kind, debug=debug)
    if decision.notes and debug:
        for note in decision.notes:
            debug(note)
    return decision
