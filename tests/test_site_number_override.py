"""站点番号覆盖策略的回归测试.

欧美内容(#130)没有固定番号体系, 文件名识别出的「番号」往往就是整串文件名, 站点返回的
`系列.日期` 编号才是可用于命名的标识. 此前 `_crawl` 无条件用文件名番号覆盖爬虫结果,
导致 TPDB 刮削成功后命名模板渲染出的仍是原文件名.
"""

import asyncio
from pathlib import Path

from mdcx.config.enums import Website
from mdcx.config.manager import manager
from mdcx.core.file_crawler import FileScraper
from mdcx.models.types import CrawlerDebugInfo, CrawlerInput, CrawlerResponse, CrawlerResult, CrawlTask


class _FakeCrawler:
    def __init__(self, data: CrawlerResult, prefer_site_number: bool):
        self._data = data
        self._prefer_site_number = prefer_site_number

    async def run(self, task_input: CrawlerInput) -> CrawlerResponse:
        return CrawlerResponse(data=self._data, debug_info=CrawlerDebugInfo())

    def prefer_site_number(self) -> bool:
        return self._prefer_site_number


class _FakeCrawlerProvider:
    def __init__(self, crawler: _FakeCrawler):
        self._crawler = crawler

    async def get(self, site: Website):
        return self._crawler

    async def close(self) -> None:
        return None


class _FlakyCrawlerProvider:
    """首次取实例正常(刮削可用), 二次取实例抛异常(模拟实例回收/未注册)."""

    def __init__(self, crawler: _FakeCrawler):
        self._crawler = crawler
        self._calls = 0

    async def get(self, site: Website):
        self._calls += 1
        if self._calls > 1:
            raise RuntimeError("crawler unavailable")
        return self._crawler

    async def close(self) -> None:
        return None


def _crawler_result(number: str) -> CrawlerResult:
    result = CrawlerResult.empty()
    result.number = number
    result.title = "Some Weird Title"
    result.mosaic = "无码"
    return result


def _crawl_task(number: str, appoint_number: str = "") -> CrawlTask:
    task = CrawlTask.empty()
    task.number = number
    task.appoint_number = appoint_number
    task.file_path = Path("D:/movies/Some.Weird.Name.2024.mp4")
    return task


def _run_crawl(result: CrawlerResult, prefer_site_number: bool, task: CrawlTask) -> str:
    scraper = FileScraper(manager.config, _FakeCrawlerProvider(_FakeCrawler(result, prefer_site_number)))
    crawled = asyncio.run(scraper._crawl(task, Website.THEPORNDB))
    assert crawled is not None
    return crawled.number


def test_site_number_overrides_fallback_filename():
    """声明了站点番号优先的爬虫(TPDB)应覆盖文件名兜底出来的番号."""
    number = _run_crawl(_crawler_result("BrazzersExxtra.24.12.05"), True, _crawl_task("Some.Weird.Name.2024"))
    assert number == "BrazzersExxtra.24.12.05"


def test_auto_flow_uses_site_number_and_keeps_base_number():
    """自动分类聚合路径同样要把站点番号带入结果，并保留基础番号供标题模板展示."""
    result = _crawler_result("EvilAngel.26.11.09.ChloeAmourDpThreesome")
    result.base_number = "EvilAngel.26.11.09"
    task = _crawl_task("Evilangel.26.11.09")
    task.file_path = Path("D:/movies/EVILANGEL.26.11.09.CHLOE.AMOUR.4K.mp4")
    task.mosaic = ""
    scraper = FileScraper(manager.config, _FakeCrawlerProvider(_FakeCrawler(result, True)))
    crawled = asyncio.run(scraper._crawl(task, None))
    assert crawled is not None
    assert crawled.number == "EvilAngel.26.11.09.ChloeAmourDpThreesome"
    assert crawled.base_number == "EvilAngel.26.11.09"


def test_site_number_ignored_for_regular_crawlers():
    """默认爬虫仍以文件名识别出的番号为权威值, 避免番号漂移."""
    number = _run_crawl(_crawler_result("ABC-123"), False, _crawl_task("ABC-123"))
    assert number == "ABC-123"


def test_appoint_number_wins_over_site_number():
    """手动指定番号时仍然以指定值为准."""
    number = _run_crawl(_crawler_result("BrazzersExxtra.24.12.05"), True, _crawl_task("Some.Weird.Name", "ABC-123"))
    assert number == "ABC-123"


def test_empty_site_number_keeps_file_number():
    """站点没有给出番号时保持原行为."""
    number = _run_crawl(_crawler_result(""), True, _crawl_task("Some.Weird.Name.2024"))
    assert number == "Some.Weird.Name.2024"


def test_provider_failure_falls_back_to_file_number():
    """判断开关本身出错时不能影响刮削结果, 退回文件名番号."""
    provider = _FlakyCrawlerProvider(_FakeCrawler(_crawler_result("BrazzersExxtra.24.12.05"), True))
    scraper = FileScraper(manager.config, provider)
    crawled = asyncio.run(scraper._crawl(_crawl_task("Some.Weird.Name.2024"), Website.THEPORNDB))
    assert crawled is not None
    assert crawled.number == "Some.Weird.Name.2024"
