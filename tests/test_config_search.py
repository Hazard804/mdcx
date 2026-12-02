"""配置项搜索的回归测试.

搜索依赖两件事, 任何一件漏了都会静默退化:

- `FIELD_PAGES` 覆盖所有配置字段, 否则命中项显示不出「在哪一页」;
- `search_fields()` 的排序把最相关的放前面, 否则用户要先翻几条才看到目标。

新增配置字段时如果忘了登记页面, 这里会直接失败并指出字段名。
"""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6", reason="搜索面板依赖 PyQt6")

from mdcx.config.pages import FIELD_PAGES, HIDDEN_FIELDS, PAGE_TITLES  # noqa: E402
from mdcx.config.schema import iter_field_specs, search_fields  # noqa: E402


def _all_specs():
    return list(iter_field_specs(recursive=True))


def _page_of(spec) -> str:
    return FIELD_PAGES.get(spec.key) or FIELD_PAGES.get(spec.path.split(".")[0], "")


def test_every_field_has_a_page():
    """每个配置字段都要能定位到页面, 嵌套字段用顶层字段名回落."""
    missing = [spec.path for spec in _all_specs() if spec.key not in HIDDEN_FIELDS and not _page_of(spec)]
    assert not missing, f"以下字段没有登记所属页面: {missing}"


def test_page_names_are_known():
    """页面名必须来自 PAGE_TITLES, 否则跳转时找不到对应标签页."""
    unknown = {page for page in FIELD_PAGES.values() if page not in PAGE_TITLES}
    assert not unknown, f"未知页面名: {unknown}"


def test_settings_pages_match_tab_order():
    """配置页的 12 个标签页都要在 PAGE_TITLES 里, 顺序一致."""
    setting_pages = [page for page in PAGE_TITLES if page not in ("主界面", "工具页")]
    assert len(setting_pages) == 12
    assert setting_pages[0] == "刮削目录"
    assert setting_pages[-1] == "高级"


def test_search_returns_empty_for_blank_keyword():
    assert search_fields("") == []
    assert search_fields("   ") == []


def test_search_matches_title_and_keeps_related_first():
    """搜「代理」时标题以「代理」开头的应排在说明命中的前面."""
    hits = search_fields("代理")
    assert hits, "「代理」应当有命中"
    titles = [hit.spec.title for hit in hits]
    assert titles[0].startswith("代理")
    assert all(hit.page == "网络" for hit in hits)


def test_search_matches_field_name():
    """英文关键字也要能命中, 方便按配置项名查找."""
    hits = search_fields("use_proxy")
    assert hits and hits[0].spec.key == "use_proxy"


def test_search_covers_cookie_fields():
    """cookie 字段的标题是站点名, 靠说明文字命中."""
    hits = search_fields("cookie")
    keys = {hit.spec.key for hit in hits}
    assert {"javdb", "javbus", "fc2ppvdb", "avfan"} <= keys


def test_search_resolves_nested_field_page():
    """嵌套字段 (translate_config.*) 要回落到顶层字段的页面."""
    hits = search_fields("百度密钥")
    assert hits
    assert hits[0].spec.path == "translate_config.baidu_key"
    assert hits[0].page == "翻译"


def test_search_respects_limit():
    """结果数量受 limit 约束, 避免下拉列表过长."""
    assert len(search_fields("a", limit=5)) <= 5


def test_search_skips_hidden_fields():
    """内部字段不参与搜索."""
    for spec in _all_specs():
        if spec.key in HIDDEN_FIELDS:
            assert spec.title not in [hit.spec.title for hit in search_fields(spec.title)]
