from pathlib import Path

import pytest

import mdcx.core.web as core_web
from mdcx.config.enums import DownloadableFile, FixedScrapingType, Language, Website
from mdcx.config.manager import manager
from mdcx.config.models import Config, FieldConfig, FieldPriorityConfig
from mdcx.core.file_crawler import (
    FileScraper,
    ScrapeClassification,
    _deal_res,
    _is_suren_number,
    classify_existing_scrape_result,
    classify_scrape_task,
)
from mdcx.core.translate import AVWIKI_SCRAPING_TYPES, _should_query_avwiki_actor
from mdcx.gen.field_enums import CrawlerResultFields
from mdcx.manual import ManualConfig
from mdcx.models.enums import FileMode
from mdcx.models.log_buffer import LogBuffer
from mdcx.models.types import CrawlerDebugInfo, CrawlerInput, CrawlerResponse, CrawlerResult, CrawlersResult, CrawlTask


class _FakeCrawler:
    def __init__(self, data: CrawlerResult | None, error: Exception | None = None):
        self._data = data
        self._error = error

    async def run(self, task_input: CrawlerInput) -> CrawlerResponse:
        return CrawlerResponse(
            debug_info=CrawlerDebugInfo(execution_time=0.01, error=self._error),
            data=self._data,
        )


class _FakeCrawlerProvider:
    def __init__(self, website_data: dict[Website, CrawlerResult | tuple[CrawlerResult | None, Exception | None]]):
        self._website_crawlers = {}
        for site, data in website_data.items():
            if isinstance(data, tuple):
                self._website_crawlers[site] = _FakeCrawler(data[0], data[1])
            else:
                self._website_crawlers[site] = _FakeCrawler(data)

    async def get(self, site: Website):
        return self._website_crawlers[site]


class _RecordingCrawler:
    def __init__(self, site: Website, records: list[tuple[str, str]], should_raise: bool = False):
        self._site = site
        self._records = records
        self._should_raise = should_raise

    async def run(self, task_input: CrawlerInput) -> CrawlerResponse:
        self._records.append((self._site.value, task_input.number))
        if self._should_raise:
            raise RuntimeError("boom")

        data = CrawlerResult.empty()
        data.title = "ok"
        data.source = self._site.value
        data.external_id = f"{self._site.value}:id"
        return CrawlerResponse(
            debug_info=CrawlerDebugInfo(execution_time=0.01),
            data=data,
        )


class _RecordingCrawlerProvider:
    def __init__(self, crawlers: dict[Website, _RecordingCrawler]):
        self._website_crawlers = crawlers

    async def get(self, site: Website):
        return self._website_crawlers[site]


class _ResultRecordingCrawler:
    def __init__(
        self,
        site: Website,
        records: list[Website],
        data: CrawlerResult | None,
        error: Exception | None = None,
    ):
        self._site = site
        self._records = records
        self._data = data
        self._error = error

    async def run(self, task_input: CrawlerInput) -> CrawlerResponse:
        self._records.append(self._site)
        return CrawlerResponse(
            debug_info=CrawlerDebugInfo(execution_time=0.01, error=self._error),
            data=self._data,
        )


class _ResultRecordingCrawlerProvider:
    def __init__(self, crawlers: dict[Website, _ResultRecordingCrawler]):
        self._website_crawlers = crawlers

    async def get(self, site: Website):
        return self._website_crawlers[site]


class _FakeConfig:
    def get_field_config(self, field: CrawlerResultFields) -> FieldConfig:
        if field in (CrawlerResultFields.RUNTIME, CrawlerResultFields.RELEASE, CrawlerResultFields.YEAR):
            return FieldConfig(site_prority=[Website.AVBASE, Website.JAVDB])
        return FieldConfig(site_prority=[])


class _TypePriorityConfig(_FakeConfig):
    def get_type_field_config(
        self, scraping_type: FixedScrapingType, field: CrawlerResultFields
    ) -> FieldPriorityConfig:
        if scraping_type == FixedScrapingType.YOUMA and field == CrawlerResultFields.RUNTIME:
            return FieldPriorityConfig(site_prority=[Website.JAVDB, Website.AVBASE])
        return FieldPriorityConfig()


class _ImagePriorityConfig(_FakeConfig):
    scrape_like = "info"
    field_priority_try_all_images = True

    def get_field_config(self, field: CrawlerResultFields) -> FieldConfig:
        if field in (CrawlerResultFields.POSTER, CrawlerResultFields.THUMB):
            return FieldConfig(site_prority=[Website.AVBASE, Website.JAVDB])
        return FieldConfig(site_prority=[])

    def get_type_field_config(
        self, scraping_type: FixedScrapingType, field: CrawlerResultFields
    ) -> FieldPriorityConfig:
        if field in (CrawlerResultFields.POSTER, CrawlerResultFields.THUMB):
            return FieldPriorityConfig(site_prority=[Website.AVBASE, Website.JAVDB])
        return FieldPriorityConfig()


