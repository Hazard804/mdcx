"""主机级限流闸门的行为测试。

覆盖 ThePornDB 这类「配额型」限流：窗口按分钟计，普通的指数退避（2~11s）
等不到配额恢复，必须依赖站点返回的 Retry-After 与主机级共享冷却。
"""

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest

from mdcx.web_async import _HOST_THROTTLE_PROFILES, AsyncWebClient, AsyncWebLimiters, _HostThrottle


class _FakeResponse:
    def __init__(self, headers: dict[str, str] | None = None):
        self.headers = headers or {}


def _new_throttle(**kwargs) -> _HostThrottle:
    params = {"max_concurrency": 1, "cooldown_base": 5.0, "cooldown_max": 10.0, "max_wait": 200.0}
    params.update(kwargs)
    return _HostThrottle(**params)


def test_theporndb_rate_limit_is_lower_than_default():
    rate = AsyncWebLimiters.HOST_RATE_OVERRIDES["api.theporndb.net"]
    assert rate == 1.5
    assert rate < AsyncWebLimiters.DEFAULT_RATE


def test_theporndb_throttle_profile_waits_long_enough():
    profile = _HOST_THROTTLE_PROFILES["api.theporndb.net"]
    # max_wait 小于 cooldown_max 时，冷却期间的任务会在 acquire 阶段被判超时直接放弃，
    # 刮削场景下「跳过」等于失败，因此这里必须留出足够等待时间
    assert profile["max_wait"] > profile["cooldown_max"]
    assert profile["throttle_retries"] >= 1


def test_theporndb_does_not_reset_connections_on_ratelimit():
    """ThePornDB 的限流按 IP 计数，换指纹/重建连接无效，配置上必须关掉。"""
    assert _HOST_THROTTLE_PROFILES["api.theporndb.net"]["reset_on_ratelimit"] is False
    assert _new_throttle().reset_on_ratelimit is True
    assert _new_throttle(reset_on_ratelimit=False).reset_on_ratelimit is False


def test_other_throttled_hosts_keep_connection_reset():
    """未显式声明的站点沿用原行为，避免影响 DMM 等连接层保护。"""
    for host in ("www.dmm.co.jp", "www.dmm.com"):
        assert _HOST_THROTTLE_PROFILES[host].get("reset_on_ratelimit", True) is True


def test_parse_retry_after_seconds():
    assert AsyncWebClient._parse_retry_after(_FakeResponse({"retry-after": "42"})) == 42.0


def test_parse_retry_after_http_date():
    raw = format_datetime(datetime.now(UTC) + timedelta(seconds=60), usegmt=True)
    parsed = AsyncWebClient._parse_retry_after(_FakeResponse({"retry-after": raw}))
    assert parsed is not None
    assert 55 <= parsed <= 61


def test_parse_retry_after_missing_or_invalid():
    assert AsyncWebClient._parse_retry_after(_FakeResponse({})) is None
    assert AsyncWebClient._parse_retry_after(_FakeResponse({"retry-after": "soon"})) is None
    assert AsyncWebClient._parse_retry_after(_FakeResponse({"retry-after": ""})) is None


@pytest.mark.asyncio
async def test_register_throttled_respects_retry_after_beyond_cooldown_max():
    throttle = _new_throttle()
    cooldown = await throttle.register_throttled(retry_after=120.0)
    # 站点明确给出的等待时间不应被本地 cooldown_max 截断，否则会提前放行再次撞限流
    assert cooldown == pytest.approx(120.0, abs=1.0)


@pytest.mark.asyncio
async def test_register_throttled_keeps_longest_cooldown_in_same_burst():
    throttle = _new_throttle(cooldown_base=30.0, cooldown_max=120.0)
    first = await throttle.register_throttled()
    second = await throttle.register_throttled(retry_after=90.0)
    assert second > first


@pytest.mark.asyncio
async def test_register_success_drops_penalty_after_cooldown():
    throttle = _new_throttle()
    await throttle.register_throttled()
    throttle._cooldown_until = 0.0  # 模拟冷却已结束
    await throttle.register_success()
    assert throttle._penalty_level == 0


def test_throttle_retries_default_and_override():
    assert _new_throttle().throttle_retries == 1
    assert _new_throttle(throttle_retries=2).throttle_retries == 2


def test_7mmtv_throttle_profile_waits_long_enough():
    profile = _HOST_THROTTLE_PROFILES["7mmtv.sx"]
    assert profile["max_concurrency"] == 3
    # 冷却期内要等到恢复而不是直接判超时, 否则刮削会被误判成失败
    assert profile["max_wait"] > profile["cooldown_max"]


def test_subdomain_inherits_host_throttle_profile():
    client = AsyncWebClient(timeout=5, retry=1)
    assert client._resolve_host_throttle("www.7mmtv.sx") is client._resolve_host_throttle("7mmtv.sx")
    assert client._resolve_host_throttle("not7mmtv.sx") is None
