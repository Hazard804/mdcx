from pathlib import Path
from types import SimpleNamespace

import pytest

from mdcx.config.manager import manager
from mdcx.core.file_crawler import classify_scrape_task
from mdcx.number import get_file_number
from mdcx.utils.western import (
    clean_western_name,
    normalize_match_text,
    normalize_site,
    parse_western_path,
    parse_western_stem,
)


@pytest.mark.parametrize(
    ("stem", "site_norm", "iso_date", "name"),
    [
        ("BrazzersExxtra.24.05.01.Scene.Title.XXX.1080p", "brazzersexxtra", "2024-05-01", "Scene Title"),
        ("Brazzers.Exxtra.2024.05.01.Scene.Title.1080p", "brazzersexxtra", "2024-05-01", "Scene Title"),
        ("EvilAngel_24_05_01_Title", "evilangel", "2024-05-01", "Title"),
        ("Site.2024-05-01-Title", "site", "2024-05-01", "Title"),
        ("Bex.24.05.01.Title", "brazzersexxtra", "2024-05-01", "Title"),
    ],
)
def test_parse_western_stem_handles_separators_and_abbreviations(stem, site_norm, iso_date, name):
    parsed = parse_western_stem(stem)
    assert parsed is not None
    assert parsed.site_norm == site_norm
    assert parsed.date == iso_date
    assert parsed.name == name


def test_parse_western_stem_recognizes_known_site_with_extra_prefix_noise():
    parsed = parse_western_stem("eporner.com - [2FUI8W8A0ZK] 2021.05.08 2160p")
    assert parsed is not None
    assert parsed.site_norm == "eporner"
    assert parsed.date == "2021-05-08"
    assert parse_western_path("D:/videos/eporner.com - [2FUI8W8A0ZK] 2021.05.08 2160p.mp4") is not None


@pytest.mark.parametrize(
    "stem",
    [
        "SSIS-001",
        "SSIS-001_2024_01_05",
        "hhd800.com@SSIS-001_24_05_01",
        "031426-001_2024_05_01",
        "FC2-PPV-1234567_2024_05_01",
        "2024.05.01.NoSiteHere",
    ],
)
def test_parse_western_stem_rejects_japanese_codes(stem):
    assert parse_western_stem(stem) is None


def test_parse_western_path_falls_back_to_parent_directory():
    parsed = parse_western_path("D:/videos/BrazzersExxtra.24.05.01.Some.Title/video.mp4")
    assert parsed is not None
    assert parsed.source == "父目录"
    assert parsed.site_norm == "brazzersexxtra"
    assert parsed.date == "2024-05-01"


def test_parse_western_path_does_not_use_parent_dir_for_japanese_basename():
    assert parse_western_path("D:/videos/BrazzersExxtra.24.05.01.Some.Title/SSIS-001.mp4") is None


def test_parse_without_date_requires_known_western_site():
    parsed = parse_western_path("D:/videos/Brazzers.Hot.Scene.XXX.1080p.mp4")
    assert parsed is not None
    assert parsed.site_norm == "brazzers"
    assert parsed.date == ""
    assert parsed.name == "Hot Scene"

    assert parse_western_path("D:/videos/Site.Name.XXX.2160p.mp4") is None


def test_clean_western_name_strips_quality_noise():
    assert clean_western_name("Scene.Title.XXX.2160p.60fps.WEB-DL.x265") == "Scene Title"
    assert clean_western_name("Scene.Title.1080p") == "Scene Title"
    assert clean_western_name("mary.kalisy.int") == "mary kalisy"
    assert clean_western_name("TS.Scene.Title.1080p.x264-GROUP") == "Scene Title"
    assert clean_western_name("Scene.Title.TS.4K.xpost") == "Scene Title TS"
    assert clean_western_name("") == ""


def test_parse_intimatepov_release_name():
    parsed = parse_western_path("D:/videos/intimatepov.26.11.06.mary.kalisy.int.mp4")
    assert parsed is not None
    assert parsed.site_norm == "intimatepov"
    assert parsed.date == "2026-11-06"
    assert parsed.name == "mary kalisy"


