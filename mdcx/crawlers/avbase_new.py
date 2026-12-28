import asyncio
import json
import random
import re
from typing import Any, override
from urllib.parse import quote, unquote, urljoin

from parsel import Selector

from mdcx.base.web import check_url, get_url_content_length, is_dmm_image_url, normalize_media_url

from ..config.enums import DownloadableFile
from ..config.manager import manager
from ..config.models import Website
from ..signals import signal
from .base import BaseCrawler, CralwerException, CrawlerData

SEARCH_FIRST_RESULT_ID_XPATH = "/html/body/div/div/main/div/div[2]/div[2]/div/div/div[1]/div[1]/div[1]/div"
WORK_RESULT_ID_PATTERN = re.compile(r"^[^\s/?#]+$")
SEARCH_RESULT_HREF_PATTERN = re.compile(r"^/works/(?!date(?:/|$)|recent(?:/|$))[^/?#]+$")


def _number_key(value: str) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", str(value or "")).upper()


def number_matches_work(number: str, work_id: str) -> bool:
    """校验 avbase 的 work_id 是否与输入番号一致（忽略分隔符；兼容 259LUXU-1111 ↔ LUXU-1111）."""
    target = _number_key(number)
    work = _number_key(work_id)
    if not target or not work:
        return False
    if target == work:
        return True
    # 三位数字前缀的番号（如 259LUXU-1111）与去掉前缀的 work_id（LUXU-1111）视为同一作品，
    # 两个方向都要兼容，站点不同页面可能返回带前缀或不带前缀的写法
    prefix_pattern = r"\d{3}[A-Z]{2,}\d+"
    if re.fullmatch(prefix_pattern, target) and target[3:] == work:
        return True
    return bool(re.fullmatch(prefix_pattern, work) and work[3:] == target)


