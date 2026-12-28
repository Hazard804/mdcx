"""R18.dev 刮削器.

数据源: https://r18.dev 的 JSON 接口 (javinizer 默认启用的 R18.dev 源, 移植到 MDCx).
接口: GET https://r18.dev/videos/vod/movies/detail/-/dvd_id={number}/json
返回英文字段: title / actresses / categories / maker / label / series / director /
release_date / runtime_minutes / images.jacket_image / sample.high.
"""

from typing import Any, override
from urllib.parse import quote

from ..config.enums import Website
from .base import BaseCrawler, Context, CralwerException, CrawlerData

BASE_URL = "https://r18.dev"
DETAIL_PATH = "/videos/vod/movies/detail/-/dvd_id={number}/json"
# r18.dev 前面有 Cloudflare: 带浏览器指纹但 TLS 非浏览器的请求会被 403, 用朴素 UA 反而正常
API_HEADERS = {
    "User-Agent": "python-httpx/0.28.1",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}


def _text(value: Any) -> str:
    """把接口里的 str / {name: ...} / None 统一转成去空白字符串."""
    if isinstance(value, dict):
        value = value.get("name")
    if value is None:
        return ""
    return str(value).strip()


def _names(items: Any) -> list[str]:
    """把 [{name: ...}, ...] 转成去重后的字符串列表."""
    if not isinstance(items, list):
        return []
    names = [_text(item) for item in items]
    return list(dict.fromkeys(name for name in names if name))


class R18devCrawler(BaseCrawler):
    @classmethod
    @override
    def site(cls) -> Website:
        return Website.R18DEV

    @classmethod
    @override
    def base_url_(cls) -> str:
        return BASE_URL

    @override
    async def _run(self, ctx: Context):
        number = ctx.input.number.strip()
        if not number:
            raise CralwerException("番号为空")

        api_url = f"{self.base_url}{DETAIL_PATH.format(number=quote(number, safe=''))}"
        ctx.debug(f"API URL: {api_url}")
        ctx.debug_info.search_urls = [api_url]
        ctx.debug_info.detail_urls = [api_url]

        payload, error = await self.async_client.get_json(api_url, headers=API_HEADERS)
        if payload is None:
            raise CralwerException(f"API 请求失败: {error}")
        if not isinstance(payload, dict) or not payload.get("title"):
            ctx.debug(f"API 返回空内容: {payload!r}")
            raise CralwerException("API 返回空内容")

        images = payload.get("images") if isinstance(payload.get("images"), dict) else {}
        jacket = images.get("jacket_image") if isinstance(images.get("jacket_image"), dict) else {}
        cover = ""
        for key in ("large", "large2"):
            cover = _text(jacket.get(key))
            if cover.startswith("http"):
                break
        if not cover.startswith("http"):
            cover = ""

        sample = payload.get("sample") if isinstance(payload.get("sample"), dict) else {}
        trailer = _text(sample.get("high")) or _text(sample.get("low"))
        if not trailer.startswith("http"):
            trailer = ""

        title = _text(payload.get("title"))
        release = _text(payload.get("release_date"))
        runtime = _text(payload.get("runtime_minutes"))
        series = _text(payload.get("series"))
        maker = _text(payload.get("maker"))
        label = _text(payload.get("label"))
        director = _text(payload.get("director"))
        actors = _names(payload.get("actresses"))
        tags = _names(payload.get("categories"))

        data = CrawlerData(
            number=number,
            title=title,
            originaltitle=title,
            outline="",
            originalplot="",
            actors=actors,
            all_actors=actors,
            directors=[director] if director else [],
            tags=tags,
            release=release,
            year=release[:4] if release else "",
            runtime=runtime,
            series=series,
            studio=maker,
            publisher=label or maker,
            thumb=cover,
            poster="",
            extrafanart=[],
            trailer=trailer,
            score="",
            wanted="",
            external_id=api_url,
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
