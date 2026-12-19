#!/usr/bin/env python3
"""avwikidb.com 爬虫.

站点是按番号查询真实演员的数据库，覆盖 FANZA 素人/ビデオ/VR 与 MGS 作品：
- 搜索: `GET /search?q={番号}`，精确命中时服务端直接返回 `/work/{番号}/` 详情页；
  前缀/模糊查询会落到作品列表或搜索结果页，需要在候选中按番号精确匹配
- 数据: Next.js 页面 `__NEXT_DATA__` 的 `props.pageProps.movie`，包含标题/简介/
  发行日/时长/评分/演员(真名)/导演/厂商/厂牌/系列/类型等字段
- 图片: 详情页 JSON-LD `Movie.image` 按顺序给出封面与全部剧照；FANZA 图片来自
  DMM `pics.dmm.co.jp`，统一复用项目 DMM 图片规则升级 `awsimgsrc` 高清源并校验，
  失败回退原图；MGS 的 `/mgsimg/...` 相对地址还原到 `image.mgstage.com`
- 预告片: FANZA 作品使用站点给出的 `sampleVideoBestUrl`，并复用 `DmmCrawler`
  的 freepv 拼址规则按画质探活；MGS 无预告片
- 站点受 Cloudflare 保护，需配置过盾地址/代理，由 `AsyncWebClient` 统一处理
"""

import asyncio
import json
import random
import re
from dataclasses import dataclass
from datetime import date
from typing import Any, override
from urllib.parse import quote, urljoin, urlsplit

from parsel import Selector

from mdcx.base.web import check_url, is_dmm_image_url, normalize_media_url

from ..config.enums import DownloadableFile
from ..config.manager import manager
from ..config.models import Website
from ..signals import signal
from .base import Context, CralwerException, CrawlerData, GenericBaseCrawler
from .dmm_new import DmmCrawler

BASE_URL = "https://avwikidb.com"
SEARCH_PATH = "/search"
WORK_PATH = "/work"
MGS_IMAGE_HOST = "https://image.mgstage.com"
# 与 libredmm 保持一致：只探四档常见画质，兼顾命中率与无反代时的耗时
TRAILER_QUALITY_SUFFIXES = ("_4k_w", "_hhb_w", "_mmb_w", "_sm_w")
# 抽检剧照的数量, 与 dmm/avbase 保持一致
EXTRAFANART_SAMPLE_SIZE = 3
CLOUDFLARE_MARKERS = ("Just a moment", "__cf_chl_opt", "cf-browser-verification", "challenge-platform")


def normalize_code(value: Any) -> str:
    """归一化番号用于兜底比对, 忽略大小写与分隔符差异."""
    return re.sub(r"[^0-9A-Z]", "", str(value or "").upper())


def movie_code_candidates(movie: dict[str, Any]) -> list[str]:
    """收集可用于番号比对的原生编号字段."""
    candidates: list[str] = []
    for key in (
        "adultVideoId",
        "adultVideoAlias",
        "mgsProductCode",
        "fanzaContentId",
        "fanzaId",
        "fanzaMonoId",
        "fc2ppv",
    ):
        value = movie.get(key)
        if isinstance(value, str):
            items = [value]
        elif isinstance(value, list | tuple):
            items = [str(item) for item in value]
        else:
            items = []
        for item in items:
            text = item.strip()
            if text and text not in candidates:
                candidates.append(text)
    return candidates


def match_movie_number(input_number: str, movie: dict[str, Any]) -> bool:
    """判断站点作品是否与输入番号对应: 精确匹配优先, 再忽略分隔符比对."""
    target_exact = str(input_number or "").strip().upper()
    if not target_exact:
        return False
    candidates = movie_code_candidates(movie)
    if any(candidate.upper() == target_exact for candidate in candidates):
        return True
    target_code = normalize_code(target_exact)
    return bool(target_code) and any(normalize_code(candidate) == target_code for candidate in candidates)