class _Fc2PosterPriorityConfig(_FakeConfig):
    scrape_like = "info"
    field_priority_try_all_images = True

    def get_field_config(self, field: CrawlerResultFields) -> FieldConfig:
        if field == CrawlerResultFields.TITLE:
            return FieldConfig(site_prority=[Website.FC2, Website.FC2HUB])
        if field == CrawlerResultFields.POSTER:
            return FieldConfig(site_prority=[Website.FC2HUB])
        if field == CrawlerResultFields.THUMB:
            return FieldConfig(site_prority=[Website.FC2HUB, Website.FC2])
        return FieldConfig(site_prority=[])

    def get_type_field_config(
        self, scraping_type: FixedScrapingType, field: CrawlerResultFields
    ) -> FieldPriorityConfig:
        if scraping_type == FixedScrapingType.FC2 and field == CrawlerResultFields.TITLE:
            return FieldPriorityConfig(site_prority=[Website.FC2, Website.FC2HUB])
        if scraping_type == FixedScrapingType.FC2 and field == CrawlerResultFields.POSTER:
            return FieldPriorityConfig(site_prority=[Website.FC2HUB])
        if scraping_type == FixedScrapingType.FC2 and field == CrawlerResultFields.THUMB:
            return FieldPriorityConfig(site_prority=[Website.FC2HUB, Website.FC2])
        return FieldPriorityConfig()


class _ClassificationConfig:
    fixed_scraping_type = FixedScrapingType.AUTO
    website_youma = {Website.DMM}
    website_wuma = {Website.JAVBUS}
    website_suren = {Website.MGSTAGE}
    website_fc2 = {Website.FC2}
    website_oumei = {Website.THEPORNDB}
    website_guochan = {Website.MDTV}


def _build_result(site: Website, runtime: str = "", release: str = "", year: str = "") -> CrawlerResult:
    result = CrawlerResult.empty()
    result.source = site.value
    result.external_id = f"{site.value}:id"
    result.title = f"{site.value} title"
    result.runtime = runtime
    result.release = release
    result.year = year
    return result


def _build_image_result(site: Website, poster: str = "", thumb: str = "", image_download: bool = True) -> CrawlerResult:
    result = _build_result(site)
    result.poster = poster
    result.thumb = thumb
    result.image_download = image_download
    return result


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0", True),
        ("00", True),
        ("0.0", True),
        ("0.00", True),
        ("55", False),
        ("", False),
    ],
)
def test_is_invalid_runtime(value: str, expected: bool):
    assert FileScraper._is_invalid_runtime(value) is expected


def test_deal_res_normalize_iso_release():
    result = CrawlersResult.empty()
    result.release = "2023-07-14T01:00:00Z"

    normalized = _deal_res(result)

    assert normalized.release == "2023-07-14"


@pytest.mark.parametrize(
    ("file_number", "short_number", "expected"),
    [
        ("259LUXU-1488", "LUXU-1488", True),
        ("435MFC-142", "MFC-142", True),
        ("SIRO-5533", "", True),
        ("SSIS-001", "", False),
        ("FC2-123456", "", False),
    ],
)
def test_is_suren_number_matches_current_scrape_branch(file_number: str, short_number: str, expected: bool):
    assert _is_suren_number(file_number, short_number) is expected


@pytest.mark.parametrize(
    ("number", "mosaic", "short_number", "expected_type", "expected_sites"),
    [
        ("259LUXU-1488", "", "LUXU-1488", FixedScrapingType.SUREN, {Website.MGSTAGE}),
        ("SIRO-5533", "", "", FixedScrapingType.SUREN, {Website.MGSTAGE}),
        ("FC2-123456", "", "", FixedScrapingType.FC2, {Website.FC2}),
        ("100225_100", "无码", "", FixedScrapingType.WUMA, {Website.JAVBUS}),
        ("100225_101", "無修正", "", FixedScrapingType.WUMA, {Website.JAVBUS}),
        ("ABF-131", "无码破解", "", FixedScrapingType.YOUMA, {Website.DMM}),
        ("ABF-132", "无码流出", "", FixedScrapingType.YOUMA, {Website.DMM}),
        ("ABF-133", "流出", "", FixedScrapingType.YOUMA, {Website.DMM}),
        ("ABF-134", "無碼破解", "", FixedScrapingType.YOUMA, {Website.DMM}),
        ("ABF-135", "無碼流出", "", FixedScrapingType.YOUMA, {Website.DMM}),
        ("ABF-136", "无码流出", "", FixedScrapingType.YOUMA, {Website.DMM}),
        ("HEYZO-3843", "", "", FixedScrapingType.WUMA, {Website.JAVBUS}),
        ("MD-1234", "", "", FixedScrapingType.GUOCHAN, {Website.MDTV}),
        ("DANDY-732", "", "", FixedScrapingType.YOUMA, {Website.DMM}),
        ("SSNI00321", "", "", FixedScrapingType.YOUMA, {Website.DMM}),
    ],
)
def test_classify_scrape_task_keeps_existing_type_branches(
    number: str,
    mosaic: str,
    short_number: str,
    expected_type: FixedScrapingType,
    expected_sites: set[Website],
):
    task = CrawlTask.empty()
    task.number = number
    task.mosaic = mosaic
    task.short_number = short_number

    classification = classify_scrape_task(task, _ClassificationConfig())

    assert classification.scraping_type == expected_type
    assert classification.scraping_type_source == "auto"
    assert classification.sites == expected_sites


