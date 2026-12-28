#!/usr/bin/env python3
import json
import re
from typing import override

from lxml import etree

from ..config.enums import FieldRule, Website
from ..config.manager import manager
from ..models.log_style import ICON_WARN
from ..signals import signal
from .base import BaseCrawler, Context, CralwerException, CrawlerData


def getTitle(html):  # 获取标题
    result = html.xpath('//div[@data-section="userInfo"]//h3/span/../text()')
    result = " ".join(result).strip() if result else ""
    return result


def getPageTitle(html):  # 获取页面标题
    result = html.xpath("string(//title)")
    result = re.sub(r"\s+", " ", result).strip()
    return result


def isNotFoundPage(html):  # 判断是否为无结果页
    page_title = getPageTitle(html)
    if "お探しの商品が見つかりませんでした" in page_title:
        return True
    if html.xpath('//div[contains(@class, "items_notfound_header")]'):
        return True
    result = html.xpath('string(//div[contains(@class, "items_notfound_header")])')
    result = re.sub(r"\s+", " ", result).strip()
    return "お探しの商品が見つかりませんでした" in result


def isDetailPage(html):  # 判断是否成功进入详情页
    return bool(
        html.xpath('//section[contains(@class, "items_article_wrapper")]')
        and html.xpath('//div[@data-section="userInfo"]')
    )


def getCover(html):  # 获取封面
    extrafanart = html.xpath('//ul[@class="items_article_SampleImagesArea"]/li/a/@href')
    if extrafanart:
        extrafanart = [f"https:{x}" for x in extrafanart]
        result = extrafanart[0]
    else:
        result = ""
    return result, extrafanart


def getCoverSmall(html):  # 获取小图
    result = html.xpath('//div[@class="items_article_MainitemThumb"]/span/img/@src')
    result = "https:" + result[0] if result else ""
    return result


def getRelease(html):
    result = html.xpath('//div[@class="items_article_Releasedate"]/p/text()')
    if not result:
        result = html.xpath('//div[contains(@class, "items_article_softDevice")]/p/text()')
    result = re.findall(r"\d+/\d+/\d+", str(result))
    result = result[0].replace("/", "-") if result else ""
    return result


def getStudio(html):  # 使用卖家作为厂家
    result = html.xpath('//div[@class="items_article_headerInfo"]/ul/li[last()]/a/text()')
    result = result[0].strip() if result else ""
    return result


def getTag(html):  # 获取标签
    result = html.xpath('//a[@class="tag tagTag"]/text()')
    result = str(result).strip(" ['']").replace("', '", ",")
    return result


def getOutline(html):  # 获取简介
    result = html.xpath(
        '//section[contains(@class, "items_article_Contents")]//text()[not(ancestor::script) and not(ancestor::iframe)]'
    )
    result = [re.sub(r"\s+", " ", x).strip() for x in result if x and x.strip()]
    result = [
        x
        for x in result
        if x
        not in {
            "商品説明",
            "商品说明",
            "商品說明",
            "Product description",
            "Description",
            "もっとみる",
            "See more",
            "查看更多",
            "查看更多內容",
        }
    ]
    outline = "\n".join(dict.fromkeys(result)).strip()
    if not outline:
        return ""
    if outline.startswith(("FC2-PPV-", "FC2 PPV ", "FC2-")):
        return ""
    if any(x in outline for x in ("本作品はFC2", "18歳未満", "出演承諾書類", "年齢確認書類")):
        return ""
    return outline


def parseRuntimeClock(text: str) -> str:
    """把 FC2 时长写法转成分钟数.

    FC2 页面里两段式是 `分:秒`（如 57:03），三段式是 `时:分:秒`（如 01:02:03），
    秒数满 30 进位，与其它站点的时长解析保持一致.
    """
    match = re.fullmatch(r"(\d{1,3}):(\d{2})(?::(\d{2}))?", str(text or "").strip())
    if not match:
        return ""
    first, second, third = match.groups()
    if third is None:
        minutes = int(first) + (1 if int(second) >= 30 else 0)
    else:
        minutes = int(first) * 60 + int(second) + (1 if int(third) >= 30 else 0)
    return str(minutes) if minutes > 0 else ""


def getRuntime(html):  # 获取时长（分钟）
    result = html.xpath('string(//p[@class="items_article_info"])').strip()
    return parseRuntimeClock(result)


def getScore(html):  # 获取评分
    result = html.xpath('//script[@type="application/ld+json"]/text()')
    for each in result:
        each = each.strip()
        if not each:
            continue
        try:
            data = json.loads(each)
        except Exception:
            continue
        if isinstance(data, dict):
            data_list = [data]
        elif isinstance(data, list):
            data_list = data
        else:
            continue
        for item in data_list:
            if not isinstance(item, dict):
                continue
            aggregate_rating = item.get("aggregateRating")
            if not isinstance(aggregate_rating, dict):
                continue
            score = aggregate_rating.get("ratingValue")
            if score not in [None, ""]:
                return str(score)
    return ""


