import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import date
from itertools import chain
from typing import TYPE_CHECKING

from ..config.enums import FixedScrapingType
from ..config.manager import manager
from ..config.models import Language, Website
from ..gen.field_enums import CrawlerResultFields
from ..manual import ManualConfig
from ..models.enums import FileMode
from ..models.flags import Flags
from ..models.log_buffer import LogBuffer
from ..models.log_style import FieldTrace, render_field_sources, summarize_value
from ..models.types import CrawlerInput, CrawlerResponse, CrawlerResult, CrawlersResult, CrawlTask
from ..number import is_uncensored
from ..utils.dataclass import update
from ..utils.western import looks_like_western_path
from .mosaic import is_guochan_mosaic, is_plain_uncensored_mosaic, normalize_mosaic

if TYPE_CHECKING:
    from ..config.models import Config
    from ..crawler import CrawlerProviderProtocol


MULTI_LANGUAGE_WEBSITES = [  # 支持多语言, language 参数有意义
    Website.AIRAV_CC,
    Website.IQQTV,
    Website.JAVLIBRARY,
]
SPECIFIC_CRAWLER_TITLE_LANGUAGE_SITES = {
    Website.AIRAV_CC,
    Website.IQQTV,
    Website.AVSEX,
    Website.JAVLIBRARY,
    Website.MDTV,
    Website.MADOUQU,
    Website.LULUBAR,
}


def sprint_source(website: Website, language: Language) -> str:
    if language == Language.UNDEFINED:
        return f"{website.value}"
    return f"{website.value} ({language.value})"