@pytest.mark.parametrize(
    ("number", "file_path", "expected_website"),
    [
        ("KIN8-4188", "", Website.KIN8),
        ("MYWIFE-1500", "D:/test/mywife/MYWIFE-1500.mp4", Website.MYWIFE),
    ],
)
def test_classify_scrape_task_marks_youma_specific_crawlers(number: str, file_path: str, expected_website: Website):
    task = CrawlTask.empty()
    task.number = number
    if file_path:
        task.file_path = Path(file_path)

    classification = classify_scrape_task(task, _ClassificationConfig())

    assert classification.scraping_type == FixedScrapingType.YOUMA
    assert classification.website == expected_website


def test_classify_existing_scrape_result_uses_nfo_mosaic_without_substring_wuma_match():
    task = CrawlTask.empty()
    task.number = "ABF-131"

    result = CrawlersResult.empty()
    result.number = "ABF-131"
    result.mosaic = "无码破解"

    classification = classify_existing_scrape_result(task, result, _ClassificationConfig())

    assert classification.scraping_type == FixedScrapingType.YOUMA
    assert result.scraping_type == FixedScrapingType.YOUMA
    assert result.scraping_type_source == "auto"


def test_classify_scrape_task_fixed_type_overrides_auto_detection():
    class FixedSurenConfig(_ClassificationConfig):
        fixed_scraping_type = FixedScrapingType.SUREN

    task = CrawlTask.empty()
    task.number = "DANDY-732"

    classification = classify_scrape_task(task, FixedSurenConfig())

    assert classification.scraping_type == FixedScrapingType.SUREN
    assert classification.scraping_type_source == "fixed"
    assert classification.sites == {Website.MGSTAGE}


def test_avwiki_uses_unified_scraping_types():
    assert AVWIKI_SCRAPING_TYPES == {
        FixedScrapingType.YOUMA,
        FixedScrapingType.SUREN,
        FixedScrapingType.FC2,
    }


@pytest.mark.parametrize(
    ("website", "expected_language", "expected_org_language"),
    [
        (Website.AIRAV_CC, Language.ZH_CN, Language.ZH_CN),
        (Website.IQQTV, Language.ZH_CN, Language.ZH_CN),
        (Website.JAVLIBRARY, Language.ZH_CN, Language.ZH_CN),
        (Website.MDTV, Language.ZH_CN, Language.ZH_CN),
        (Website.DMM, Language.JP, Language.ZH_CN),
    ],
)
def test_specific_crawler_language_uses_website_enum_members(
    website: Website, expected_language: Language, expected_org_language: Language
):
    config = Config()
    config.set_field_language(CrawlerResultFields.TITLE, Language.ZH_CN)
    scraper = FileScraper(config, _FakeCrawlerProvider({}))

    assert scraper._get_specific_crawler_language(website) == (expected_language, expected_org_language)


@pytest.mark.parametrize(
    ("scraping_type", "actors", "expected"),
    [
        (FixedScrapingType.YOUMA, [], True),
        (FixedScrapingType.YOUMA, ["未知演员"], True),
        (FixedScrapingType.YOUMA, ["葵つかさ"], False),
        (FixedScrapingType.SUREN, ["素人"], True),
        (FixedScrapingType.FC2, ["販売者"], True),
        (FixedScrapingType.WUMA, [], False),
    ],
)
def test_avwiki_youma_only_queries_when_actor_unknown_or_empty(
    scraping_type: FixedScrapingType, actors: list[str], expected: bool
):
    result = CrawlersResult.empty()
    result.scraping_type = scraping_type
    result.actors = actors

    assert _should_query_avwiki_actor(result) is expected


@pytest.mark.asyncio
async def test_call_crawlers_runtime_skip_zero(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ManualConfig, "REDUCED_FIELDS", (CrawlerResultFields.RUNTIME,))

    provider = _FakeCrawlerProvider(
        {
            Website.AVBASE: _build_result(Website.AVBASE, "0"),
            Website.JAVDB: _build_result(Website.JAVDB, "55"),
        }
    )
    scraper = FileScraper(_FakeConfig(), provider)
    task_input = CrawlerInput.empty()
    task_input.number = "SCUTE-1354"

    result = await scraper._call_crawlers(task_input, {Website.AVBASE, Website.JAVDB})

    assert result is not None
    assert result.runtime == "55"
    assert result.field_sources[CrawlerResultFields.RUNTIME] == Website.JAVDB.value


