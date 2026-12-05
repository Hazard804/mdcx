"""Wikimedia 限流与 UA 约定测试。

数值依据官方文档：
- https://wikitech.wikimedia.org/wiki/Robot_policy
  Action API 未认证：并发 1、速率 < 5 req/s；缓存接口：并发 3、速率 < 5 req/s；
  全站：总并发 < 10、平均速率 < 20 req/s。
- https://www.mediawiki.org/wiki/API:Etiquette
  串行请求、可识别 UA、gzip、429 按 Retry-After 退避。
"""

import pytest

from mdcx.tools import wiki
from mdcx.web_async import (
    _WIKIMEDIA_THROTTLE_PROFILES,
    AsyncWebClient,
    AsyncWebLimiters,
)


def test_wikimedia_family_rate_stays_below_official_ceiling():
    limiters = AsyncWebLimiters()

    wikidata = limiters.get("www.wikidata.org")
    wikipedia = limiters.get("ja.m.wikipedia.org")

    assert wikidata.max_rate == pytest.approx(AsyncWebLimiters.HOST_RATE_FAMILIES["wikidata.org"])
    assert wikipedia.max_rate == pytest.approx(AsyncWebLimiters.HOST_RATE_FAMILIES["wikipedia.org"])
    # 官方对两类接口都给 < 5 req/s，这里必须留出余量
    assert wikidata.max_rate < 5
    assert wikipedia.max_rate < 5


def test_wikimedia_language_subdomains_share_one_limiter():
    """ja/zh/en 属于同一个站点，各开一档等于把配额乘以语言数。"""
    limiters = AsyncWebLimiters()

    assert limiters.get("ja.m.wikipedia.org") is limiters.get("zh.m.wikipedia.org")
    assert limiters.get("ja.wikipedia.org") is limiters.get("ja.m.wikipedia.org")
    # 与维基数据是不同站点/接口，各占一份配额
    assert limiters.get("www.wikidata.org") is not limiters.get("ja.m.wikipedia.org")


def test_wikimedia_family_key_matches_only_wikimedia_hosts():
    assert AsyncWebLimiters.family_key("ja.m.wikipedia.org") == "wikipedia.org"
    assert AsyncWebLimiters.family_key("zh.wikipedia.org") == "wikipedia.org"
    assert AsyncWebLimiters.family_key("www.wikidata.org") == "wikidata.org"
    assert AsyncWebLimiters.family_key("commons.wikimedia.org") == "wikimedia.org"
    assert AsyncWebLimiters.family_key("notwikipedia.org") == ""
    assert AsyncWebLimiters.family_key("api.themoviedb.org") == ""


def test_wikimedia_throttle_profiles_follow_official_limits():
    wikidata = _WIKIMEDIA_THROTTLE_PROFILES["wikidata.org"]
    wikipedia = _WIKIMEDIA_THROTTLE_PROFILES["wikipedia.org"]

    # Action API 未认证并发 1；页面缓存接口官方给到 3，这里取 2 留余量
    assert wikidata["max_concurrency"] == 1
    assert 1 <= wikipedia["max_concurrency"] <= 3
    # 全站总并发 < 10
    assert wikidata["max_concurrency"] + wikipedia["max_concurrency"] < 10
    for profile in (wikidata, wikipedia):
        # max_wait 必须大于 cooldown_max，否则冷却期间任务会被判超时直接放弃
        assert profile["max_wait"] > profile["cooldown_max"]
        assert profile["throttle_retries"] >= 1
        # 429 按 IP 计数，重建连接池/换指纹无效
        assert profile["reset_on_ratelimit"] is False


def test_wikimedia_throttle_is_shared_across_language_subdomains():
    client = AsyncWebClient(timeout=10)

    ja_throttle = client._resolve_host_throttle("ja.m.wikipedia.org")
    zh_throttle = client._resolve_host_throttle("zh.m.wikipedia.org")

    assert ja_throttle is not None
    assert ja_throttle is zh_throttle
    assert client._resolve_host_throttle("www.wikidata.org") is not ja_throttle


def test_unrelated_host_has_no_family_throttle():
    client = AsyncWebClient(timeout=10)

    assert client._resolve_host_throttle("www.example.com") is None
    # 精确配置仍然优先于站点族
    assert client._resolve_host_throttle("api.theporndb.net") is client.host_throttles["api.theporndb.net"]


def test_wikimedia_headers_identify_client_and_request_gzip():
    """UA 政策要求可识别客户端(含联系方式)，原文要求默认 gzip。"""
    headers = wiki._wikimedia_headers({"User-Agent": "Mozilla/5.0 Chrome/131.0", "Referer": "https://x/"})

    assert headers["User-Agent"] == wiki.WIKIMEDIA_USER_AGENT
    assert headers["User-Agent"].startswith("MDCx/")
    assert "github.com" in headers["User-Agent"]
    assert headers["Accept-Encoding"] == "gzip"
    # 其它调用方请求头保留，不影响站点侧细节
    assert headers["Referer"] == "https://x/"