def find_matching_movie(input_number: str, movies: Any) -> dict[str, Any] | None:
    """在候选列表里找番号匹配的作品, 先全局精确比对再全局忽略分隔符比对."""
    valid_movies = [movie for movie in (movies or []) if isinstance(movie, dict)]
    target_exact = str(input_number or "").strip().upper()
    if not target_exact:
        return None
    for movie in valid_movies:
        if any(candidate.upper() == target_exact for candidate in movie_code_candidates(movie)):
            return movie
    target_code = normalize_code(target_exact)
    if not target_code:
        return None
    for movie in valid_movies:
        if any(normalize_code(candidate) == target_code for candidate in movie_code_candidates(movie)):
            return movie
    return None


def movie_slug(movie: dict[str, Any]) -> str:
    """取作品页面路径段, MGS 作品优先使用带前缀的完整品番."""
    for key in ("adultVideoAlias", "mgsProductCode", "adultVideoId"):
        value = str(movie.get(key) or "").strip()
        if value:
            return value
    return ""


def parse_release(value: Any) -> str:
    """解析 ISO 日期文本, 校验合法性后返回 YYYY-MM-DD."""
    match = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", str(value or ""))
    if not match:
        return ""
    year, month, day = (int(part) for part in match.groups())
    try:
        return date(year, month, day).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def parse_runtime(value: Any) -> str:
    """时长(分钟)转字符串, 非正数视为缺失."""
    try:
        minutes = int(float(value))
    except (TypeError, ValueError):
        return ""
    return str(minutes) if minutes > 0 else ""


def parse_score(movie: dict[str, Any]) -> str:
    """评分取 reviewAverage/reviewCount, 无人评分或超出 0-5 时留空."""
    average = movie.get("reviewAverage")
    count = movie.get("reviewCount")
    if average is None or not count:
        return ""
    try:
        score = float(average)
        review_count = int(count)
    except (TypeError, ValueError):
        return ""
    if review_count <= 0 or not (0 < score <= 5):
        return ""
    return f"{score:.2f}"


def clean_text(value: Any) -> str:
    """清理简介中的多余空白与空行, 保留段落."""
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def dedupe_urls(urls: Any) -> list[str]:
    """按顺序去重, 丢弃空值."""
    return list(dict.fromkeys(str(url or "").strip() for url in urls or [] if str(url or "").strip()))


def extract_names(items: Any, nested_key: str) -> list[str]:
    """从 `[{"<key>": {"name":..}}]` 或 `[{"name":..}]` 里按顺序取名称并去重."""
    names: list[str] = []
    for item in items or []:
        if isinstance(item, str):
            name = item.strip()
        elif isinstance(item, dict):
            nested = item.get(nested_key)
            name = str(nested.get("name") or "").strip() if isinstance(nested, dict) else ""
            if not name:
                name = str(item.get("name") or "").strip()
        else:
            continue
        if name and name not in names:
            names.append(name)
    return names


def first_name(items: Any, nested_key: str) -> str:
    names = extract_names(items, nested_key)
    return names[0] if names else ""


def parse_json_ld_movie(html: Selector) -> dict[str, Any]:
    """读取 JSON-LD 中的 Movie 结构化数据, 失败返回空字典."""
    for raw in html.xpath('//script[@type="application/ld+json"]/text()').getall():
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            types = item.get("@type")
            if types == "Movie" or (isinstance(types, list) and "Movie" in types):
                return item
    return {}


def normalize_image_source_url(url: Any, base_url: str) -> str:
    """把站点图片地址归一为可直接访问的源地址.

    - `/mgsimg/...` 是站点对 MGS 图片的反向代理前缀, 还原到 `image.mgstage.com`
    - 其余相对地址补全站点域名
    - DMM 图片保留 `pics.dmm.co.jp` 形态, 由后续 DMM 统一升级/校验逻辑处理
    """
    raw = str(url or "").strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    split_result = urlsplit(raw)
    if split_result.path.startswith("/mgsimg/") and (
        not split_result.netloc or split_result.netloc.lower().endswith("avwikidb.com")
    ):
        return f"{MGS_IMAGE_HOST}{split_result.path[len('/mgsimg') :]}"
    if not split_result.netloc:
        raw = urljoin(base_url.rstrip("/") + "/", raw.lstrip("/"))
    return normalize_media_url(raw)


