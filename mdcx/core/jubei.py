"""jubei.jp 检索辅助（只使用搜索结果接口，不抓详情页）。

jubei.jp 提供日文标题/番号/JAN 的模糊检索，并直接返回 Amazon ASIN：
    GET https://jubei.jp/search_result?ci=5&b=0&k=<keyword>&si=5&p=1

只把它当作「ASIN 候选来源」：真正的标题、演员、条码、封面仍由 Amazon 详情页校验，
复用现有 Amazon 候选判定流程，避免把 jubei 的搜索结果排名当成可信证据。

jubei.jp 需要日本线路访问。不可用时会进入全局冷却，期间直接回退 Amazon 原搜索。
"""

import asyncio
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass
from html import unescape

from ..config.manager import manager
from ..models.log_buffer import LogBuffer

JUBEI_SEARCH_RESULT_URL = "https://jubei.jp/search_result"
JUBEI_TIMEOUT_SECONDS = 10.0
JUBEI_COOLDOWN_SECONDS = 300.0
# 接口本身响应很快；并发刮削时按最小间隔错开请求，避免瞬时突发触发站点限流。
JUBEI_REQUEST_INTERVAL_SECONDS = 0.35

# 状态用 threading.Lock 保护，不依赖事件循环：测试/脚本会多次 asyncio.run，
# 事件循环绑定型 asyncio.Lock 会有跨循环报错的风险。
_state_lock = threading.Lock()
_unavailable_until: float = 0.0
_next_request_at: float = 0.0


@dataclass(frozen=True)
class JubeiSearchItem:
    asin: str
    title: str
    media: str
    actors: str
    release: str


def reset_jubei_state() -> None:
    """测试用：重置可用性冷却与请求节流状态。"""
    global _unavailable_until, _next_request_at
    with _state_lock:
        _unavailable_until = 0.0
        _next_request_at = 0.0


def is_jubei_available() -> bool:
    with _state_lock:
        return time.monotonic() >= _unavailable_until


def _mark_jubei_unavailable(reason: str) -> None:
    global _unavailable_until
    now = time.monotonic()
    with _state_lock:
        first_time = now >= _unavailable_until
        _unavailable_until = now + JUBEI_COOLDOWN_SECONDS
    if first_time:
        reason_text = re.sub(r"\s+", " ", str(reason or "请求失败")).strip()[:160]
        LogBuffer.log().write(f"\n ⚠️ Jubei 辅助搜索不可用（需日本节点），已回退 Amazon 直接搜索：{reason_text}")


async def _wait_request_turn() -> bool:
    """预约一个请求时间槽；排队期间若站点进入冷却则尽快放弃等待。

    返回 True 表示可以继续发请求，False 表示冷却中。
    """
    global _next_request_at
    with _state_lock:
        now = time.monotonic()
        if now < _unavailable_until:
            return False
        scheduled_at = max(now, _next_request_at)
        _next_request_at = scheduled_at + JUBEI_REQUEST_INTERVAL_SECONDS
    while True:
        remaining = scheduled_at - time.monotonic()
        if remaining <= 0:
            break
        await asyncio.sleep(min(remaining, 0.25))
        if not is_jubei_available():
            return False
    return is_jubei_available()


def _parse_jubei_search_result(html_content: str) -> tuple[int | None, list[JubeiSearchItem]]:
    count_match = re.search(r"検索結果 …\s*([\d,]+)件", html_content)
    count = int(count_match.group(1).replace(",", "")) if count_match else None
    items: list[JubeiSearchItem] = []
    for block in re.findall(r'<div class="item-row14">.*?</div><!-- \.item-row14 -->', html_content, re.S):
        asin_match = re.search(r'href="https://jubei\.jp/dt/([^/"]+)/"', block)
        title_match = re.search(r'<h3><a class="title"[^>]*>([^<]*)</a></h3>', block)
        if not asin_match or not title_match:
            continue
        title = unescape(title_match.group(1)).strip()
        rest = block[title_match.end() :]
        media_match = re.search(r"</h3>\s*([^<\n]+)", block)
        actor_match = re.search(r"出演:\s*([^<]+)", rest)
        date_match = re.search(r"\((\d{4}-\d{2}-\d{2})\)", rest)
        items.append(
            JubeiSearchItem(
                asin=asin_match.group(1).strip().upper(),
                title=title,
                media=unescape(media_match.group(1)).strip() if media_match else "",
                actors=unescape(actor_match.group(1)).strip() if actor_match else "",
                release=date_match.group(1) if date_match else "",
            )
        )
    return count, items


async def search_jubei(keyword: str) -> list[JubeiSearchItem] | None:
    """按关键词查询 jubei，返回候选列表；命中 0 条返回 []，不可用/失败返回 None。"""
    keyword = re.sub(r"\s+", " ", keyword or "").strip()
    if not keyword or not is_jubei_available():
        return None
    params = {
        "ci": 5,
        "b": 0,
        "k": keyword,
        "t": "",
        "a": "",
        "art": "",
        "act": "",
        "br": "",
        "min": "",
        "max": "",
        "per": "",
        "si": 5,
        "stnew": "",
        "p": 1,
    }
    url = f"{JUBEI_SEARCH_RESULT_URL}?{urllib.parse.urlencode(params)}"
    # 等待时隙；排队期间可能已有其他任务触发冷却，此时直接回退。
    if not await _wait_request_turn():
        return None
    try:
        async with manager.acquire_computed() as computed:
            resp, error = await computed.async_client.request(
                "GET",
                url,
                headers={"Accept-Language": "ja,en;q=0.8,zh-CN;q=0.6"},
                timeout=JUBEI_TIMEOUT_SECONDS,
                retry_count=1,
                enable_cf_bypass=False,
            )
        if resp is None:
            _mark_jubei_unavailable(error)
            return None
        resp.encoding = "utf-8"
        html_content = resp.text or ""
    except Exception as exc:
        _mark_jubei_unavailable(f"{type(exc).__name__}: {exc}")
        return None
    if "検索結果" not in html_content and "item-row14" not in html_content:
        _mark_jubei_unavailable("返回页面异常或被拦截")
        return None
    _, items = _parse_jubei_search_result(html_content)
    return items


def longest_jubei_segment(keyword: str) -> str:
    """从标题中取最长有效片段，绕开遮罩符号/标点导致的整句检索失败。"""
    keyword = re.sub(r"\s+", " ", keyword or "").strip()
    segments = [seg for seg in re.split(r"[\s!！?？●○◯〇◎◉◆◇■□△▲▽▼※＊*…\.・、。,，]+", keyword) if len(seg) >= 5]
    if not segments:
        return ""
    longest = max(segments, key=len).strip()
    return "" if longest == keyword else longest
