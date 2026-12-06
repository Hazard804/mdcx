#!/usr/bin/env python3
"""libredmm.com 爬虫.

站点是 FANZA/DMM 作品的存档库, 前端为 SvelteKit 单页应用, 所有页面路由
(`/movies/{code}` 等) 只返回空壳 HTML, 真实数据全部走 JSON API:

- 搜索: `GET /api/v1/search?q={关键词}`
  - `kind=code`: 命中单部作品, `movie` 字段为作品卡片; `movies` 为空
  - `kind=prefix`: 关键词只解析出系列前缀(如 `SSIS`), `movies` 为候选卡片
  - `kind=text`: 按文本搜索, `movies` 为候选卡片
  - 站点会把关键词归一成番号(如 `ssis001`/`SSIS_1` -> `SSIS-001`), 也会把
    `SSIS-001-4K` 归一成 `SSIS-014`, 因此命中后必须再比对番号才能采用
- 详情: `GET /api/v1/movies/{code}` -> `{"movie": {...}}`, 字段包含标题/简介/
  发行日/时长/评分/演员/导演/制作商/发行商/系列/标签/封面/剧照/关联商品
- 图片与预告片全部来自 DMM: `pics.dmm.co.jp`(原图) / `awsimgsrc.dmm.co.jp`
  (高清镜像) / `cc3001.dmm.co.jp`(预告片). 本爬虫复用 `dmm_new` 的链接规则:
  封面优先升级 AWS 高清源, 升级失败逐级回退原图, 全部失效才留空; 预告片由
  digital 商品的 content_id 拼 freepv 链接并探活
- 站点只收录有码作品(FANZA 通販/配信), FC2、无码、素人番号均返回空, 因此只
  适合加入有码站点列表
"""

import asyncio
import json
import random
import re
from dataclasses import dataclass
from typing import Any, override
from urllib.parse import quote, urlsplit

from parsel import Selector

from mdcx.base.web import check_url, normalize_media_url

from ..config.enums import DownloadableFile
from ..config.manager import manager
from ..config.models import Website
from ..signals import signal
from .base import Context, CralwerException, CrawlerData, GenericBaseCrawler
from .dmm_new import DmmCrawler

BASE_URL = "https://www.libredmm.com"
API_SEARCH = "/api/v1/search"
API_MOVIE = "/api/v1/movies"
MOVIE_PAGE = "/movies"

# 详情页/接口 URL 提取番号; 站点域名可能调整, 因此只按路径匹配, host 不参与判断
API_MOVIE_PATH_RE = re.compile(r"/api/v1/movies/(?P<code>[^/]+)/?$", re.IGNORECASE)
MOVIE_PAGE_PATH_RE = re.compile(r"/movies/(?P<code>[^/]+)/?$", re.IGNORECASE)

# 预告片质量后缀, 由高到低. 只探这 4 档: 覆盖 4K/1080p/720p/360p 的常见组合,
# 既能拿到可用的最高画质, 又不会在无反代环境下把 8 档全部试一遍
TRAILER_QUALITY_SUFFIXES = ("_4k_w", "_hhb_w", "_mmb_w", "_sm_w")

# 抽检剧照的数量, 与 dmm/avbase 保持一致
EXTRAFANART_SAMPLE_SIZE = 3


def normalize_code(value: Any) -> str:
    """归一化番号用于精确比对, 忽略大小写与分隔符差异."""
    return re.sub(r"[^0-9A-Z]", "", str(value or "").upper())


def codes_match(input_number: str, site_code: str) -> bool:
    """判断站点返回的番号是否就是输入番号.

    站点自身也会归一化关键词, 且归一化结果可能与输入完全不是同一部作品:
    `SSIS-001-4K` 会被归一成 `SSIS-014`. 因此除完全一致外, 只容忍输入带上
    字母后缀(如 `-C` 中文字幕版、`-UC` 破解版)的情况, 数字后缀一律视为不同作品.
    """
    target = normalize_code(input_number)
    code = normalize_code(site_code)
    if not target or not code:
        return False
    if target == code:
        return True
    if target.startswith(code) and re.fullmatch(r"[A-Z]{1,3}", target[len(code) :]):
        return True
    return False