@pytest.mark.asyncio
async def test_call_crawlers_release_skip_invalid_and_fill_year(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ManualConfig, "REDUCED_FIELDS", (CrawlerResultFields.RELEASE,))

    provider = _FakeCrawlerProvider(
        {
            Website.AVBASE: _build_result(Website.AVBASE, release="0000-00-00"),
            Website.JAVDB: _build_result(Website.JAVDB, release="2024-1-2"),
        }
    )
    scraper = FileScraper(_FakeConfig(), provider)
    task_input = CrawlerInput.empty()
    task_input.number = "SIRO-5533"

    result = await scraper._call_crawlers(task_input, {Website.AVBASE, Website.JAVDB})

    assert result is not None
    assert result.release == "2024-01-02"
    assert result.year == "2024"
    assert result.field_sources[CrawlerResultFields.RELEASE] == Website.JAVDB.value


@pytest.mark.asyncio
async def test_field_log_renders_field_source_table(monkeypatch: pytest.MonkeyPatch):
    """字段来源必须是「字段 → 站点」对照表, 而不是每个字段重复一遍优先级。

    历史实现按字段各输出一段, 19 个字段就重复 19 遍「优先级设置」和分隔线,
    用户很难一眼看出「哪个字段来自哪个站点」。
    """
    monkeypatch.setattr(ManualConfig, "REDUCED_FIELDS", (CrawlerResultFields.RUNTIME, CrawlerResultFields.RELEASE))

    provider = _FakeCrawlerProvider(
        {
            Website.AVBASE: _build_result(Website.AVBASE, runtime="0", release="2024-01-02"),
            Website.JAVDB: _build_result(Website.JAVDB, runtime="55", release="2024-03-04"),
        }
    )
    scraper = FileScraper(_FakeConfig(), provider)
    task_input = CrawlerInput.empty()
    task_input.number = "SCUTE-1354"

    result = await scraper._call_crawlers(task_input, {Website.AVBASE, Website.JAVDB})

    assert result is not None
    log = result.field_log
    # 中文字段名, 不出现英文键
    assert "时长" in log and "发行日期" in log
    # 每个字段只占一行, 行内带最终站点
    runtime_line = next(line for line in log.splitlines() if "时长" in line)
    assert Website.JAVDB.value in runtime_line
    release_line = next(line for line in log.splitlines() if "发行日期" in line)
    assert Website.AVBASE.value in release_line
    # 优先级说明不再按字段重复
    assert "优先级设置" not in log
    # 被舍弃的候选单独成段, 并说明原因
    assert "舍弃的候选" in log
    assert "时长无效" in log


@pytest.mark.asyncio
async def test_site_log_marks_failed_site(monkeypatch: pytest.MonkeyPatch):
    """站点行要带上耗时与成败, 用户才能判断是「站点慢」还是「站点挂了」。"""
    monkeypatch.setattr(ManualConfig, "REDUCED_FIELDS", (CrawlerResultFields.RUNTIME,))

    provider = _FakeCrawlerProvider(
        {
            Website.AVBASE: (None, TimeoutError("timeout")),
            Website.JAVDB: _build_result(Website.JAVDB, runtime="55"),
        }
    )
    scraper = FileScraper(_FakeConfig(), provider)
    task_input = CrawlerInput.empty()
    task_input.number = "SCUTE-1354"

    result = await scraper._call_crawlers(task_input, {Website.AVBASE, Website.JAVDB})

    assert result is not None
    assert "javdb" in result.site_log and "✅" in result.site_log
    assert "avbase" in result.site_log and "超时" in result.site_log


@pytest.mark.asyncio
async def test_call_crawlers_uses_type_field_priority(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ManualConfig, "REDUCED_FIELDS", (CrawlerResultFields.RUNTIME,))

    provider = _FakeCrawlerProvider(
        {
            Website.AVBASE: _build_result(Website.AVBASE, "120"),
            Website.JAVDB: _build_result(Website.JAVDB, "55"),
        }
    )
    scraper = FileScraper(_TypePriorityConfig(), provider)
    task_input = CrawlerInput.empty()
    task_input.number = "SCUTE-1354"

    result = await scraper._call_crawlers(
        task_input,
        classification=classify_scrape_task(task_input, Config(website_youma=[Website.AVBASE, Website.JAVDB])),
    )

    assert result is not None
    assert result.runtime == "55"
    assert result.field_sources[CrawlerResultFields.RUNTIME] == Website.JAVDB.value


