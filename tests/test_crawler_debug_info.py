from mdcx.models.types import CrawlerDebugInfo


def test_debug_info_url_lists_are_appendable_by_default():
    """#100: 各爬虫会在不同分支直接 append URL，默认值必须是可追加的空列表。"""
    info = CrawlerDebugInfo()

    info.search_urls.append("https://example.com/search?q=ABC-123")
    info.detail_urls.append("https://example.com/movies/1")

    assert info.search_urls == ["https://example.com/search?q=ABC-123"]
    assert info.detail_urls == ["https://example.com/movies/1"]


def test_debug_info_url_lists_are_not_shared_between_instances():
    """默认值不能是同一个可变对象，否则不同爬虫会互相污染调试信息。"""
    first = CrawlerDebugInfo()
    second = CrawlerDebugInfo()

    first.search_urls.append("https://example.com/1")

    assert second.search_urls == []
    assert second.detail_urls == []