async def getSampleInfo(client, number) -> tuple[str, str]:
    """FC2 sample 接口: 返回 (带时效参数的预告片直链, 官方海报图)."""
    # FC2 sample 接口返回的是带 mid 参数的临时直链，适合立即下载，不适合长期固化。
    # 注意 path 上的 mid 参数不能丢，否则直链会返回 403。
    req_url = f"https://adult.contents.fc2.com/api/v2/videos/{number}/sample"
    response, error = await client.get_text(req_url)
    if response is None:
        return "", ""
    try:
        data = json.loads(response)
    except Exception:
        return "", ""
    trailer_url = data.get("path")
    poster_url = data.get("poster_image_path")
    if not isinstance(trailer_url, str) or not trailer_url.startswith("http"):
        trailer_url = ""
    if not isinstance(poster_url, str) or not poster_url.startswith("http"):
        poster_url = ""
    return trailer_url, poster_url


async def getTrailer(client, number):  # 获取预告片
    trailer_url, _ = await getSampleInfo(client, number)
    return trailer_url


WAYBACK_AVAILABLE_URL = "https://archive.org/wayback/available?url=adult.contents.fc2.com/article/{number}/"
WAYBACK_SNAPSHOT_URL = "https://web.archive.org/web/{timestamp}id_/https://adult.contents.fc2.com/article/{number}/"
WAYBACK_BAD_TITLE_PARTS = (
    "お探しの商品",
    "Unable to find Product",
    "429 Too Many Requests",
    "Just a moment",
    "请稍候",
    "ログイン",
    "登录 fc2",
    "登入 fc2",
    "log in",
    "免费主页",
    "無料ホームページ",
    "访问分析",
    "アクセス解析",
    "服务器租赁",
    "レンタルサーバー",
    "fc2コンテンツマーケット",
    "attention required",
)
# 老版详情页正文一定出现的结构标记, 用于拒绝登录页/错误页
WAYBACK_ARTICLE_MARKERS = (
    "販売日",
    "再生時間",
    "サンプル",
    "商品説明",
    "おすすめ",
    "items_article",
    "fc2-ppv",
    "fc2ppv",
)


async def getWaybackHtml(client, number: str) -> tuple[str, str, str]:
    """官方详情页已改为登录墙时, 用 Wayback 快照兜底.

    archive.org 在部分代理节点上会 429/503, 所以显式不使用代理; 失败则静默回退到其它来源.
    """
    avail_url = WAYBACK_AVAILABLE_URL.format(number=number)
    response, error = await client.get_text(avail_url, use_proxy=False, retry_count=1)
    if response is None:
        return "", "", f"Wayback 可用性查询失败: {error}"
    try:
        closest = json.loads(response).get("archived_snapshots", {}).get("closest") or {}
    except Exception:
        return "", "", "Wayback 可用性结果解析失败"
    timestamp = closest.get("timestamp") if closest.get("available") else None
    if not timestamp:
        return "", "", "Wayback 无可用快照"
    snapshot_url = WAYBACK_SNAPSHOT_URL.format(timestamp=timestamp, number=number)
    html, error = await client.get_text(
        snapshot_url,
        use_proxy=False,
        retry_count=1,
        headers={"Accept-Language": "ja-JP,ja;q=0.9"},
    )
    if html is None:
        return "", snapshot_url, f"Wayback 快照请求失败: {error}"
    return html, snapshot_url, ""


def getWaybackTitle(html, number: str) -> str:
    """老版 FC2 页面标题: '... 完整标题 FC2-PPV-613124' 或更早的裸标题."""
    title = getPageTitle(html)
    if not title:
        return ""
    lowered = title.casefold()
    if any(part.casefold() in lowered for part in WAYBACK_BAD_TITLE_PARTS):
        return ""
    # 只认真正包含该番号的详情页, 避免把官方登录页/错误页当成老版内容
    raw = etree.tostring(html, encoding="unicode", method="html")
    raw_lower = raw.casefold()
    if number not in raw or not any(marker.casefold() in raw_lower for marker in WAYBACK_ARTICLE_MARKERS):
        return ""
    title = re.sub(
        rf"\s*[-|｜]?\s*FC2[-_ ]?PPV[-_ ]?{re.escape(number)}\s*$",
        "",
        title,
        flags=re.I,
    ).strip()
    if not title or title.upper() == "FC2":
        return ""
    return title


def getWaybackRuntime(html) -> str:
    """老版页面的 再生時間 兜底解析, 支持 分:秒 与 时:分:秒 两种写法."""
    runtime = getRuntime(html)
    if runtime:
        return runtime
    text = html.xpath("string(//body)")
    match = re.search(r"再生時間\s*[:：]?\s*(\d{1,3}:\d{2}(?::\d{2})?)", text or "")
    if not match:
        return ""
    return parseRuntimeClock(match.group(1))