@pytest.mark.asyncio
async def test_call_crawlers_legacy_site_list_uses_global_field_priority(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ManualConfig, "REDUCED_FIELDS", (CrawlerResultFields.RUNTIME,))

    provider = _FakeCrawlerProvider(
        {
            Website.AVBASE: _build_result(Website.AVBASE, "120"),
            Website.JAVDB: _build_result(Website.JAVDB, "55"),
        }
    )
    config = Config(website_youma=[Website.AVBASE, Website.JAVDB])
    config.set_field_sites(CrawlerResultFields.RUNTIME, [Website.JAVDB, Website.AVBASE])
    scraper = FileScraper(config, provider)
    task_input = CrawlerInput.empty()
    task_input.number = "SCUTE-1354"

    result = await scraper._call_crawlers(task_input, {Website.AVBASE, Website.JAVDB})

    assert result is not None
    assert result.runtime == "55"
    assert result.field_sources[CrawlerResultFields.RUNTIME] == Website.JAVDB.value


@pytest.mark.asyncio
async def test_call_crawlers_collects_all_image_candidates_when_enabled(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ManualConfig, "REDUCED_FIELDS", (CrawlerResultFields.POSTER, CrawlerResultFields.THUMB))

    provider = _FakeCrawlerProvider(
        {
            Website.AVBASE: _build_image_result(
                Website.AVBASE,
                poster="https://example.test/avbase-poster.jpg",
                thumb="https://example.test/avbase-thumb.jpg",
                image_download=False,
            ),
            Website.JAVDB: _build_image_result(
                Website.JAVDB,
                poster="https://example.test/javdb-poster.jpg",
                thumb="https://example.test/javdb-thumb.jpg",
                image_download=True,
            ),
        }
    )
    scraper = FileScraper(_ImagePriorityConfig(), provider)
    task_input = CrawlerInput.empty()
    task_input.number = "SCUTE-1354"

    result = await scraper._call_crawlers(
        task_input,
        classification=classify_scrape_task(task_input, Config(website_youma=[Website.AVBASE, Website.JAVDB])),
    )

    assert result is not None
    assert result.poster == "https://example.test/avbase-poster.jpg"
    assert result.poster_from == Website.AVBASE.value
    assert result.poster_list == [
        (Website.AVBASE.value, "https://example.test/avbase-poster.jpg", False),
        (Website.JAVDB.value, "https://example.test/javdb-poster.jpg", True),
    ]
    assert result.thumb_list == [
        (Website.AVBASE.value, "https://example.test/avbase-thumb.jpg"),
        (Website.JAVDB.value, "https://example.test/javdb-thumb.jpg"),
    ]


