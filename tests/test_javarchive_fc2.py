import pytest

from mdcx.crawlers.javarchive import (
    JavarchiveCrawler,
    clean_title,
    match_number,
    parse_runtime,
    split_info_line,
)


@pytest.mark.parametrize(
    ("title", "number"),
    [
        ("FC2 PPV 1511472 【豪華割引】【無修正】", "FC2-1511472"),
        ("FC2PPV 2526023 佐々波綾", "FC2-2526023"),
        ("FC2-PPV-1344765 vol.2", "FC2-1344765"),
        ("FC2-1511472 木O日O", "FC2-1511472"),
        ("FC2-PPV-1511472 木O日O", "FC2-1511472"),
    ],
)
def test_fc2_number_matches_common_title_forms(title: str, number: str):
    assert match_number(title, number)


def test_fc2_search_uses_digits_only():
    assert JavarchiveCrawler._search_keyword("FC2-1511472") == "1511472"
    assert JavarchiveCrawler._search_keyword("FC2-PPV-1511472") == "1511472"
    assert JavarchiveCrawler._search_keyword("FC2 PPV 1511472") == "1511472"
    assert JavarchiveCrawler._search_keyword("IPX-123") == "IPX-123"


def test_clean_title_strips_fc2_prefix_and_duplicate_number():
    assert clean_title("FC2 PPV 1572008 1572008 小西悠无码流出02", "FC2-1572008") == "小西悠无码流出02"
    assert clean_title("1572008 小西悠无码流出02", "FC2-1572008") == "小西悠无码流出02"


def test_split_info_line_keeps_time_value_intact():
    assert split_info_line("再生時間 01:02") == ("再生時間", "01:02")
    assert split_info_line("販売日 2020/09/23") == ("販売日", "2020/09/23")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("57:03", "57"),
        ("57:45", "58"),
        ("85:29", "85"),
        ("01:02", "1"),
        ("01:02:30", "63"),
        ("01:02:03", "62"),
    ],
)
def test_parse_fc2_runtime_treats_two_part_clock_as_minutes_seconds(value: str, expected: str):
    assert parse_runtime(value) == expected