def getMosaic(tag, title):  # 获取马赛克
    result = "无码" if "無修正" in tag or "無修正" in title else "有码"
    return result


def normalize_fc2_number(number: str) -> str:
    return number.upper().replace("FC2PPV", "").replace("FC2-PPV-", "").replace("FC2-", "").replace("-", "").strip()


def split_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


class Fc2Crawler(BaseCrawler):
    @classmethod
    @override
    def site(cls) -> Website:
        return Website.FC2

    @classmethod
    @override
    def base_url_(cls) -> str:
        return "https://adult.contents.fc2.com"

    @override
    async def _run(self, ctx: Context):
        number = normalize_fc2_number(ctx.input.number)
        real_url = ctx.input.appoint_url or f"{self.base_url}/article/{number}/"
        ctx.debug(f"番号地址: {real_url}")
        ctx.debug_info.detail_urls = [real_url]

        html_content, error = await self.async_client.get_text(real_url)
        if html_content is None:
            raise CralwerException(f"网络请求错误: {error}")
        html_info = etree.fromstring(html_content, etree.HTMLParser())

        # 官方详情页现在会 302 到 fc2.com 登录页; 用 Wayback 快照兜底(不改全局代理)
        wayback_error = ""
        if not ctx.input.appoint_url and not isDetailPage(html_info) and not isNotFoundPage(html_info):
            wayback_html, wayback_url, wayback_error = await getWaybackHtml(self.async_client, number)
            if wayback_html:
                try:
                    snapshot_info = etree.fromstring(wayback_html, etree.HTMLParser())
                except Exception:
                    snapshot_info = None
                if snapshot_info is not None and (
                    isDetailPage(snapshot_info) or getWaybackTitle(snapshot_info, number)
                ):
                    html_info = snapshot_info
                    if wayback_url and wayback_url not in ctx.debug_info.detail_urls:
                        ctx.debug_info.detail_urls.append(wayback_url)
                    ctx.debug(f"官方详情页不可用, 使用 Wayback 快照: {wayback_url}")
                elif not wayback_error:
                    wayback_error = "Wayback 快照不是有效的详情页"

        if isNotFoundPage(html_info):
            raise CralwerException("搜索结果: 未匹配到番号！")
        is_detail = isDetailPage(html_info)
        wayback_title = "" if is_detail else getWaybackTitle(html_info, number)
        if not is_detail and not wayback_title:
            reason = "数据获取失败: 未进入影片详情页！"
            if wayback_error:
                reason += f"（Wayback: {wayback_error}）"
            raise CralwerException(reason)

        title = getTitle(html_info) if is_detail else wayback_title
        if not title:
            raise CralwerException("数据获取失败: 未获取到title！")

        cover_url, extrafanart = getCover(html_info) if is_detail else ("", [])
        trailer, sample_poster = await getSampleInfo(self.async_client, number)
        if "http" not in cover_url and sample_poster:
            cover_url = sample_poster
        if "http" not in cover_url:
            raise CralwerException("数据获取失败: 未获取到cover！")

        tag = getTag(html_info) if is_detail else ""
        release = getRelease(html_info) if is_detail else ""
        runtime = getRuntime(html_info) if is_detail else getWaybackRuntime(html_info)
        outline = getOutline(html_info) if is_detail else ""
        ctx.debug("预告片: 已获取到带时效参数的临时链接" if trailer else "预告片: 未获取到临时下载链接")
        if trailer:
            signal.show_log_text(f" {ICON_WARN} FC2 预告片链接带时效参数，仅适合立即下载，不建议长期复用远程链接")

        studio = getStudio(html_info) if is_detail else ""
        actor = studio if FieldRule.FC2_SELLER in manager.config.fields_rule else ""
        tag = tag.replace("無修正,", "").replace("無修正", "").strip(",")
        data = CrawlerData(
            number="FC2-" + str(number),
            title=title,
            originaltitle=title,
            actors=split_csv(actor),
            outline=outline,
            originalplot=outline,
            tags=split_csv(tag),
            release=release,
            year=release[:4],
            runtime=runtime,
            score=getScore(html_info),
            series="FC2系列",
            directors=[],
            studio=studio,
            publisher=studio,
            thumb=cover_url,
            poster=getCoverSmall(html_info) if is_detail else "",
            extrafanart=extrafanart,
            trailer=trailer,
            image_download=False,
            mosaic=getMosaic(tag, title),
            external_id=real_url,
            wanted="",
        )
        result = data.to_result()
        result.source = self.site().value
        ctx.debug("数据获取成功！")
        return result

    @override
    async def _generate_search_url(self, ctx: Context) -> list[str] | str | None:
        return None

    @override
    async def _parse_search_page(self, ctx: Context, html, search_url: str) -> list[str] | str | None:
        return None

    @override
    async def _parse_detail_page(self, ctx: Context, html, detail_url: str) -> CrawlerData | None:
        return None