@pytest.mark.asyncio
async def test_call_crawlers_collects_poster_candidates_only_from_type_poster_priority(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(ManualConfig, "REDUCED_FIELDS", (CrawlerResultFields.TITLE, CrawlerResultFields.POSTER))

    provider = _FakeCrawlerProvider(
        {
            Website.FC2: _build_image_result(
                Website.FC2,
                poster="https://example.test/fc2-poster.jpg",
                image_download=False,
            ),
            Website.FC2HUB: _build_image_result(
                Website.FC2HUB,
                poster="https://example.test/fc2hub-poster.jpg",
                image_download=True,
            ),
        }
    )
    scraper = FileScraper(_Fc2PosterPriorityConfig(), provider)
    task_input = CrawlerInput.empty()
    task_input.number = "FC2-1234567"

    result = await scraper._call_crawlers(
        task_input,
        classification=classify_scrape_task(task_input, Config(website_fc2=[Website.FC2, Website.FC2HUB])),
    )

    assert result is not None
    assert result.title == "fc2 title"
    assert result.poster == "https://example.test/fc2hub-poster.jpg"
    assert result.poster_from == Website.FC2HUB.value
    assert result.poster_list == [
        (Website.FC2HUB.value, "https://example.test/fc2hub-poster.jpg", True),
    ]


@pytest.mark.asyncio
async def test_call_crawlers_collects_extrafanart_candidates_from_requested_sites(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(ManualConfig, "REDUCED_FIELDS", (CrawlerResultFields.TITLE, CrawlerResultFields.EXTRAFANART))

    class _ExtrafanartPriorityConfig(_FakeConfig):
        def get_field_config(self, field: CrawlerResultFields) -> FieldConfig:
            if field == CrawlerResultFields.EXTRAFANART:
                return FieldConfig(site_prority=[Website.AVBASE, Website.JAVDB, Website.FC2HUB])
            return FieldConfig(site_prority=[Website.AVBASE])

    avbase = _build_result(Website.AVBASE)
    javdb = _build_result(Website.JAVDB)
    javdb.extrafanart = ["https://example.test/javdb-1.jpg", "https://example.test/javdb-2.jpg"]

    provider = _FakeCrawlerProvider({Website.AVBASE: avbase, Website.JAVDB: javdb})
    scraper = FileScraper(_ExtrafanartPriorityConfig(), provider)
    task_input = CrawlerInput.empty()
    task_input.number = "ABF-131"

    result = await scraper._call_crawlers(
        task_input,
        classification=ScrapeClassification(
            FixedScrapingType.YOUMA,
            "auto",
            sites=[Website.AVBASE, Website.JAVDB, Website.FC2HUB],
        ),
    )

    assert result is not None
    assert result.extrafanart_from == Website.JAVDB.value
    # avbase 已请求但无剧照，javdb 为当前来源；fc2hub 从未请求过，不进入候选
    assert result.extrafanart_list == [
        (Website.AVBASE.value, []),
        (Website.JAVDB.value, ["https://example.test/javdb-1.jpg", "https://example.test/javdb-2.jpg"]),
    ]


@pytest.mark.asyncio
async def test_iter_extra_fanart_candidates_skips_consulted_sites_and_clears_appoint_url():
    class _Config:
        def get_field_config(self, field: CrawlerResultFields) -> FieldConfig:
            return FieldConfig(site_prority=[Website.AVBASE, Website.JAVDB, Website.JAV321])

    class _Provider:
        def __init__(self, crawlers):
            self._crawlers = crawlers

        async def get(self, site: Website):
            return self._crawlers[site]

    class _Crawler:
        def __init__(self, site: Website, extrafanart: list[str], records: list[str]):
            self._site = site
            self._extrafanart = extrafanart
            self._records = records

        async def run(self, task_input: CrawlerInput) -> CrawlerResponse:
            self._records.append(self._site.value)
            assert task_input.appoint_url == ""
            data = _build_result(self._site)
            data.extrafanart = self._extrafanart
            return CrawlerResponse(debug_info=CrawlerDebugInfo(execution_time=0.01), data=data)

    records: list[str] = []
    provider = _Provider(
        {
            Website.AVBASE: _Crawler(Website.AVBASE, ["https://example.test/avbase-1.jpg"], records),
            Website.JAVDB: _Crawler(Website.JAVDB, [], records),
            Website.JAV321: _Crawler(Website.JAV321, ["https://example.test/jav321-1.jpg"], records),
        }
    )
    scraper = FileScraper(_Config(), provider)
    task_input = CrawlTask.empty()
    task_input.number = "ABF-131"
    task_input.appoint_url = "https://javbus.com/ABF-131"

    groups = [
        group
        async for group in scraper.iter_extra_fanart_candidates(
            task_input,
            ScrapeClassification(
                FixedScrapingType.YOUMA,
                "auto",
                sites=[Website.AVBASE, Website.JAVDB, Website.JAV321],
            ),
            {Website.AVBASE.value},
        )
    ]

    # 已咨询过的 avbase 不再请求；javdb 无剧照；jav321 命中
    assert records == [Website.JAVDB.value, Website.JAV321.value]
    assert groups == [(Website.JAV321.value, ["https://example.test/jav321-1.jpg"])]
    assert task_input.appoint_url == ""


@pytest.mark.asyncio
async def test_extrafanart_fallback_crawls_remaining_sites_until_one_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """首站字段齐全时只爬 1 站；剧照全失败后按优先级逐个补爬，成功即停"""
    monkeypatch.setattr(ManualConfig, "REDUCED_FIELDS", (CrawlerResultFields.TITLE, CrawlerResultFields.EXTRAFANART))

    class _Config:
        def get_field_config(self, field: CrawlerResultFields) -> FieldConfig:
            if field == CrawlerResultFields.EXTRAFANART:
                return FieldConfig(site_prority=[Website.DMM, Website.JAVDB, Website.JAV321])
            return FieldConfig(site_prority=[Website.DMM])

    class _Provider:
        def __init__(self, crawlers):
            self._crawlers = crawlers

        async def get(self, site: Website):
            return self._crawlers[site]

    class _Crawler:
        def __init__(self, site: Website, extrafanart: list[str], records: list[str]):
            self._site = site
            self._extrafanart = extrafanart
            self._records = records

        async def run(self, task_input: CrawlerInput) -> CrawlerResponse:
            self._records.append(self._site.value)
            data = CrawlerResult.empty()
            data.source = self._site.value
            data.external_id = f"{self._site.value}:id"
            data.title = f"{self._site.value} title"
            data.extrafanart = self._extrafanart
            return CrawlerResponse(debug_info=CrawlerDebugInfo(execution_time=0.01), data=data)

    records: list[str] = []
    provider = _Provider(
        {
            Website.DMM: _Crawler(Website.DMM, ["https://dmm.test/1.jpg", "https://dmm.test/2.jpg"], records),
            Website.JAVDB: _Crawler(Website.JAVDB, ["https://javdb.test/1.jpg"], records),
            Website.JAV321: _Crawler(Website.JAV321, ["https://jav321.test/1.jpg"], records),
        }
    )
    scraper = FileScraper(_Config(), provider)
    task_input = CrawlTask.empty()
    task_input.number = "ABF-131"
    classification = ScrapeClassification(
        FixedScrapingType.YOUMA, "auto", sites=[Website.DMM, Website.JAVDB, Website.JAV321]
    )

    res = await scraper._call_crawlers(task_input, classification)

    assert res is not None
    # 首站 dmm 已满足全部字段，后面两个站点根本没被爬
    assert records == [Website.DMM.value]
    assert res.extrafanart_list == [
        (Website.DMM.value, ["https://dmm.test/1.jpg", "https://dmm.test/2.jpg"]),
    ]

    async def fake_download_extrafanart_task(task):
        if "javdb.test" not in task[0]:
            return False
        task[1].write_bytes(b"new")
        return True

    monkeypatch.setattr(manager.config, "download_files", [DownloadableFile.EXTRAFANART])
    monkeypatch.setattr(manager.config, "keep_files", [])
    monkeypatch.setattr(core_web, "download_extrafanart_task", fake_download_extrafanart_task)

    result = await core_web.extrafanart_download(
        res.extrafanart,
        res.extrafanart_from,
        tmp_path,
        candidate_groups=res.extrafanart_list,
        fallback_groups=scraper.iter_extra_fanart_candidates(task_input, classification, {Website.DMM.value}),
    )

    assert result is True
    # 逐个补爬：javdb 试成功，jav321 不再爬
    assert records == [Website.DMM.value, Website.JAVDB.value]
    assert sorted(path.name for path in (tmp_path / "extrafanart").iterdir()) == ["fanart1.jpg"]


@pytest.mark.asyncio
async def test_speed_mode_uses_first_successful_type_site_without_field_merge():
    records: list[Website] = []
    provider = _ResultRecordingCrawlerProvider(
        {
            Website.AVBASE: _ResultRecordingCrawler(
                Website.AVBASE, records, _build_result(Website.AVBASE, runtime="120")
            ),
            Website.JAVDB: _ResultRecordingCrawler(Website.JAVDB, records, _build_result(Website.JAVDB, runtime="55")),
        }
    )
    config = Config(scrape_like="speed", website_youma=[Website.AVBASE, Website.JAVDB])
    config.set_field_sites(CrawlerResultFields.RUNTIME, [Website.JAVDB, Website.AVBASE])
    scraper = FileScraper(config, provider)
    task_input = CrawlTask.empty()
    task_input.number = "SCUTE-1354"

    result = await scraper.run(task_input, FileMode.Default)

    assert result is not None
    assert result.runtime == "120"
    assert result.field_sources[CrawlerResultFields.TITLE] == Website.AVBASE.value
    assert records == [Website.AVBASE]


@pytest.mark.asyncio
async def test_speed_mode_falls_back_to_next_site_after_empty_result():
    records: list[Website] = []
    provider = _ResultRecordingCrawlerProvider(
        {
            Website.AVBASE: _ResultRecordingCrawler(Website.AVBASE, records, None),
            Website.JAVDB: _ResultRecordingCrawler(Website.JAVDB, records, _build_result(Website.JAVDB, runtime="55")),
        }
    )
    config = Config(scrape_like="speed", website_youma=[Website.AVBASE, Website.JAVDB])
    scraper = FileScraper(config, provider)
    task_input = CrawlTask.empty()
    task_input.number = "SCUTE-1354"

    result = await scraper.run(task_input, FileMode.Default)

    assert result is not None
    assert result.runtime == "55"
    assert result.field_sources[CrawlerResultFields.TITLE] == Website.JAVDB.value
    assert records == [Website.AVBASE, Website.JAVDB]


@pytest.mark.asyncio
async def test_call_crawler_restore_number_for_mgstage():
    records: list[tuple[str, str]] = []
    provider = _RecordingCrawlerProvider(
        {
            Website.DMM: _RecordingCrawler(Website.DMM, records),
            Website.MGSTAGE: _RecordingCrawler(Website.MGSTAGE, records),
        }
    )
    scraper = FileScraper(_FakeConfig(), provider)
    task_input = CrawlerInput.empty()
    task_input.number = "200GANA-3327"
    task_input.short_number = "GANA-3327"

    await scraper._call_crawler(task_input, Website.DMM)
    assert task_input.number == "200GANA-3327"

    await scraper._call_crawler(task_input, Website.MGSTAGE)
    assert task_input.number == "200GANA-3327"

    assert records == [
        (Website.DMM.value, "GANA-3327"),
        (Website.MGSTAGE.value, "200GANA-3327"),
    ]


@pytest.mark.asyncio
async def test_call_crawler_restore_number_when_exception():
    records: list[tuple[str, str]] = []
    provider = _RecordingCrawlerProvider(
        {
            Website.DMM: _RecordingCrawler(Website.DMM, records, should_raise=True),
        }
    )
    scraper = FileScraper(_FakeConfig(), provider)
    task_input = CrawlerInput.empty()
    task_input.number = "200GANA-3327"
    task_input.short_number = "GANA-3327"

    with pytest.raises(RuntimeError, match="boom"):
        await scraper._call_crawler(task_input, Website.DMM)

    assert task_input.number == "200GANA-3327"
    assert records == [(Website.DMM.value, "GANA-3327")]


@pytest.mark.asyncio
async def test_call_specific_crawler_writes_debug_error_to_log_buffer():
    LogBuffer.error().clear()
    provider = _FakeCrawlerProvider({Website.THEPORNDB: (None, RuntimeError("请添加 API Token 后刮削！"))})
    scraper = FileScraper(_FakeConfig(), provider)
    task_input = CrawlerInput.empty()
    task_input.number = "Nurumassage.26.02.23"

    result = await scraper._call_specific_crawler(task_input, Website.THEPORNDB)

    assert result is None
    assert "请添加 API Token 后刮削！" in LogBuffer.error().get()
    LogBuffer.error().clear()


class _ScorePriorityConfig(_FakeConfig):
    def get_field_config(self, field: CrawlerResultFields) -> FieldConfig:
        if field == CrawlerResultFields.SCORE:
            return FieldConfig(site_prority=[Website.JAVRATE])
        return FieldConfig(site_prority=[])


@pytest.mark.asyncio
async def test_call_crawlers_writes_score_from_site(monkeypatch: pytest.MonkeyPatch):
    """回归: 评分空值曾是 "0.0" 而非 "", 导致合并时被判为非空, 任何站点的评分都写不进来."""
    monkeypatch.setattr(ManualConfig, "REDUCED_FIELDS", (CrawlerResultFields.SCORE,))

    site_result = _build_result(Website.JAVRATE)
    site_result.score = "3.85"
    provider = _FakeCrawlerProvider({Website.JAVRATE: site_result})
    scraper = FileScraper(_ScorePriorityConfig(), provider)
    task_input = CrawlerInput.empty()
    task_input.number = "SONE-535"

    result = await scraper._call_crawlers(task_input, {Website.JAVRATE})

    assert result is not None
    assert result.score == "3.85"
    assert result.field_sources[CrawlerResultFields.SCORE] == Website.JAVRATE.value


def test_empty_result_score_defaults_to_blank():
    """空结果的评分必须是空字符串, 否则无法作为"未取到"的判断依据."""
    assert CrawlerResult.empty().score == ""
    assert CrawlersResult.empty().score == ""


class _MywifeFallbackConfig(_FakeConfig):
    scrape_like = "info"
    fixed_scraping_type = FixedScrapingType.AUTO
    website_youma = [Website.MYWIFE, Website.JAVDB]
    website_wuma = []
    website_suren = []
    website_fc2 = []
    website_oumei = []
    website_guochan = []

    def get_field_config(self, field: CrawlerResultFields) -> FieldConfig:
        return FieldConfig(site_prority=[Website.JAVDB])


def _mywife_task() -> CrawlTask:
    task_input = CrawlTask.empty()
    task_input.number = "MYWIFE-279"
    task_input.short_number = "MYWIFE-279"
    task_input.file_path = Path("/media/mywife/MYWIFE-279-LTX.mkv")
    return task_input


def test_mywife_classification_binds_fallback_sites():
    """舞ワイフ官网只覆盖在架作品, 分类时必须同时给出可回退的通用有码站点。"""
    classification = classify_scrape_task(_mywife_task(), _MywifeFallbackConfig())

    assert classification.website == Website.MYWIFE
    assert Website.JAVDB in (classification.fallback_sites or [])


@pytest.mark.asyncio
async def test_fallback_crawlers_retry_general_sites(monkeypatch: pytest.MonkeyPatch):
    """固定站点失败后要按番号重新搜索, 且不能把指定详情页 URL 带给其它站点。"""
    monkeypatch.setattr(ManualConfig, "REDUCED_FIELDS", (CrawlerResultFields.TITLE,))
    provider = _FakeCrawlerProvider({Website.JAVDB: _build_result(Website.JAVDB)})
    scraper = FileScraper(_MywifeFallbackConfig(), provider)
    task_input = _mywife_task()
    task_input.appoint_url = "https://mywife.cc/teigaku/model/no/279"
    LogBuffer.error().write("舞ワイフ官网无该番号")

    classification = ScrapeClassification(
        FixedScrapingType.YOUMA,
        "auto",
        website=Website.MYWIFE,
        fallback_sites=[Website.MYWIFE, Website.JAVDB],
    )
    result = await scraper._call_fallback_crawlers(task_input, classification)

    assert result is not None
    assert result.title == "javdb title"
    # 回退前必须清掉上一个站点的详情页地址, 否则通用站会去解析舞ワイフ的页面
    assert task_input.appoint_url == ""
    # 指定站点的失败已被回退消化, 不能留在错误缓冲里冒充本次刮削的失败原因
    assert LogBuffer.error().get() == ""