class AvbaseCrawler(BaseCrawler):
    @staticmethod
    def _log(message: str) -> None:
        signal.add_log(f"🌐 [AVBASE] {message}")

    @classmethod
    @override
    def site(cls) -> Website:
        return Website.AVBASE

    @classmethod
    @override
    def base_url_(cls) -> str:
        return "https://www.avbase.net"

    @override
    async def _generate_search_url(self, ctx) -> list[str] | str | None:
        number = ctx.input.number.strip()
        if not number:
            raise CralwerException("番号为空")
        return f"{self.base_url}/works?q={quote(number)}"

    @staticmethod
    def _load_next_data(html: Selector) -> dict[str, Any]:
        next_data_text = html.xpath('//script[@id="__NEXT_DATA__"]/text()').get(default="")
        if not next_data_text:
            raise CralwerException("详情页缺少 __NEXT_DATA__")
        try:
            next_data = json.loads(next_data_text)
        except json.JSONDecodeError as error:
            raise CralwerException(f"__NEXT_DATA__ 解析失败: {error}") from error
        if not isinstance(next_data, dict):
            raise CralwerException("__NEXT_DATA__ 格式无效")
        return next_data

    def _work_detail_url(self, result_id: str) -> str:
        return f"{self.base_url}/works/{quote(result_id, safe=':')}"

    @staticmethod
    def _result_id_matches_number(number: str, result_id: str) -> bool:
        """校验搜索结果 ID（可能是 prefix:work_id）里的 work_id 是否与输入番号一致."""
        work_id = result_id.rsplit(":", 1)[-1]
        return number_matches_work(number, work_id)

    @override
    async def _parse_search_page(self, ctx, html: Selector, search_url: str) -> list[str] | str | None:
        number = str(ctx.input.number or "").strip()

        # 优先读取嵌入式数据里的搜索结果，并且只采纳 work_id 与输入番号一致的作品。
        # avbase 的搜索是模糊检索，盲取第一条会把 "03-08" 配到 ten1-3-8、"02-25" 配到 HNDB-203。
        try:
            next_data = self._load_next_data(html)
        except CralwerException:
            next_data = {}
        works = ((next_data.get("props") or {}).get("pageProps") or {}).get("works") or []
        returned_ids: list[str] = []
        first_valid_url: str | None = None
        for work in works:
            if not isinstance(work, dict):
                continue
            work_id = str(work.get("work_id") or "").strip()
            if not work_id:
                continue
            prefix = str(work.get("prefix") or "").strip()
            result_id = f"{prefix}:{work_id}" if prefix else work_id
            returned_ids.append(result_id)
            if not WORK_RESULT_ID_PATTERN.fullmatch(result_id):
                continue
            detail_url = self._work_detail_url(result_id)
            if first_valid_url is None:
                first_valid_url = detail_url
            if not number:
                # 没有番号（底层直接复用解析器）时保持旧行为：取首个作品
                ctx.debug(f"通过 __NEXT_DATA__ 命中首个结果 ID: {result_id}")
                return [detail_url]
            if number_matches_work(number, work_id):
                ctx.debug(f"通过 __NEXT_DATA__ 命中番号匹配的结果 ID: {result_id}")
                return [detail_url]
        if not number and first_valid_url:
            return [first_valid_url]

        # 嵌入式搜索结果不匹配时仍尝试固定 XPath / 作品链接兜底，但候选同样要通过番号校验，
        # 避免 __NEXT_DATA__.works 不完整时直接放弃可用结果，也避免回退到错误的第一个结果。
        first_result_id = html.xpath(f"normalize-space({SEARCH_FIRST_RESULT_ID_XPATH})").get(default="").strip()
        if (
            first_result_id
            and WORK_RESULT_ID_PATTERN.fullmatch(first_result_id)
            and (not number or self._result_id_matches_number(number, first_result_id))
        ):
            detail_url = self._work_detail_url(first_result_id)
            ctx.debug(f"通过固定 XPath 命中首个结果 ID: {first_result_id}")
            return [detail_url]

        # 最后回退到首个作品链接，排除导航里的 /works/recent 与 /works/date。
        for href in html.xpath('//a[starts-with(@href, "/works/")]/@href').getall():
            href_text = str(href).strip()
            if not SEARCH_RESULT_HREF_PATTERN.fullmatch(href_text):
                continue
            result_id = unquote(href_text.rsplit("/", 1)[-1])
            if number and not self._result_id_matches_number(number, result_id):
                continue
            detail_url = urljoin(self.base_url, href_text)
            ctx.debug(f"固定 XPath 未命中，回退到首个作品链接: {detail_url}")
            return [detail_url]

        if number and returned_ids:
            raise CralwerException(
                f"搜索结果均与番号不匹配（输入 {number}，返回 {'、'.join(returned_ids[:3]) or '无'}）"
            )

        return None

    @override
    async def _parse_detail_page(self, ctx, html: Selector, detail_url: str) -> CrawlerData | None:
        next_data = self._load_next_data(html)

        work = ((next_data.get("props") or {}).get("pageProps") or {}).get("work") or {}
        if not work:
            raise CralwerException("详情页 __NEXT_DATA__ 中缺少 work 数据")

        detail_work_id = str(work.get("work_id") or "").strip()
        input_number = str(ctx.input.number or "").strip()
        if detail_work_id and input_number and not number_matches_work(input_number, detail_work_id):
            raise CralwerException(f"详情页番号与输入不一致（输入 {input_number}，返回 {detail_work_id}）")

        products = [product_item for product_item in (work.get("products") or []) if isinstance(product_item, dict)]
        product = self._pick_product(products)

        number = (work.get("work_id") or ctx.input.number).strip()
        prefix = (work.get("prefix") or "").strip()
        external_id = f"{prefix}:{number}" if prefix and number else number
        title = (work.get("title") or product.get("title") or "").strip()
        outline = (
            str(work.get("note") or "").strip()
            or self._extract_description(product)
            or self._extract_best_description(products)
        )
        actors = self._extract_actor_names(work.get("casts") or [])
        directors = self._split_names((product.get("iteminfo") or {}).get("director"))
        tags = self._extract_tag_names(work)
        release = self._parse_release_date(product.get("date") or work.get("min_date") or "")
        runtime = self._parse_runtime((product.get("iteminfo") or {}).get("volume") or "")

        studio = self._extract_nested_name(product, "maker")
        publisher = self._extract_nested_name(product, "label")
        series = self._extract_nested_name(product, "series")

        thumb = self._to_absolute_url(product.get("image_url") or product.get("thumbnail_url") or "")
        poster = self._to_poster_url(thumb)
        extrafanart, extrafanart_product = self._collect_extrafanart(products, product)
        trailer = self._to_absolute_url(product.get("sample_movie_url") or product.get("trailer_url") or "")

        if products:
            picked_product_id = str(product.get("product_id") or "")
            picked_source = str(product.get("source") or "")
            ctx.debug(
                f"详情页 products 数量: {len(products)}; 当前选用: source={picked_source}, product_id={picked_product_id}"
            )
            if extrafanart_product:
                extrafanart_product_id = str(extrafanart_product.get("product_id") or "")
                extrafanart_source = str(extrafanart_product.get("source") or "")
                ctx.debug(
                    f"剧照来源: source={extrafanart_source}, product_id={extrafanart_product_id}, count={len(extrafanart)}"
                )
            if outline:
                ctx.debug(f"简介长度: {len(outline)}")

        return CrawlerData(
            number=number,
            title=title,
            originaltitle=title,
            actors=actors,
            all_actors=actors,
            directors=directors,
            outline=outline,
            originalplot=outline,
            thumb=thumb,
            poster=poster,
            extrafanart=extrafanart,
            release=release,
            runtime=runtime,
            tags=tags,
            studio=studio,
            publisher=publisher or studio,
            series=series,
            trailer=trailer,
            image_download=False,
            external_id=external_id,
        )

    @override
    async def post_process(self, ctx, res):
        if not res.number:
            res.number = ctx.input.number
        if not res.originaltitle:
            res.originaltitle = res.title
        if not res.originalplot:
            res.originalplot = res.outline

        res.thumb, res.poster = self._normalize_thumb_poster(res.thumb, res.poster)

        original_thumb = normalize_media_url(str(res.thumb or "").strip())
        upgraded_thumb = await self._upgrade_dmm_image_url(ctx, original_thumb)
        if upgraded_thumb and upgraded_thumb != original_thumb:
            self._log(f"封面图升级为高清源: {upgraded_thumb}")
        res.thumb = upgraded_thumb
        res.thumb, res.poster = self._normalize_thumb_poster(res.thumb, res.poster)
        res.poster = await self._resolve_poster_url(ctx, res.thumb, res.poster)

        if DownloadableFile.EXTRAFANART in manager.config.download_files and res.extrafanart:
            res.extrafanart = await self._sanitize_extrafanart_urls(ctx, list(res.extrafanart))

        title_text = str(res.title or "").upper()
        is_vr_title = "VR" in title_text
        res.image_download = is_vr_title

        if res.image_download and not res.poster:
            self._log("图片[Poster失效]: 直下封面无可用候选，改为裁剪模式")
            res.image_download = False

        if not res.publisher:
            res.publisher = res.studio
        if res.release and len(res.release) >= 4 and not res.year:
            res.year = res.release[:4]
        return res

    async def _get_url_content_length(self, url: str) -> int | None:
        return await get_url_content_length(url)

    async def _check_image_url(self, ctx, url: str) -> str | None:
        media_context = getattr(getattr(ctx, "input", None), "media_context", None)
        if media_context is not None:
            return await media_context.check_image_url(url)
        return await check_url(url)

    def _pick_product(self, products: list[Any]) -> dict[str, Any]:
        valid_products = [product_item for product_item in products if isinstance(product_item, dict)]
        if not valid_products:
            return {}
        return max(valid_products, key=self._product_score)

    def _product_score(self, product: dict[str, Any]) -> int:
        score = 0
        source = str(product.get("source") or "")
        source_lower = source.lower()
        if "dmm.co.jp" in source_lower or "fanza" in source_lower:
            score += 20
        if product.get("image_url"):
            score += 5
        if (product.get("iteminfo") or {}).get("volume"):
            score += 2
        score += len(product.get("sample_image_urls") or [])
        return score

    @staticmethod
    def _extract_description(product: dict[str, Any]) -> str:
        iteminfo = product.get("iteminfo") or {}
        if not isinstance(iteminfo, dict):
            return ""
        return str(iteminfo.get("description") or "").strip()

    def _extract_best_description(self, products: list[dict[str, Any]]) -> str:
        if not products:
            return ""
        candidates: list[dict[str, Any]] = []
        for product_item in products:
            if self._extract_description(product_item):
                candidates.append(product_item)
        if not candidates:
            return ""
        best = self._pick_product(candidates)
        return self._extract_description(best)

    def _collect_extrafanart(
        self, products: list[dict[str, Any]], preferred_product: dict[str, Any]
    ) -> tuple[list[str], dict[str, Any] | None]:
        best_images: list[str] = []
        best_product: dict[str, Any] | None = None
        best_score: tuple[int, int, int] = (0, 0, 0)

        for product_item in products:
            sample_items = product_item.get("sample_image_urls") or []
            sample_images = self._extract_sample_image_urls(sample_items)
            if not sample_images:
                continue

            current_score = (
                len(sample_images),
                1 if product_item is preferred_product else 0,
                self._product_score(product_item),
            )
            if current_score > best_score:
                best_score = current_score
                best_images = sample_images
                best_product = product_item

        return best_images, best_product

    @staticmethod
    def _extract_actor_names(casts: list[Any]) -> list[str]:
        names: list[str] = []
        for cast_item in casts:
            if not isinstance(cast_item, dict):
                continue
            actor = cast_item.get("actor")
            if isinstance(actor, dict):
                name = str(actor.get("name") or "").strip()
                if name and name not in names:
                    names.append(name)
        return names

    @staticmethod
    def _extract_tag_names(work: dict[str, Any]) -> list[str]:
        names: list[str] = []
        for key in ("genres", "tags"):
            for item in work.get(key) or []:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                if name and name not in names:
                    names.append(name)
        return names

    @staticmethod
    def _extract_nested_name(product: dict[str, Any], field: str) -> str:
        value = product.get(field)
        if isinstance(value, dict):
            return str(value.get("name") or "").strip()
        return ""

    def _to_absolute_url(self, url: str) -> str:
        if not url:
            return ""
        return urljoin(self.base_url, url)

    @staticmethod
    def _to_poster_url(thumb: str) -> str:
        if not thumb:
            return ""
        if thumb.endswith("pl.jpg"):
            return thumb[:-6] + "ps.jpg"
        return thumb

    @staticmethod
    def _prefer_dmm_image_url(url: str) -> str:
        normalized = normalize_media_url(str(url or "").strip())
        if not normalized:
            return ""
        if "pics.dmm.co.jp" in normalized:
            return normalized.replace("pics.dmm.co.jp", "awsimgsrc.dmm.co.jp/pics_dig").replace("/adult/", "/")
        return normalized

    @staticmethod
    def _normalize_thumb_poster(thumb: str | None, poster: str | None) -> tuple[str, str]:
        thumb_url = str(thumb or "").strip()
        poster_url = str(poster or "").strip()

        for candidate_url in (thumb_url, poster_url):
            split = AvbaseCrawler._split_cover_base_url(candidate_url)
            if split:
                base_url, _ = split
                return base_url + "pl.jpg", base_url + "ps.jpg"

        if thumb_url and not poster_url:
            return thumb_url, thumb_url
        if poster_url and not thumb_url:
            return poster_url, poster_url
        return thumb_url, poster_url

    @staticmethod
    def _split_cover_base_url(url: str) -> tuple[str, str] | None:
        if url.endswith("pl.jpg"):
            return url[:-6], "pl"
        if url.endswith("ps.jpg"):
            return url[:-6], "ps"
        return None

    async def _upgrade_dmm_image_url(self, ctx, image_url: str) -> str:
        normalized = normalize_media_url(image_url)
        if not normalized:
            return ""
        if "pics.dmm.co.jp" in normalized:
            aws_url = normalized.replace("pics.dmm.co.jp", "awsimgsrc.dmm.co.jp/pics_dig").replace("/adult/", "/")
            if validated_aws := await self._check_image_url(ctx, aws_url):
                return str(validated_aws)
        if is_dmm_image_url(normalized):
            if validated_original := await self._check_image_url(ctx, normalized):
                return str(validated_original)
            self._log(f"高清图校验失败，丢弃原图: {normalized}")
            return ""
        return normalized

    async def _resolve_poster_url(self, ctx_or_thumb, thumb: str | None = None, poster: str | None = None) -> str:
        ctx = None
        if poster is None:
            thumb, poster = ctx_or_thumb, thumb
        else:
            ctx = ctx_or_thumb
        candidates = list(
            dict.fromkeys(
                filter(
                    None,
                    [
                        normalize_media_url(str(poster or "").strip()),
                        normalize_media_url(self._to_poster_url(str(thumb or "").strip())),
                    ],
                )
            )
        )
        for candidate in candidates:
            if is_dmm_image_url(candidate):
                if validated := await self._check_image_url(ctx, candidate):
                    return str(validated)
                continue
            return candidate
        return ""

    async def _sanitize_extrafanart_urls(self, ctx_or_image_urls, image_urls: list[str] | None = None) -> list[str]:
        ctx = None
        if image_urls is None:
            image_urls = ctx_or_image_urls
        else:
            ctx = ctx_or_image_urls
        candidates: list[str] = []
        seen: set[str] = set()
        for image_url in image_urls:
            normalized = normalize_media_url(self._to_absolute_url(image_url))
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            candidates.append(normalized)

        if not candidates:
            return []

        sample_indexes = list(range(len(candidates)))
        if len(candidates) > 3:
            sample_indexes = sorted(random.sample(range(len(candidates)), 3))

        async def validate_candidate(image_url: str, *, prefer_aws: bool) -> str:
            normalized = self._prefer_dmm_image_url(image_url) if prefer_aws else image_url
            if is_dmm_image_url(normalized):
                validated = await self._check_image_url(ctx, normalized)
                if not validated:
                    return ""
                return str(validated)
            return normalized

        sampled_candidates = [(index, candidates[index]) for index in sample_indexes]
        sampled_results = await asyncio.gather(
            *[validate_candidate(image_url, prefer_aws=True) for _, image_url in sampled_candidates]
        )
        validated_by_index = {
            index: validated for (index, _), validated in zip(sampled_candidates, sampled_results, strict=True)
        }

        if all(sampled_results):
            self._log(f"剧照抽检通过: 随机抽检 {len(sampled_candidates)}/{len(candidates)}，整批升级 AWS")
            valid_urls: list[str] = []
            for index, image_url in enumerate(candidates):
                resolved_url = validated_by_index.get(index) or self._prefer_dmm_image_url(image_url) or image_url
                if resolved_url not in valid_urls:
                    valid_urls.append(resolved_url)
            return valid_urls

        passed_count = sum(1 for image_url in sampled_results if image_url)
        self._log(f"剧照抽检失败: 随机抽检 {passed_count}/{len(sampled_candidates)} 通过，回退全量校验")

        remaining_candidates = [
            (index, image_url) for index, image_url in enumerate(candidates) if not validated_by_index.get(index)
        ]
        if remaining_candidates:
            # 复用抽检结果，避免回退后对已探测过的 URL 重复发起请求。
            remaining_results = await asyncio.gather(
                *[validate_candidate(image_url, prefer_aws=False) for _, image_url in remaining_candidates]
            )
            for (index, _), validated in zip(remaining_candidates, remaining_results, strict=True):
                validated_by_index[index] = validated

        valid_urls: list[str] = []
        for index in range(len(candidates)):
            normalized = validated_by_index.get(index, "")
            if normalized and normalized not in valid_urls:
                valid_urls.append(normalized)
        return valid_urls

    def _extract_sample_image_urls(self, sample_image_urls: list[Any]) -> list[str]:
        images: list[str] = []
        for item in sample_image_urls:
            url = ""
            if isinstance(item, dict):
                url = str(item.get("l") or item.get("s") or "").strip()
            elif isinstance(item, str):
                url = item.strip()
            if not url:
                continue
            abs_url = self._to_absolute_url(url)
            if abs_url not in images:
                images.append(abs_url)
        return images

    @staticmethod
    def _parse_runtime(raw: str) -> str:
        raw = str(raw).strip()
        if not raw:
            return ""

        if match := re.search(r"(\d{1,2})[:：](\d{1,2})[:：](\d{1,2})", raw):
            hours, minutes, seconds = (int(group) for group in match.groups())
            total_minutes = hours * 60 + minutes
            if total_minutes == 0 and seconds > 0:
                return "1"
            return str(total_minutes)

        if match := re.search(r"\d+", raw):
            return match.group()
        return raw

    @staticmethod
    def _split_names(raw: str | None) -> list[str]:
        if not raw:
            return []
        names: list[str] = []
        for part in re.split(r"[,，、/／|]", str(raw)):
            name = part.strip()
            if name and name not in names:
                names.append(name)
        return names

    @staticmethod
    def _parse_release_date(raw: str) -> str:
        raw = str(raw).strip()
        if not raw:
            return ""

        if match := re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", raw):
            year, month, day = match.groups()
            return f"{year}-{int(month):02d}-{int(day):02d}"

        if match := re.search(r"^[A-Za-z]{3}\s+([A-Za-z]{3})\s+(\d{1,2})\s+(\d{4})", raw):
            month_name, day, year = match.groups()
            month = {
                "jan": 1,
                "feb": 2,
                "mar": 3,
                "apr": 4,
                "may": 5,
                "jun": 6,
                "jul": 7,
                "aug": 8,
                "sep": 9,
                "oct": 10,
                "nov": 11,
                "dec": 12,
            }.get(month_name.lower())
            if month:
                return f"{year}-{month:02d}-{int(day):02d}"

        return raw