def load_payload(raw: Any) -> dict[str, Any]:
    """把接口响应统一转成字典.

    parsel 1.10 起 `Selector.get()` 对 JSON 文本直接返回解析后的对象, 但为兼容
    纯字符串输入, 这里两种形态都处理.
    """
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (list, tuple)) or not raw:
        return {}
    try:
        data = json.loads(str(raw))
    except (json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def parse_release(value: Any) -> str:
    """校验 `YYYY-MM-DD` 日期, 非法值直接丢弃, 避免写入错误发行日."""
    match = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", str(value or ""))
    if not match:
        return ""
    year, month, day = (int(item) for item in match.groups())
    if not (1900 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31):
        return ""
    return f"{year:04d}-{month:02d}-{day:02d}"


def parse_runtime(value: Any) -> str:
    """时长(分钟)转字符串, 非正数视为缺失."""
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return ""
    return str(minutes) if minutes > 0 else ""


def parse_score(review: Any) -> str:
    """评分取 review.average 并保留两位小数; 无人评分时留空, 避免写入占位的 0."""
    if not isinstance(review, dict):
        return ""
    average = review.get("average")
    if average is None or not review.get("count"):
        return ""
    try:
        score = float(average)
    except (TypeError, ValueError):
        return ""
    if score <= 0:
        return ""
    return f"{score:.2f}"


def clean_text(raw: Any) -> str:
    """简介为纯文本, 只做反转义与空行归一."""
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def item_names(items: Any) -> list[str]:
    """从 `[{"id":..,"name":..}]` 结构里按顺序取名称并去重."""
    names: list[str] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def cover_stem(url: str) -> str:
    """去掉 `pl.jpg`/`ps.jpg` 后缀, 得到封面基址; 无法识别时返回空.

    站点根据存档完整度给出大图(`pl`, 800x538 横版)或只有小图(`ps`, 147x200 竖版),
    拿到基址后本爬虫自己决定大小图, 不再依赖站点给出的那一份.
    """
    normalized = str(url or "").strip()
    for suffix in ("pl.jpg", "ps.jpg"):
        if normalized.endswith(suffix):
            return normalized[: -len(suffix)]
    return ""


def prefer_dmm_image_url(url: str) -> str:
    """DMM 图片优先走 AWS 高清镜像; 非 DMM 图片原样返回."""
    return DmmCrawler._prefer_dmm_image_url(url)


def pick_digital_cid(products: Any) -> str:
    """取 digital(配信)商品的 content_id, 用于拼预告片地址.

    只有 `mono`(DVD)商品的作品没有可用的 freepv 预告片, 返回空表示跳过.
    """
    digital: list[dict[str, Any]] = []
    for product in products or []:
        if not isinstance(product, dict):
            continue
        if str(product.get("service") or "").strip().lower() != "digital":
            continue
        if str(product.get("content_id") or "").strip():
            digital.append(product)
    if not digital:
        return ""
    digital.sort(key=lambda item: 0 if item.get("preferred") else 1)
    return str(digital[0].get("content_id") or "").strip().lower()


def dedupe_urls(urls: Any) -> list[str]:
    """按顺序去重, 丢弃空值."""
    return list(dict.fromkeys(str(url or "").strip() for url in urls or [] if str(url or "").strip()))


def _status_from_error(error: Any) -> int:
    """从请求错误信息里取出 HTTP 状态码, 取不到返回 0."""
    match = re.search(r"HTTP (\d{3})", str(error or ""))
    return int(match.group(1)) if match else 0


def _trailer_probe_kind(response: Any) -> str:
    """判断预告片响应: ok 可用 / retry 需要 Range GET 复核 / 其它值表示不可用."""
    if response.status_code in (401, 403, 404, 410):
        return "blocked"
    if response.status_code not in (200, 206):
        return "retry"
    content_type = str(response.headers.get("Content-Type") or "").lower()
    if "text/html" in content_type or "application/xml" in content_type:
        return "blocked"
    if content_type and "video" not in content_type and "octet-stream" not in content_type:
        return "retry"
    return "ok"


def first_name(items: Any) -> str:
    """取 `[{"name":..}]` 里的首个名称, 无内容返回空字符串."""
    names = item_names(items)
    return names[0] if names else ""


@dataclass
class LibredmmContext(Context):
    cover_stem: str = ""
    digital_cid: str = ""


class LibredmmCrawler(GenericBaseCrawler[LibredmmContext]):
    @staticmethod
    def _log(message: str) -> None:
        """请求/网络通道的明细日志, 默认不干扰主日志."""
        signal.add_log(f"ℹ️ [LIBREDMM] {message}")

    @classmethod
    @override
    def site(cls) -> Website:
        return Website.LIBREDMM

    @classmethod
    @override
    def base_url_(cls) -> str:
        return BASE_URL

    @override
    def new_context(self, input) -> LibredmmContext:
        return LibredmmContext(input=input)

    @override
    def _get_headers(self, ctx) -> dict[str, str] | None:
        return {
            "Accept": "application/json",
            "Accept-Language": "ja-JP,ja;q=0.9,zh-CN;q=0.8",
        }

    def movie_page_url(self, code: str) -> str:
        return f"{self.base_url}{MOVIE_PAGE}/{quote(str(code or '').strip(), safe='')}"

    def movie_api_url(self, url: str) -> str:
        """把作品页面地址改写成接口地址; 非作品地址返回空.

        只按路径匹配, 因此用户粘贴其它镜像域名时同样可用, 实际请求仍走当前 base_url.
        """
        path = urlsplit(str(url or "").strip()).path
        for pattern in (API_MOVIE_PATH_RE, MOVIE_PAGE_PATH_RE):
            match = pattern.search(path)
            if match:
                code = quote(match.group("code"), safe="")
                return f"{self.base_url}{API_MOVIE}/{code}"
        return ""

    @override
    async def _generate_search_url(self, ctx) -> str:
        number = str(ctx.input.number or "").strip()
        if not number:
            raise CralwerException("番号为空")
        return f"{self.base_url}{API_SEARCH}?q={quote(number)}"

    @override
    async def _search(self, ctx, search_urls: list[str]) -> list[str] | None:
        last_error = ""
        for search_url in search_urls:
            text, error = await self._fetch_search(ctx, search_url)
            if text is None:
                last_error = error or "请求失败"
                ctx.debug(f"搜索请求失败: {search_url=} {error=}")
                continue
            ctx.debug(f"搜索请求成功: {search_url=}")
            payload = load_payload(text)
            if not payload:
                ctx.debug(f"搜索响应不是合法 JSON: {search_url=}")
                continue
            code = self._match_search_code(ctx, payload)
            if code:
                return [self.movie_page_url(code)]
        if last_error:
            raise CralwerException(f"搜索页请求失败: {last_error}")
        raise CralwerException(f"搜索结果: 未匹配到番号！{ctx.input.number}")

    @staticmethod
    def _match_search_code(ctx, payload: dict[str, Any]) -> str:
        """从搜索响应里取番号并校验是否与输入一致."""
        movie = payload.get("movie") or {}
        code = str(movie.get("code") or "").strip() if isinstance(movie, dict) else ""
        if not code:
            # kind=prefix/text 时没有 movie, 退一步在候选列表里找完全匹配的番号
            code = LibredmmCrawler._match_candidate_code(ctx, payload.get("movies"))
        if not code:
            ctx.debug(
                f"站点未收录该番号: kind={payload.get('kind')} 候选={len(payload.get('movies') or [])} "
                f"number={ctx.input.number}"
            )
            return ""
        if not codes_match(ctx.input.number, code):
            ctx.debug(f"番号比对失败, 丢弃站点结果: 输入={ctx.input.number} 站点={code}")
            return ""
        ctx.debug(f"命中番号: {ctx.input.number} -> {code}")
        return code

    @staticmethod
    def _match_candidate_code(ctx, candidates: Any) -> str:
        for item in candidates or []:
            if not isinstance(item, dict):
                continue
            candidate = str(item.get("code") or "").strip()
            if candidate and codes_match(ctx.input.number, candidate):
                return candidate
        return ""

    @override
    async def _parse_search_page(self, ctx, html: Selector, search_url: str) -> list[str] | None:
        code = self._match_search_code(ctx, load_payload(html.get()))
        return [self.movie_page_url(code)] if code else None

    @override
    async def _fetch_detail(self, ctx, url: str, use_browser: bool | None = False) -> tuple[str | None, str]:
        # 页面路由只有空壳, 一律改写为详情接口
        api_url = self.movie_api_url(url)
        if not api_url:
            ctx.debug(f"无法识别 libredmm 作品网址, 按原样请求: {url}")
            return await self._fetch(ctx, url, use_browser)
        ctx.debug(f"详情接口: {url} -> {api_url}")
        return await self._fetch(ctx, api_url, use_browser)

    @override
    async def _parse_detail_page(self, ctx, html: Selector, detail_url: str) -> CrawlerData | None:
        payload = load_payload(html.get())
        movie = payload.get("movie") if isinstance(payload, dict) else None
        if not isinstance(movie, dict) or not movie:
            raise CralwerException("详情页未返回影片数据（站点可能未收录该番号）")

        code = str(movie.get("code") or "").strip()
        if not code:
            raise CralwerException("数据获取失败: 详情页缺少番号")

        title = str(movie.get("title") or "").strip()
        if not title:
            raise CralwerException("数据获取失败: 未获取到标题")

        cover = movie.get("cover") if isinstance(movie.get("cover"), dict) else {}
        stem = cover_stem(str(cover.get("url") or "").strip()) or cover_stem(str(cover.get("thumb_url") or "").strip())
        ctx.cover_stem = stem
        ctx.digital_cid = pick_digital_cid(movie.get("products"))

        outline = clean_text(movie.get("description"))
        release = parse_release(movie.get("release_date"))
        actors = item_names(movie.get("actresses"))

        return CrawlerData(
            number=code,
            title=title,
            originaltitle=title,
            outline=outline,
            originalplot=outline,
            actors=actors,
            all_actors=list(actors),
            directors=item_names(movie.get("directors")),
            tags=item_names(movie.get("genres")),
            release=release,
            year=release[:4] if release else "",
            runtime=parse_runtime(movie.get("runtime_minutes")),
            score=parse_score(movie.get("review")),
            series=first_name(movie.get("series")),
            studio=first_name(movie.get("makers")),
            publisher=first_name(movie.get("labels")),
            thumb=self._cover_url(stem, big=True) or str(cover.get("url") or "").strip(),
            poster=self._cover_url(stem, big=False),
            extrafanart=dedupe_urls(movie.get("sample_images")),
            # 站点只提供 ps(147x200) 小竖图, 直下反而比由 pl 大图裁剪更差, 统一走裁剪
            image_download=False,
            external_id=self.movie_page_url(code),
        )

    @staticmethod
    def _cover_url(stem: str, *, big: bool) -> str:
        if not stem:
            return ""
        return f"{stem}{'pl.jpg' if big else 'ps.jpg'}"

    @override
    async def post_process(self, ctx, res):
        if not res.number:
            res.number = ctx.input.number
        if not res.originaltitle:
            res.originaltitle = res.title
        if not res.originalplot:
            res.originalplot = res.outline

        res.thumb = await self._resolve_cover_image(ctx, ctx.cover_stem, big=True, fallback=str(res.thumb or ""))
        res.poster = await self._resolve_cover_image(ctx, ctx.cover_stem, big=False, fallback=str(res.poster or ""))

        if DownloadableFile.EXTRAFANART in manager.config.download_files and res.extrafanart:
            res.extrafanart = await self._sanitize_extrafanart(ctx, list(res.extrafanart))
        else:
            res.extrafanart = dedupe_urls(res.extrafanart)

        res.trailer = await self._resolve_trailer(ctx)
        res.image_download = False

        if not res.publisher:
            res.publisher = res.studio
        if not res.year and len(res.release) >= 4:
            res.year = res.release[:4]
        return res

    async def _check_image_url(self, ctx, url: str) -> str:
        """图片探活, 失败返回空字符串; DMM 图片由 check_url 内部走专用校验."""
        media_context = getattr(getattr(ctx, "input", None), "media_context", None)
        if media_context is not None:
            validated = await media_context.check_image_url(url)
        else:
            validated = await check_url(url)
        return str(validated or "").strip()

    async def _resolve_cover_image(self, ctx, stem: str, *, big: bool, fallback: str) -> str:
        """封面取图: 高清镜像 -> 原图 -> 另一尺寸.

        站点给出的 `cover.url` 可能是 "large-guess"(猜出来的大图, 不一定存在) 或
        只有 `small`, 因此每个候选都必须探活后才能用.
        """
        candidates: list[str] = []
        if stem:
            primary = self._cover_url(stem, big=big)
            candidates.extend([prefer_dmm_image_url(primary), primary])
            if big:
                # 大图缺失时退到小图, 至少保证有图可用
                small = self._cover_url(stem, big=False)
                candidates.extend([prefer_dmm_image_url(small), small])
        if fallback:
            candidates.extend([prefer_dmm_image_url(fallback), fallback])

        for candidate in dedupe_urls(candidates):
            normalized = normalize_media_url(candidate)
            validated = await self._check_image_url(ctx, normalized)
            if validated:
                if normalized.startswith("https://awsimgsrc.dmm.co.jp/"):
                    ctx.debug(f"封面使用 AWS 高清源: {validated}")
                elif validated != normalized:
                    ctx.debug(f"封面重定向: {normalized} -> {validated}")
                return validated

        label = "thumb" if big else "poster"
        if candidates:
            ctx.debug(f"封面[{label}]候选全部失效: {len(candidates)}")
            self._log(f"封面[{label}]候选全部失效, 已留空")
        return ""

    async def _sanitize_extrafanart(self, ctx, image_urls: list[str]) -> list[str]:
        """剧照清洗: 随机抽检 3 张, 全通过则整批升级 AWS, 否则逐张回退校验."""
        candidates = dedupe_urls(normalize_media_url(url) for url in image_urls)
        if not candidates:
            return []

        sample_indexes = list(range(len(candidates)))
        if len(candidates) > EXTRAFANART_SAMPLE_SIZE:
            sample_indexes = sorted(random.sample(range(len(candidates)), EXTRAFANART_SAMPLE_SIZE))

        async def validate_candidate(image_url: str, *, prefer_aws: bool) -> str:
            normalized = prefer_dmm_image_url(image_url) if prefer_aws else image_url
            return await self._check_image_url(ctx, normalized)

        sampled = [(index, candidates[index]) for index in sample_indexes]
        sampled_results = await self._gather(validate_candidate(url, prefer_aws=True) for _, url in sampled)
        validated_by_index = {index: validated for (index, _), validated in zip(sampled, sampled_results, strict=True)}

        if all(sampled_results):
            ctx.debug(f"剧照抽检通过: {len(sampled)}/{len(candidates)}，整批升级 AWS")
            valid_urls: list[str] = []
            for index, image_url in enumerate(candidates):
                resolved = validated_by_index.get(index) or prefer_dmm_image_url(image_url)
                if resolved and resolved not in valid_urls:
                    valid_urls.append(resolved)
            return valid_urls

        passed = sum(1 for item in sampled_results if item)
        ctx.debug(f"剧照抽检失败: {passed}/{len(sampled)} 通过，回退全量校验")

        remaining = [(index, url) for index, url in enumerate(candidates) if not validated_by_index.get(index)]
        if remaining:
            remaining_results = await self._gather(validate_candidate(url, prefer_aws=False) for _, url in remaining)
            for (index, _), validated in zip(remaining, remaining_results, strict=True):
                validated_by_index[index] = validated

        valid_urls = []
        for index in range(len(candidates)):
            validated = validated_by_index.get(index, "")
            if validated and validated not in valid_urls:
                valid_urls.append(validated)
        if len(valid_urls) != len(candidates):
            ctx.debug(f"剧照过滤: 保留 {len(valid_urls)}/{len(candidates)}")
        return valid_urls

    @staticmethod
    async def _gather(coros: Any) -> list[str]:
        """并发探活并保持输入顺序."""
        return list(await asyncio.gather(*coros))

    async def _resolve_trailer(self, ctx) -> str:
        """预告片取 freepv 链接: 质量由高到低探活, 命中即停.

        默认不下载预告片时不发请求, 避免无反代环境下白白探测.
        """
        if DownloadableFile.TRAILER not in manager.config.download_files:
            return ""

        cid = ctx.digital_cid
        if not cid or not DmmCrawler._is_valid_dmm_cid(cid):
            ctx.debug(f"无可用 digital content_id, 跳过预告片: {cid=}")
            return ""

        for suffix in TRAILER_QUALITY_SUFFIXES:
            candidate = DmmCrawler._build_freepv_trailer_from_cid(cid, quality_suffix=suffix)
            if not candidate:
                continue
            validated, status = await self._probe_trailer(ctx, candidate)
            if validated:
                ctx.debug(f"预告片命中: cid={cid} suffix={suffix} {validated}")
                self._log(f"预告片命中: cid={cid} {validated}")
                return validated
            ctx.debug(f"预告片探活失败: suffix={suffix} status={status} {candidate}")
        ctx.debug(f"预告片全部候选失效: cid={cid}")
        return ""

    async def _probe_trailer(self, ctx, trailer_url: str) -> tuple[str, int]:
        """预告片探活, 返回 (可用地址, 最后看到的 HTTP 状态码).

        cc3001 对 HEAD 并不总是友好(实测会返回 405), 只靠 HEAD 会误判, 所以:
        - HEAD 明确给出 401/403/404/410 时直接判定该档位不可用, 不再复核
        - HEAD 给出 405 等其它状态, 或网络层直接失败时, 用 Range GET 复核一次
        """
        cookies = {"age_check_done": "1"}
        response, error = await self.async_client.request("HEAD", trailer_url, cookies=cookies)
        if response is None:
            status = _status_from_error(error)
            ctx.debug(f"预告片 HEAD 失败: {trailer_url} {error=}")
            if status in (401, 403, 404, 410):
                return "", status
        else:
            kind = _trailer_probe_kind(response)
            if kind == "ok":
                return str(response.url), int(response.status_code)
            if kind != "retry":
                return "", int(response.status_code)

        response, error = await self.async_client.request(
            "GET", trailer_url, headers={"Range": "bytes=0-0"}, cookies=cookies
        )
        if response is None:
            ctx.debug(f"预告片 GET 失败: {trailer_url} {error=}")
            return "", _status_from_error(error)
        if _trailer_probe_kind(response) == "ok":
            return str(response.url), int(response.status_code)
        return "", int(response.status_code)