def _normalize_release_value(value: object) -> str:
    release = str(value).strip()
    if not release:
        return ""
    release = release.replace("/", "-").replace(".", "-")
    if not (match := re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", release)):
        return ""
    year, month, day = (int(part) for part in match.groups())
    try:
        return date(year, month, day).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _is_suren_number(file_number: str, short_number: str) -> bool:
    return bool(short_number) or "SIRO" in file_number.upper()


@dataclass(frozen=True)
class ScrapeClassification:
    scraping_type: FixedScrapingType
    scraping_type_source: str
    sites: list[Website] | set[Website] | None = None
    website: Website | None = None
    mosaic: str = ""
    # 指定站点抓取失败后可以回退的通用站点列表。
    # 仅用于「专属站只覆盖部分番号」的场景(如 mywife 官网只保留在架作品),
    # 其它指定站点保持原行为, 避免无谓的多站请求。
    fallback_sites: list[Website] | set[Website] | None = None


def classify_scrape_task(task_input: CrawlTask, config: "Config", use_fixed_type: bool = True) -> ScrapeClassification:
    file_number = task_input.number
    file_path = task_input.file_path
    file_path_str = str(file_path).lower() if file_path else ""
    mosaic = task_input.mosaic

    fixed_type = config.fixed_scraping_type
    fixed_sites = {
        FixedScrapingType.YOUMA: config.website_youma,
        FixedScrapingType.WUMA: config.website_wuma,
        FixedScrapingType.SUREN: config.website_suren,
        FixedScrapingType.FC2: config.website_fc2,
        FixedScrapingType.OUMEI: config.website_oumei,
        FixedScrapingType.GUOCHAN: config.website_guochan,
    }
    if use_fixed_type and fixed_type != FixedScrapingType.AUTO:
        return ScrapeClassification(fixed_type, "fixed", sites=fixed_sites[fixed_type])

    if (
        is_guochan_mosaic(mosaic)
        or (re.search(r"([^A-Z]|^)MD[A-Z-]*\d{4,}", file_number) and "MDVR" not in file_number)
        or re.search(r"MKY-[A-Z]+-\d{3,}", file_number)
    ):
        return ScrapeClassification(FixedScrapingType.GUOCHAN, "auto", sites=config.website_guochan, mosaic="国产")

    if file_number.startswith("KIN8"):
        return ScrapeClassification(FixedScrapingType.YOUMA, "auto", website=Website.KIN8)

    if file_number.startswith("DLID"):
        return ScrapeClassification(FixedScrapingType.AUTO, "auto", website=Website.GETCHU)

    if "getchu" in file_path_str or "里番" in file_path_str or "裏番" in file_path_str:
        return ScrapeClassification(FixedScrapingType.AUTO, "auto", website=Website.GETCHU_DMM)

    if "mywife" in file_path_str:
        # 舞ワイフ官网只保留在架作品, 且详情页按站内作品主键索引, 老番号必然拿不到数据;
        # 失败后回退到有码通用站点( javdb 等 ), 否则整条任务直接判失败
        return ScrapeClassification(
            FixedScrapingType.YOUMA, "auto", website=Website.MYWIFE, fallback_sites=config.website_youma
        )

    if "FC2" in file_number.upper():
        file_number_1 = re.search(r"\d{5,}", file_number)
        if file_number_1:
            return ScrapeClassification(FixedScrapingType.FC2, "auto", sites=config.website_fc2)
        if not use_fixed_type:
            return ScrapeClassification(FixedScrapingType.AUTO, "auto")
        raise Exception(f"未识别的 FC2 番号: {file_number}")

    if (
        re.search(r"[^.]+\.\d{2}\.\d{2}\.\d{2}", file_number)
        or ("欧美" in file_path_str and "东欧美" not in file_path_str)
        or looks_like_western_path(file_path, escape_strings=manager.computed.escape_string_list)
    ):
        return ScrapeClassification(FixedScrapingType.OUMEI, "auto", sites=config.website_oumei)

    if is_plain_uncensored_mosaic(mosaic):
        return ScrapeClassification(FixedScrapingType.WUMA, "auto", sites=config.website_wuma)

    if _is_suren_number(file_number, task_input.short_number):
        return ScrapeClassification(FixedScrapingType.SUREN, "auto", sites=config.website_suren)

    if is_uncensored(file_number):
        return ScrapeClassification(FixedScrapingType.WUMA, "auto", sites=config.website_wuma)

    if re.match(r"\D{2,}00\d{3,}", file_number) and "-" not in file_number and "_" not in file_number:
        return ScrapeClassification(FixedScrapingType.YOUMA, "auto", sites={Website.DMM})

    return ScrapeClassification(FixedScrapingType.YOUMA, "auto", sites=config.website_youma)


def apply_scrape_classification(result: CrawlersResult, classification: ScrapeClassification) -> None:
    result.scraping_type = classification.scraping_type
    result.scraping_type_source = classification.scraping_type_source


def classify_existing_scrape_result(
    task_input: CrawlTask, result: CrawlersResult, config: "Config", use_fixed_type: bool = True
) -> ScrapeClassification:
    # 读取已有 NFO 时保留文件上下文，只用 NFO 中更可信的番号和马赛克覆盖分类输入。
    classification_input = update(
        task_input,
        {
            "number": result.number or task_input.number,
            "mosaic": result.mosaic or task_input.mosaic,
        },
    )
    classification = classify_scrape_task(classification_input, config, use_fixed_type=use_fixed_type)
    apply_scrape_classification(result, classification)
    return classification


def _deal_res(res: CrawlersResult) -> CrawlersResult:
    res.mosaic = normalize_mosaic(res.mosaic)

    # 标签
    tag = re.sub(r",\d+[kKpP],", ",", res.tag)
    tag_rep_word = [",HD高画质", ",HD高畫質", ",高画质", ",高畫質"]
    for each in tag_rep_word:
        if tag.endswith(each):
            tag = tag.replace(each, "")
        tag = tag.replace(each + ",", ",")
    res.tag = tag

    # 发行日期
    res.release = _normalize_release_value(res.release)

    # 评分
    if res.score:
        res.score = f"{float(res.score):.1f}"

    # publisher
    if not res.publisher:
        res.publisher = res.studio

    # 字符转义，避免显示问题
    key_word = [
        "title",
        "originaltitle",
        "number",
        "outline",
        "originalplot",
        "series",
        "studio",
        "publisher",
    ]
    rep_word = {
        "&amp;": "&",
        "&lt;": "<",
        "&gt;": ">",
        "&apos;": "'",
        "&quot;": '"',
        "&lsquo;": "「",
        "&rsquo;": "」",
        "&hellip;": "…",
        "<br/>": "",
        "・": "·",
        """: "「",
        """: "」",
        "...": "…",
        "\xa0": "",
        "\u3000": "",
        "\u2800": "",
    }
    for each in key_word:
        for key, value in rep_word.items():
            # res[each] = res[each].replace(key, value)
            setattr(res, each, getattr(res, each).replace(key, value))

    return res


class FileScraper:
    def __init__(self, config: "Config", crawler_provider: "CrawlerProviderProtocol"):
        self.config = config
        self.crawler_provider = crawler_provider

    @staticmethod
    def _is_invalid_runtime(value: object) -> bool:
        runtime = str(value).strip()
        if not runtime:
            return False
        if re.fullmatch(r"0+(?:\.0+)?", runtime):
            return True
        return False

    @staticmethod
    def _normalize_release(value: object) -> str:
        return _normalize_release_value(value)

    @staticmethod
    def _normalize_year(value: object) -> str:
        year = str(value).strip()
        if not year:
            return ""
        if not (match := re.search(r"\d{4}", year)):
            return ""
        year = match.group()
        return "" if year == "0000" else year

    @staticmethod
    def _get_cached_site_result(
        all_res: dict[tuple[Website, Language], CrawlerResult],
        site: Website,
        language: Language,
    ) -> CrawlerResult | None:
        if site not in MULTI_LANGUAGE_WEBSITES:
            language = Language.UNDEFINED
        if data := all_res.get((site, language)):
            return data
        return all_res.get((site, Language.UNDEFINED))

    def _collect_extrafanart_candidates(
        self,
        all_res: dict[tuple[Website, Language], CrawlerResult],
        failed: set[tuple[Website, Language]],
        sites: list[Website],
        language: Language,
        primary_source: str,
    ) -> list[tuple[str, list[str]]]:
        """
        按剧照优先级收集已请求站点的剧照，作为下载失败时的回退候选。

        只读取本次刮削已有的结果，不额外发起请求。主来源之前的站点在字段聚合时必然已请求过，
        之后的站点只有命中缓存或请求失败时才视为“已请求”，其余留待下载阶段按需补爬。
        """
        candidates: list[tuple[str, list[str]]] = []
        primary_index = next((index for index, site in enumerate(sites) if site.value == primary_source), len(sites))
        for index, site in enumerate(sites):
            key = (site, language) if site in MULTI_LANGUAGE_WEBSITES else (site, Language.UNDEFINED)
            data = self._get_cached_site_result(all_res, site, language)
            if index >= primary_index and data is None and key not in failed:
                continue
            candidates.append((site.value, list(data.extrafanart) if data and data.extrafanart else []))
        return candidates

    async def iter_extra_fanart_candidates(
        self,
        task_input: CrawlTask,
        classification: ScrapeClassification,
        consulted_sources: set[str],
    ) -> AsyncIterator[tuple[str, list[str]]]:
        """
        剧照整批下载失败时，按剧照优先级继续爬取尚未请求过的已设置站点。

        该生成器只在被迭代时才会发起请求，不设数量上限，是否停止由调用方决定。
        """
        extrafanart_field_config = self.config.get_field_config(CrawlerResultFields.EXTRAFANART)
        if hasattr(self.config, "get_type_field_config"):
            priority_sites = self.config.get_type_field_config(
                classification.scraping_type, CrawlerResultFields.EXTRAFANART
            ).site_prority
        else:
            priority_sites = extrafanart_field_config.site_prority
        type_site_set = set(classification.sites or [])
        field_language = extrafanart_field_config.language

        # 回退时只能按番号重新搜索：若沿用指定详情页 URL，会把上一个网站的页面交给其它网站解析
        task_input.appoint_url = ""

        for site in priority_sites:
            if type_site_set and site not in type_site_set:
                continue
            if site.value in consulted_sources:
                continue
            if Flags.stop_requested:
                return

            # 多语言站点未指定语言时使用日语，与 _call_crawlers 的取值规则保持一致
            language = field_language
            if site in MULTI_LANGUAGE_WEBSITES and language == Language.UNDEFINED:
                language = Language.JP
            task_input.language = language
            task_input.org_language = language

            try:
                web_data = await self._call_crawler(task_input, site)
            except Exception as e:
                LogBuffer.log().write(f"\n ℹ️ Extra背景图 回退来源不可用: {site.value} ({e})")
                continue
            if web_data.data is None or not web_data.data.extrafanart:
                continue
            yield site.value, list(web_data.data.extrafanart)

    async def _call_crawler(
        self, task_input: CrawlerInput, website: Website, timeout: float | None = 30
    ) -> CrawlerResponse:
        """
        调用指定网站的爬虫函数

        Args:
            task_input (CrawlerInput): 包含爬虫所需的输入数据
            website (str): 网站名称
            timeout (float | None): 请求超时时间，默认为30秒

        Raises:
            asyncio.TimeoutError: 如果请求超时
            Exception: 爬虫函数抛出的异常
        """
        short_number = task_input.short_number
        original_number = task_input.number

        # 259LUXU-1111， mgstage 和 avsex 之外使用 LUXU-1111（素人番号时，short_number有值，不带前缀数字；反之，short_number为空)
        if short_number and website != "mgstage" and website != "avsex":
            task_input.number = short_number

        try:
            c = await self.crawler_provider.get(website)

            # 移除外层超时限制，让内层的 GatherGroup 处理超时和重试
            # 原有的超时机制已由各个 HTTP 请求单独处理
            r = await c.run(task_input)
            return r
        finally:
            task_input.number = original_number

    async def _call_crawlers(
        self, task_input: CrawlerInput, classification: ScrapeClassification | list[Website] | set[Website]
    ) -> CrawlersResult | None:
        """
        获取一组网站的数据：按照设置的网站组，请求各字段数据，并返回最终的数据
        采用按需请求策略：仅请求必要的网站，失败时才请求下一优先级网站
        """
        use_type_field_config = isinstance(classification, ScrapeClassification)
        if not isinstance(classification, ScrapeClassification):
            classification = ScrapeClassification(FixedScrapingType.AUTO, "compat", sites=classification)
        type_sites = list(classification.sites or [])
        type_site_set = set(type_sites)
        all_res: dict[tuple[Website, Language], CrawlerResult] = {}
        failed: set[tuple[Website, Language]] = set()  # 记录失败的网站
        reduced = CrawlersResult.empty()
        req_info: list[str] = []  # 请求信息列表
        fail_details: list[str] = []  # 所有来源失败时写入错误缓冲，避免静默失败
        # 字段来源改成结构化收集, 循环结束后统一渲染:
        # 历史上每个字段都重复打印优先级设置与分隔线, 19 个字段就是 19 遍噪音
        field_traces: list[FieldTrace] = []
        try_all_images = bool(
            getattr(self.config, "scrape_like", "") == "info"
            and getattr(self.config, "field_priority_try_all_images", False)
        )
        image_fields = {CrawlerResultFields.THUMB, CrawlerResultFields.POSTER}

        # 按字段分别处理，每个字段按优先级尝试获取
        for field in ManualConfig.REDUCED_FIELDS:
            # 获取该字段的优先级列表
            f_config = self.config.get_field_config(field)
            if use_type_field_config and hasattr(self.config, "get_type_field_config"):
                type_field_config = self.config.get_type_field_config(classification.scraping_type, field)
            else:
                type_field_config = f_config
            f_sites = [s for s in type_field_config.site_prority if s in type_site_set]
            f_lang = f_config.language

            trace = FieldTrace(field=field.value)
            field_traces.append(trace)

            # 按优先级依次尝试获取字段值
            for site in f_sites:
                # 检查是否已经请求过该网站
                key = (site, f_lang)

                # 如果网站不支持多语言, 则使用 UNDEFINED
                if site not in MULTI_LANGUAGE_WEBSITES:
                    key = (site, Language.UNDEFINED)

                # 如果已有该网站数据，直接使用
                if key in all_res:
                    site_data = all_res[key]
                elif key in failed:
                    # 不再请求已失败的网站; 失败本身已由 site_log 汇总, 这里不重复记
                    continue
                else:
                    # 如果网站数据尚未请求，则进行请求
                    try:
                        task_input.language = f_lang
                        task_input.org_language = f_lang
                        # 多语言网站, 指定一个默认语言
                        if site in MULTI_LANGUAGE_WEBSITES and key[1] == Language.UNDEFINED:
                            task_input.language = Language.JP
                            task_input.org_language = Language.JP
                        web_data = await self._call_crawler(task_input, site)
                        elapsed = web_data.debug_info.execution_time
                        req_info.append(f"{site.value} {elapsed:.2f}s ✅")
                        if web_data.data is None:
                            if e := web_data.debug_info.error:
                                raise e
                            raise ValueError(f"{site} 返回了空数据")
                        site_data = web_data.data
                        # 处理并保存结果
                        all_res[key] = web_data.data
                        # 多语言网站, 如果 undefined 尚不存在, 也使用当前语言数据
                        if site in MULTI_LANGUAGE_WEBSITES and (site, Language.UNDEFINED) not in all_res:
                            all_res[(site, Language.UNDEFINED)] = web_data.data
                    except TimeoutError:
                        req_info.append(f"{site.value} 超时 ❌")
                        fail_details.append(f"{site.value}(请求超时)")
                        failed.add(key)
                        continue
                    except Exception as e:
                        req_info.append(f"{site.value} 失败 ❌")
                        reason = " ".join(str(e).split())
                        if len(reason) > 180:
                            reason = reason[:180] + "..."
                        fail_details.append(f"{site.value}({reason or type(e).__name__})")
                        failed.add(key)
                        continue

                # 检查字段数据
                field_value = getattr(site_data, field.value, None)
                if not field_value:
                    # 站点没有这个字段属于常态, 只影响「未获取」的判定, 不进舍弃列表
                    continue
                if field == CrawlerResultFields.RUNTIME and self._is_invalid_runtime(field_value):
                    trace.drops.append((site.value, f"时长无效（{field_value}）"))
                    continue
                if field == CrawlerResultFields.RELEASE:
                    normalized_release = self._normalize_release(field_value)
                    if not normalized_release:
                        trace.drops.append((site.value, f"日期无效（{field_value}）"))
                        continue
                    field_value = normalized_release
                if field == CrawlerResultFields.YEAR:
                    normalized_year = self._normalize_year(field_value)
                    if not normalized_year:
                        trace.drops.append((site.value, f"年份无效（{field_value}）"))
                        continue
                    field_value = normalized_year

                is_primary_field_value = not getattr(reduced, field.value, None)

                # 添加来源信息
                if is_primary_field_value:
                    reduced.field_sources[field] = site.value

                # 添加 external_id
                reduced.external_ids[site] = site_data.external_id

                if field == CrawlerResultFields.POSTER and is_primary_field_value:
                    reduced.image_download = site_data.image_download
                elif field == CrawlerResultFields.ORIGINALTITLE and site_data.actor:
                    reduced.amazon_orginaltitle_actor = site_data.actor.split(",")[0]

                # 保存数据
                if is_primary_field_value:
                    setattr(reduced, field.value, field_value)
                    trace.winner = site.value
                    trace.summary = summarize_value(field.value, field_value)
                elif try_all_images and field in image_fields:
                    trace.candidates.append((site.value, summarize_value(field.value, field_value)))
                # 找到有效数据，跳出循环继续处理下一个字段
                if not (try_all_images and field in image_fields):
                    break
            # 没有 break 说明所有来源都没有该字段: winner 为空即代表此语义, 无需额外记录

        # 所有来源均失败: 把站点级原因写入错误缓冲，供界面与日志展示失败原因
        if len(all_res) == 0:
            if fail_details:
                LogBuffer.error().write("所有来源均无结果: " + "；".join(fail_details))
            elif req_info:
                LogBuffer.error().write("所有来源未返回有效数据: " + " → ".join(req_info))
            return None

        # 站点返回的番号（配合巢状字段聚合结果，供 prefer_site_number 覆盖文件名番号）：
        # 非 prefer 站点最终仍会沿用文件名番号，但这里保留原始值与来源供判断
        for site in type_sites:
            site_result = next(
                (data for (key_site, _), data in all_res.items() if key_site == site and data.number),
                None,
            )
            if site_result is not None:
                reduced.number = site_result.number
                reduced.base_number = getattr(site_result, "base_number", "")
                reduced.field_sources[CrawlerResultFields.NUMBER] = site.value
                break

        if use_type_field_config and hasattr(self.config, "get_type_field_config"):
            poster_priority_config = self.config.get_type_field_config(
                classification.scraping_type, CrawlerResultFields.POSTER
            )
        else:
            poster_priority_config = self.config.get_field_config(CrawlerResultFields.POSTER)

        poster_priority_sites = poster_priority_config.site_prority
        poster_language = self.config.get_field_config(CrawlerResultFields.POSTER).language

        # 需尽力收集的字段
        for data in all_res.values():
            # 记录所有来源的 thumb url 以便后续下载
            if data.thumb:
                reduced.thumb_list.append((data.source, data.thumb))

        for site in poster_priority_sites:
            data = self._get_cached_site_result(all_res, site, poster_language)
            # 记录海报候选时严格遵循当前类型的海报优先级，避免其它字段请求过的站点混入候选。
            if data and data.poster:
                reduced.poster_list.append((data.source, data.poster, data.image_download))

        # 记录剧照候选，供剧照整批下载失败时按优先级回退；这里只读缓存，不新增请求
        extrafanart_field_config = self.config.get_field_config(CrawlerResultFields.EXTRAFANART)
        if use_type_field_config and hasattr(self.config, "get_type_field_config"):
            extrafanart_priority_config = self.config.get_type_field_config(
                classification.scraping_type, CrawlerResultFields.EXTRAFANART
            )
        else:
            extrafanart_priority_config = extrafanart_field_config
        extrafanart_sites = [site for site in extrafanart_priority_config.site_prority if site in type_site_set]
        reduced.extrafanart_list = self._collect_extrafanart_candidates(
            all_res,
            failed,
            extrafanart_sites,
            extrafanart_field_config.language,
            reduced.extrafanart_from,
        )

        for data in all_res.values():
            # 记录所有来源的 actor 用于 Amazon 搜图
            if data.actor:
                reduced.actor_amazon.extend(data.actors)
        # 去重
        reduced.thumb_list = list(dict.fromkeys(reduced.thumb_list))  # 保序
        reduced.poster_list = list(dict.fromkeys(reduced.poster_list))  # 保序
        reduced.actor_amazon = list(set(reduced.actor_amazon))

        # 处理 release
        if normalized_release := self._normalize_release(reduced.release):
            reduced.release = normalized_release
        else:
            reduced.release = ""

        # 处理 year
        if normalized_year := self._normalize_year(reduced.year):
            reduced.year = normalized_year
        elif reduced.release:
            reduced.year = reduced.release[:4]
        else:
            reduced.year = ""

        # 处理 mosaic
        for site, result in all_res.items():
            if mosaic := normalize_mosaic(result.mosaic):
                reduced.mosaic = mosaic
                break

        # 使用 actors 字段补全 all_actors, 理想情况下前者应该是后者的子集
        # 对 actors 的所有后处理都需要同样地应用到 all_actors
        reduced.all_actors = list(dict.fromkeys(chain(reduced.all_actors, reduced.actors)))

        reduced.site_log = f"\n 🌐 站点: {' → '.join(req_info)}" if req_info else ""

        # 字段来源在这里一次性渲染: 字段 → 站点 的对照表 + 站点耗时 + 被舍弃的候选。
        # 主表只回答「哪个字段来自哪」, 细节留给「舍弃的候选」段。
        reduced.field_log = render_field_sources(field_traces)

        return reduced

    def _get_specific_crawler_language(self, website: Website) -> tuple[Language, Language]:
        title_language = self.config.get_field_config(CrawlerResultFields.TITLE).language
        org_language = title_language

        if website not in SPECIFIC_CRAWLER_TITLE_LANGUAGE_SITES:
            title_language = Language.JP
        elif website == Website.MDTV:
            title_language = Language.ZH_CN

        return title_language, org_language

    def _convert_specific_crawler_result(
        self,
        web_data_json: CrawlerResult,
        website: Website,
        title_language: Language,
        execution_time: float,
    ) -> CrawlersResult:
        res = update(CrawlersResult.empty(), web_data_json)
        if res.title:
            if res.thumb:
                res.thumb_list = [(website, res.thumb)]
            if res.poster:
                res.poster_list = [(website, res.poster, res.image_download)]

            # 加入来源信息
            res.field_sources = dict.fromkeys(CrawlerResultFields, website.value)

            # external_id
            res.external_ids[website] = web_data_json.external_id

            res.site_log = f"\n 🌐 站点: {sprint_source(website, title_language)} ({execution_time:.2f}s)"

        res.actor_amazon = web_data_json.actors
        res.all_actors = list(dict.fromkeys(chain(res.all_actors, web_data_json.actors)))
        return res

    async def _use_site_number(self, res: CrawlersResult) -> bool:
        """是否用爬虫返回的番号覆盖文件名识别出的番号.

        欧美内容没有固定番号体系, 文件名通常是「系列.日期.标题」这类自由拼写, 番号识别
        常常退化为整个文件名; 此时站点用「系列.日期」生成的编号才是可用于命名的标识,
        否则命名模板 `{{ number }}` 渲染出的仍是原文件名, 表现为「刮削成功但名称没变」.
        """
        if not res.number:
            return False
        site_name = res.field_sources.get(CrawlerResultFields.NUMBER, "")
        if not site_name:
            return False
        try:
            website = Website(site_name)
        except ValueError:
            return False
        try:
            crawler = await self.crawler_provider.get(website)
        except Exception:
            # 取不到爬虫实例时保守退回原番号, 不能因为判断开关本身让刮削失败
            return False
        # 用 getattr 兜底: 测试替身或第三方爬虫不一定继承当前基类
        prefer = getattr(crawler, "prefer_site_number", None)
        return bool(prefer()) if callable(prefer) else False

    async def _call_specific_crawler(self, task_input: CrawlerInput, website: Website) -> CrawlersResult | None:
        file_number = task_input.number
        short_number = task_input.short_number

        title_language, org_language = self._get_specific_crawler_language(website)
        task_input.language = title_language
        task_input.org_language = org_language
        web_data = await self._call_crawler(task_input, website)
        web_data_json = web_data.data
        if web_data_json is None:
            if e := web_data.debug_info.error:
                LogBuffer.error().write(str(e))
            return None

        res = self._convert_specific_crawler_result(
            web_data_json, website, title_language, web_data.debug_info.execution_time
        )

        if short_number:
            res.number = file_number

        return res

    async def _call_fallback_crawlers(
        self, task_input: CrawlerInput, classification: ScrapeClassification
    ) -> CrawlersResult | None:
        """指定站点无结果时, 按同一番号回退到通用站点列表重试."""
        sites = [site for site in (classification.fallback_sites or []) if site != classification.website]
        if not sites:
            return None
        # 回退必须按番号重新搜索: 指定站点的详情页 URL 不能交给其它站点解析
        if task_input.appoint_url:
            task_input.appoint_url = ""
        LogBuffer.log().write(f"ℹ️ {classification.website.value} 无结果，回退通用站点重新搜索")
        fallback = ScrapeClassification(classification.scraping_type, "fallback", sites=sites)
        if self.config.scrape_like == "speed":
            res = await self._call_speed_crawlers(task_input, fallback)
        else:
            res = await self._call_crawlers(task_input, fallback)
        if res is not None:
            # 回退成功: 指定站点的失败已被消化, 留在错误缓冲里会冒充本次刮削的失败原因
            LogBuffer.error().clear()
        return res

    async def _call_speed_crawlers(
        self, task_input: CrawlerInput, classification: ScrapeClassification
    ) -> CrawlersResult | None:
        """
        速度优先：按影片类型的网站顺序逐站尝试，首个返回数据的网站直接作为最终结果。
        """
        failed_info: list[str] = []
        for website in list(classification.sites or []):
            title_language, org_language = self._get_specific_crawler_language(website)
            task_input.language = title_language
            task_input.org_language = org_language
            try:
                web_data = await self._call_crawler(task_input, website)
            except TimeoutError:
                failed_info.append(f"{website.value}(请求超时)")
                continue
            except Exception as e:
                failed_info.append(f"{website.value}(失败: {e})")
                continue

            if web_data.data is None:
                if e := web_data.debug_info.error:
                    failed_info.append(f"{website.value}(失败: {e})")
                else:
                    failed_info.append(f"{website.value}(返回空数据)")
                continue

            res = self._convert_specific_crawler_result(
                web_data.data, website, title_language, web_data.debug_info.execution_time
            )
            if failed_info:
                res.field_log = "\n    ⚡ 速度优先跳过: " + " -> ".join(failed_info)
            return res

        if failed_info:
            LogBuffer.error().write("速度优先所有来源均无结果: " + " -> ".join(failed_info))
        return None

    async def _crawl(self, task_input: CrawlTask, website: Website | None) -> CrawlersResult | None:  # 从JSON返回元数据
        appoint_number = task_input.appoint_number
        destroyed = task_input.destroyed
        file_number = task_input.number
        leak = task_input.leak
        mosaic = task_input.mosaic
        wuma = task_input.wuma
        youma = task_input.youma

        # ================================================网站规则添加开始================================================

        if website is None:  # 从全部网站刮削
            classification = classify_scrape_task(task_input, self.config)
            if classification.mosaic:
                task_input.mosaic = classification.mosaic
                mosaic = classification.mosaic
            if classification.website:
                res = await self._call_specific_crawler(task_input, classification.website)
                if res is None:
                    res = await self._call_fallback_crawlers(task_input, classification)
            elif self.config.scrape_like == "speed":
                res = await self._call_speed_crawlers(task_input, classification)
            else:
                res = await self._call_crawlers(task_input, classification)
        else:
            classification = classify_scrape_task(task_input, self.config, use_fixed_type=False)
            res = await self._call_specific_crawler(task_input, website)

        # ================================================网站请求结束================================================
        # ======================================超时或未找到返回

        if res is None:
            return None

        # 番号默认沿用文件名识别的结果: 日系番号在文件名里就是权威值, 站点返回的规范化
        # 结果容易在大小写、分隔符上与已有文件库不一致; 只有声明 prefer_site_number 的
        # 站点(目前是欧美站)才用站点番号覆盖, 否则站点番号会被丢弃, 命名模板渲染出原文件名
        number = file_number
        if appoint_number:
            number = appoint_number
        elif await self._use_site_number(res):
            number = res.number
        res.number = number  # 此处设置
        apply_scrape_classification(res, classification)

        # 从res获取mosaic
        res.mosaic = normalize_mosaic(res.mosaic)
        if is_plain_uncensored_mosaic(res.mosaic):
            wuma = True

        # 马赛克
        if leak:
            res.mosaic = "无码流出"
        elif destroyed:
            res.mosaic = "无码破解"
        elif wuma:
            res.mosaic = "无码"
        elif youma:
            res.mosaic = "有码"
        elif mosaic:
            res.mosaic = normalize_mosaic(mosaic)
        if not res.mosaic:
            if is_uncensored(number):
                res.mosaic = "无码"
            else:
                res.mosaic = "有码"
        res.mosaic = normalize_mosaic(res.mosaic)

        # 原标题，用于amazon搜索
        res.originaltitle_amazon = res.originaltitle
        if res.actor_amazon:
            for each in res.actor_amazon:  # 去除演员名，避免搜索不到
                try:
                    end_actor = re.compile(rf" {each}$")
                    res.originaltitle_amazon = re.sub(end_actor, "", res.originaltitle_amazon)
                except Exception:
                    pass
        res.amazon_raw_director = res.director
        res.amazon_raw_studio = res.studio
        res.amazon_raw_publisher = res.publisher

        # VR 时下载小封面
        if "VR" in number:
            res.image_download = True

        return res

    def _get_site(self, task_input: CrawlTask, file_mode: FileMode):
        # 获取刮削网站
        website_name = None
        if file_mode == FileMode.Single:  # 刮削单文件（工具页面）
            website_name = Flags.website_name
        elif file_mode == FileMode.Again:  # 重新刮削
            website_temp = task_input.website_name
            if website_temp:
                website_name = website_temp
        elif self.config.scrape_like == "single":
            website_name = self.config.website_single

        return website_name

    async def run(self, task_input: CrawlTask, file_mode: FileMode) -> CrawlersResult | None:
        site = self._get_site(task_input, file_mode)
        if site is not None:
            site = Website(site)
        res = await self._crawl(task_input, site)
        if res is None:
            return None
        return _deal_res(res)