def extract_image_urls(html: Selector, movie: dict[str, Any], base_url: str) -> list[str]:
    """从 JSON-LD 取封面+剧照列表, 缺失时回退 MGS 字段或 og:image."""
    raw_urls: list[Any] = []
    movie_ld = parse_json_ld_movie(html)
    image_value = movie_ld.get("image")
    if isinstance(image_value, str):
        raw_urls.append(image_value)
    elif isinstance(image_value, list | tuple):
        raw_urls.extend(image_value)
    if not raw_urls:
        for raw in html.xpath('//script[@type="application/ld+json"]/text()').getall():
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            items = data if isinstance(data, list) else [data]
            for item in items:
                if isinstance(item, dict) and item.get("@type") == "VideoObject":
                    thumbs = item.get("thumbnailUrl")
                    if isinstance(thumbs, list):
                        raw_urls.extend(thumbs)
                    elif isinstance(thumbs, str):
                        raw_urls.append(thumbs)
            if raw_urls:
                break
    if not raw_urls:
        mgs_image = movie.get("mgsImageUrl")
        mgs_samples = movie.get("mgsSampleImages")
        if isinstance(mgs_image, str) and mgs_image.strip():
            raw_urls.append(mgs_image)
        if isinstance(mgs_samples, list):
            raw_urls.extend(mgs_samples)
    if not raw_urls:
        og_image = html.xpath('//meta[@property="og:image"]/@content').get(default="")
        if og_image:
            raw_urls.append(og_image)
    return dedupe_urls(normalize_image_source_url(raw, base_url) for raw in raw_urls)


def cover_to_poster_url(cover_url: str) -> str:
    """DMM 横版封面(pl.jpg)推导竖版海报(ps.jpg), 其它封面不猜地址."""
    normalized = normalize_media_url(cover_url)
    if normalized.lower().endswith("pl.jpg"):
        return normalized[:-6] + "ps.jpg"
    return ""


def is_cloudflare_challenge(text: str) -> bool:
    return any(marker in (text or "") for marker in CLOUDFLARE_MARKERS)


def status_from_error(error: Any) -> int:
    match = re.search(r"HTTP (\d{3})", str(error or ""))
    return int(match.group(1)) if match else 0


@dataclass
class AvwikidbContext(Context):
    cached_detail_url: str = ""
    cached_detail_html: str = ""
    trailer_cid: str = ""
    sample_trailer_url: str = ""