def test_parse_western_path_applies_configured_escape_strings():
    """用户配置的转义字符串要对欧美解析生效，否则采集站前缀会污染站点名."""
    path = "D:/videos/489155.com@intimatepov.26.11.06.mary.kalisy.int.mp4"
    parsed = parse_western_path(path, escape_strings=["489155.com@"])
    assert parsed is not None
    assert parsed.site_norm == "intimatepov"
    assert parsed.date == "2026-11-06"
    assert parsed.name == "mary kalisy"

    parsed_upper = parse_western_path(
        "D:/videos/489155.COM@intimatepov.26.11.06.mary.kalisy.int.mp4", escape_strings=["489155.com@"]
    )
    assert parsed_upper is not None
    assert parsed_upper.site_norm == "intimatepov"


def test_normalize_site_and_match_text():
    assert normalize_site("Bex.com") == "brazzersexxtra"
    assert normalize_site("Brazzers-Exxtra") == "brazzersexxtra"
    assert normalize_site("cza") == "czechamateurs"
    assert normalize_site("psp") == "pornstarspunishment"
    assert normalize_match_text("Belle Étoile") == "belle etoile"


@pytest.mark.parametrize(
    ("raw_number", "expected_number"),
    [
        ("D:/test/EvilAngel_24_05_01_Title.mp4", "Evilangel.24.05.01"),
        ("D:/test/Brazzers.Exxtra.2024.05.01.Scene.mp4", "Brazzersexxtra.24.05.01"),
        ("D:/test/Bex.24.05.01.Title.mp4", "Brazzersexxtra.24.05.01"),
        ("D:/test/Site.2024-05-01-Title.mp4", "Site.24.05.01"),
    ],
)
def test_get_file_number_supports_western_separators(raw_number, expected_number):
    assert get_file_number(raw_number, []) == expected_number


@pytest.mark.parametrize(
    ("raw_number", "expected_number"),
    [
        ("D:/test/SSIS-001.mp4", "SSIS-001"),
        ("D:/test/SSIS-001_2024_01_05.mp4", "SSIS-001"),
        ("D:/test/hhd800.com@SSIS-001_24_05_01.mp4", "SSIS-001"),
        ("D:/test/H4610-ori696.mp4", "H4610-ORI696"),
        ("D:/test/031426-001.mp4", "031426-001"),
    ],
)
def test_get_file_number_keeps_japanese_numbers_with_dates_in_name(raw_number, expected_number):
    """文件名里带日期或下划线时，日系番号不能被误识别成欧美番号."""
    assert get_file_number(raw_number, []) == expected_number


def test_nfo_title_prefix_strips_base_western_number():
    from mdcx.core.nfo import _strip_number_prefix, _western_number_base

    number = "EvilAngel.26.11.09.ChloeAmourDpThreesome"
    base = _western_number_base(number)
    assert base == "EvilAngel.26.11.09"
    title = _strip_number_prefix("[EvilAngel.26.11.09]Chloe Amour DP Threesome", number)
    title = _strip_number_prefix(title, base)
    assert title == "Chloe Amour DP Threesome"
    assert _western_number_base("ABC-123") == ""


@pytest.mark.parametrize(
    ("path", "expected_type"),
    [
        ("D:/videos/EvilAngel_24_05_01_Title.mp4", "oumei"),
        ("D:/videos/Brazzers.Exxtra.2024.05.01.Scene.mp4", "oumei"),
        ("D:/videos/Brazzers.Hot.Scene.XXX.1080p.mp4", "oumei"),
        ("D:/videos/BrazzersExxtra.24.05.01.Some.Title/video.mp4", "oumei"),
        ("D:/videos/SSIS-001.mp4", "youma"),
        ("D:/videos/SSIS-001_2024_01_05.mp4", "youma"),
        ("D:/videos/hhd800.com@SSIS-001_24_05_01.mp4", "youma"),
        ("D:/videos/H4610-ori696.mp4", "wuma"),
        ("D:/videos/031426-001.mp4", "wuma"),
        ("D:/videos/FC2-PPV-1234567.mp4", "fc2"),
    ],
)
def test_classify_scrape_task_keeps_japanese_types_intact(path, expected_type):
    number = get_file_number(path, [])
    task = SimpleNamespace(number=number, file_path=Path(path), short_number="", mosaic="")
    classification = classify_scrape_task(task, manager.config)
    assert classification.scraping_type.value == expected_type