class AvwikidbCrawler(GenericBaseCrawler[AvwikidbContext]):
    @staticmethod
    def _log(message: str) -> None:
        signal.add_log(f"ℹ️ [AVWIKIDB] {message}")

    @classmethod
    @override
    def site(cls) -> Website:
        return Website.AVWIKIDB

    @classmethod
    @override
    def base_url_(cls) -> str:
        return BASE_URL

    @override
    def new_context(self, input) -> AvwikidbContext:
        return AvwikidbContext(input=input)

    def work_url(self, slug: str) -> str:
        return f"{self.base_url}{WORK_PATH}/{quote(str(slug or '').strip(), safe='')}/"

    @staticmethod
    def _load_next_data(html: Selector) -> dict[str, Any]:
        raw = html.xpath('//script[@id="__NEXT_DATA__"]/text()').get(default="")
        if not raw:
            if is_cloudflare_challenge(html.get()):
                raise CralwerException("被 Cloudflare 挑战页拦截，请检查过盾配置")
            raise CralwerException("页面缺少 __NEXT_DATA__")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as error:
            raise CralwerException(f"__NEXT_DATA__ 解析失败: {error}") from error
        if not isinstance(data, dict):
            raise CralwerException("__NEXT_DATA__ 格式无效")
        return data

    @staticmethod
    def _page_props(next_data: dict[str, Any]) -> dict[str, Any]:
        props = next_data.get("props")
        page_props = (props if isinstance(props, dict) else {}).get("pageProps")
        return page_props if isinstance(page_props, dict) else {}

    @override
    async def _generate_search_url(self, ctx: AvwikidbContext) -> str:
        number = str(ctx.input.number or "").strip()
        if not number:
            raise CralwerException("番号为空")
        return f"{self.base_url}{SEARCH_PATH}?q={quote(number, safe='')}"

    @override
    async def _parse_search_page(self, ctx: AvwikidbContext, html: Selector, search_url: str) -> list[str] | str | None:
        next_data = self._load_next_data(html)
        page_props = self._page_props(next_data)
        movie = page_props.get("movie")
        if isinstance(movie, dict) and movie:
            if not match_movie_number(ctx.input.number, movie):
                raise CralwerException(
                    f"搜索结果: 未匹配到番号！输入={ctx.input.number} 站点={movie_code_candidates(movie)}"
                )
            query = next_data.get("query")
            query_slug = str((query if isinstance(query, dict) else {}).get("slug") or "").strip()
            slug = query_slug or movie_slug(movie)
            if not slug:
                raise CralwerException("搜索结果缺少作品标识")
            detail_url = self.work_url(slug)
            # 搜索命中详情页时直接复用当前页面, 避免再发一次过盾请求
            ctx.cached_detail_url = detail_url
            ctx.cached_detail_html = html.get()
            ctx.debug(f"搜索直达详情页: 输入={ctx.input.number} -> slug={slug}")
            return [detail_url]

        movies = page_props.get("movies")
        if isinstance(movies, list):
            candidate = find_matching_movie(ctx.input.number, movies)
            if candidate:
                slug = movie_slug(candidate)
                if slug:
                    detail_url = self.work_url(slug)
                    ctx.debug(f"搜索结果候选命中: 输入={ctx.input.number} -> slug={slug}")
                    return [detail_url]
            raise CralwerException(f"搜索结果: 未匹配到番号！{ctx.input.number}")

        raise CralwerException(f"搜索结果: 未匹配到番号！{ctx.input.number}")

    @override
    async def _fetch_detail(
        self, ctx: AvwikidbContext, url: str, use_browser: bool | None = False
    ) -> tuple[str | None, str]:
        if ctx.cached_detail_html and ctx.cached_detail_url == url:
            ctx.debug(f"复用搜索结果页详情数据: {url}")
            cached = ctx.cached_detail_html
            ctx.cached_detail_html = ""
            ctx.cached_detail_url = ""
            return cached, ""
        ctx.cached_detail_html = ""
        ctx.cached_detail_url = ""
        return await self._fetch(ctx, url, use_browser)

    @override
    async def _parse_detail_page(self, ctx: AvwikidbContext, html: Selector, detail_url: str) -> CrawlerData | None:
        next_data = self._load_next_data(html)
        page_props = self._page_props(next_data)
        movie = page_props.get("movie")
        if not isinstance(movie, dict) or not movie:
            raise CralwerException("详情页未返回影片数据（站点可能未收录该番号）")

        title = str(movie.get("title") or movie.get("mgsTitle") or "").strip()
        if not title:
            raise CralwerException("数据获取失败: 详情页缺少标题")

        actors = extract_names(movie.get("actor"), "actor")
        directors = extract_names(movie.get("director"), "director")
        tags = extract_names(movie.get("genre"), "genre")
        outline = clean_text(movie.get("summary") or movie.get("notes"))
        release = parse_release(movie.get("dateOfPublication"))
        runtime = parse_runtime(movie.get("durationMin"))
        studio = first_name(movie.get("maker"), "maker")
        publisher = first_name(movie.get("label"), "label")
        series = first_name(movie.get("series"), "series")

        images = extract_image_urls(html, movie, self.base_url)
        thumb = images[0] if images else ""
        extrafanart = images[1:]
        poster = cover_to_poster_url(thumb)

        source = str(movie.get("source") or "").strip().lower()
        ctx.trailer_cid = ""
        ctx.sample_trailer_url = ""
        if source == "fanza":
            cid = str(movie.get("sampleVideoCid") or movie.get("fanzaContentId") or "").strip().lower()
            if DmmCrawler._is_valid_dmm_cid(cid):
                ctx.trailer_cid = cid
            sample_url = str(movie.get("sampleVideoBestUrl") or "").strip()
            if sample_url and ".dmm.co." in sample_url:
                ctx.sample_trailer_url = sample_url

        number = (
            str(movie.get("adultVideoAlias") or movie.get("mgsProductCode") or movie.get("adultVideoId") or "").strip()
            or ctx.input.number
        )
        return CrawlerData(
            number=number,
            title=title,
            originaltitle=title,
            outline=outline,
            originalplot=outline,
            actors=actors,
            all_actors=list(actors),
            directors=directors,
            tags=tags,
            release=release,
            year=release[:4] if release else "",
            runtime=runtime,
            score=parse_score(movie),
            series=series,
            studio=studio,
            publisher=publisher,
            thumb=thumb,
            poster=poster,
            extrafanart=extrafanart,
            trailer="",
            mosaic="有码",
            image_download=False,
            external_id=detail_url,
        )

    @override
    async def post_process(self, ctx: AvwikidbContext, res):
        if not res.number:
            res.number = ctx.input.number
        if not res.originaltitle:
            res.originaltitle = res.title
        if not res.originalplot:
            res.originalplot = res.outline
        if not res.year and len(res.release) >= 4:
            res.year = res.release[:4]
        if not res.publisher:
            res.publisher = res.studio

        raw_thumb = str(res.thumb or "").strip()
        raw_poster = str(res.poster or "").strip()
        res.thumb = await self._resolve_cover_image(ctx, raw_thumb, label="thumb") if raw_thumb else ""
        res.poster = await self._resolve_cover_image(ctx, raw_poster, label="poster") if raw_poster else ""

        if DownloadableFile.EXTRAFANART in manager.config.download_files and res.extrafanart:
            res.extrafanart = await self._sanitize_extrafanart_urls(ctx, list(res.extrafanart))
        else:
            res.extrafanart = dedupe_urls(res.extrafanart)

        res.trailer = await self._resolve_trailer(ctx)
        title_text = str(res.title or "").upper()
        res.image_download = "VR" in title_text
        if res.image_download and not res.poster:
            res.image_download = False
        return res

    async def _check_image_url(self, ctx: AvwikidbContext, url: str) -> str:
        media_context = getattr(getattr(ctx, "input", None), "media_context", None)
        if media_context is not None:
            return str(await media_context.check_image_url(url) or "").strip()
        return str(await check_url(url) or "").strip()

    async def _resolve_cover_image(self, ctx: AvwikidbContext, url: str, *, label: str) -> str:
        normalized = normalize_media_url(url)
        if not normalized:
            return ""
        if not is_dmm_image_url(normalized):
            return normalized

        candidates = dedupe_urls([DmmCrawler._prefer_dmm_image_url(normalized), normalized])
        for candidate in candidates:
            validated = await self._check_image_url(ctx, candidate)
            if validated:
                if candidate.startswith("https://awsimgsrc.dmm.co.jp/"):
                    ctx.debug(f"封面[{label}]使用 AWS 高清源: {validated}")
                elif validated != normalized:
                    ctx.debug(f"封面[{label}]重定向: {normalized} -> {validated}")
                return validated
        ctx.debug(f"封面[{label}]候选全部失效: {normalized}")
        self._log(f"封面[{label}]候选全部失效, 已留空")
        return ""

    async def _sanitize_extrafanart_urls(self, ctx: AvwikidbContext, image_urls: list[str]) -> list[str]:
        """剧照清洗: 随机抽检 3 张, 全通过则整批升级 DMM AWS, 否则逐张回退校验."""
        candidates: list[str] = []
        seen: set[str] = set()
        for image_url in image_urls:
            normalized = normalize_media_url(str(image_url or "").strip())
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            candidates.append(normalized)
        if not candidates:
            return []

        sample_indexes = list(range(len(candidates)))
        if len(candidates) > EXTRAFANART_SAMPLE_SIZE:
            sample_indexes = sorted(random.sample(range(len(candidates)), EXTRAFANART_SAMPLE_SIZE))

        async def validate_candidate(image_url: str, *, prefer_aws: bool) -> str:
            normalized = DmmCrawler._prefer_dmm_image_url(image_url) if prefer_aws else image_url
            if is_dmm_image_url(normalized):
                return await self._check_image_url(ctx, normalized)
            return normalized

        sampled_candidates = [(index, candidates[index]) for index in sample_indexes]
        sampled_results = await asyncio.gather(
            *[validate_candidate(image_url, prefer_aws=True) for _, image_url in sampled_candidates]
        )
        validated_by_index = {
            index: validated for (index, _), validated in zip(sampled_candidates, sampled_results, strict=True)
        }

        if all(sampled_results):
            ctx.debug(f"剧照抽检通过: {len(sampled_candidates)}/{len(candidates)}，整批使用高清源")
            valid_urls: list[str] = []
            for index, image_url in enumerate(candidates):
                resolved = validated_by_index.get(index) or DmmCrawler._prefer_dmm_image_url(image_url) or image_url
                if resolved and resolved not in valid_urls:
                    valid_urls.append(resolved)
            return valid_urls

        passed_count = sum(1 for item in sampled_results if item)
        ctx.debug(f"剧照抽检失败: {passed_count}/{len(sampled_candidates)} 通过，回退全量校验")
        remaining_candidates = [
            (index, image_url) for index, image_url in enumerate(candidates) if not validated_by_index.get(index)
        ]
        if remaining_candidates:
            remaining_results = await asyncio.gather(
                *[validate_candidate(image_url, prefer_aws=False) for _, image_url in remaining_candidates]
            )
            for (index, _), validated in zip(remaining_candidates, remaining_results, strict=True):
                validated_by_index[index] = validated

        valid_urls = []
        for index in range(len(candidates)):
            validated = validated_by_index.get(index, "")
            if validated and validated not in valid_urls:
                valid_urls.append(validated)
        return valid_urls

    async def _resolve_trailer(self, ctx: AvwikidbContext) -> str:
        if DownloadableFile.TRAILER not in manager.config.download_files:
            return ""
        candidates: list[str] = []
        if ctx.sample_trailer_url:
            candidates.append(normalize_media_url(ctx.sample_trailer_url))
        if ctx.trailer_cid and DmmCrawler._is_valid_dmm_cid(ctx.trailer_cid):
            for suffix in TRAILER_QUALITY_SUFFIXES:
                candidate = DmmCrawler._build_freepv_trailer_from_cid(ctx.trailer_cid, quality_suffix=suffix)
                if candidate and candidate not in candidates:
                    candidates.append(candidate)
        for candidate in dedupe_urls(candidates):
            validated, status = await self._probe_trailer(ctx, candidate)
            if validated:
                ctx.debug(f"预告片命中: cid={ctx.trailer_cid} {validated}")
                return validated
            ctx.debug(f"预告片探活失败: status={status} {candidate}")
        if candidates:
            ctx.debug(f"预告片全部候选失效: cid={ctx.trailer_cid}")
        return ""

    async def _probe_trailer(self, ctx: AvwikidbContext, trailer_url: str) -> tuple[str, int]:
        cookies = {"age_check_done": "1"}
        response, error = await self.async_client.request("HEAD", trailer_url, cookies=cookies)
        if response is None:
            status = status_from_error(error)
            if status in (401, 403, 404, 410):
                return "", status
        else:
            kind = self._trailer_response_kind(response)
            if kind == "ok":
                return str(getattr(response, "url", "") or trailer_url), int(response.status_code)
            if kind != "retry":
                return "", int(response.status_code)

        response, error = await self.async_client.request(
            "GET", trailer_url, headers={"Range": "bytes=0-0"}, cookies=cookies
        )
        if response is None:
            return "", status_from_error(error)
        if self._trailer_response_kind(response) == "ok":
            return str(getattr(response, "url", "") or trailer_url), int(response.status_code)
        return "", int(response.status_code)

    @staticmethod
    def _trailer_response_kind(response: Any) -> str:
        status_code = int(getattr(response, "status_code", 0) or 0)
        if status_code in (401, 403, 404, 410):
            return "blocked"
        if status_code not in (200, 206):
            return "retry"
        headers = getattr(response, "headers", {}) or {}
        content_type = str(headers.get("Content-Type") or headers.get("content-type") or "").lower()
        if "text/html" in content_type or "application/xml" in content_type:
            return "blocked"
        if content_type and "video" not in content_type and "octet-stream" not in content_type:
            return "retry"
        return "ok"
