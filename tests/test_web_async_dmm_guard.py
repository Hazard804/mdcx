"""DMM 站点保护相关的限流与重定向行为测试."""

import time

import pytest
from curl_cffi.requests.exceptions import RequestException

import mdcx.web_async as web_async
from mdcx.web_async import AsyncWebClient, AsyncWebLimiters, _HostThrottle

DMM_DETAIL_URL = "https://www.dmm.co.jp/monthly/premium/-/detail/=/cid=iptd341/"
DMM_AGE_CHECK_URL = "https://www.dmm.co.jp/age_check/=/?rurl=http%3A%2F%2Fwww.dmm.co.jp%2Fmonthly%2F"
NORMAL_DETAIL_URL = "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=iptd00341/"


class _FakeResponse:
    def __init__(self, url: str, status_code: int = 200):
        self.url = url
        self.status_code = status_code
        self.headers: dict[str, str] = {}
        self.content = b""


def _make_client() -> AsyncWebClient:
    client = AsyncWebClient(timeout=5, retry=5)
    for throttle in client.host_throttles.values():
        # 测试中不等待真实冷却窗口
        throttle.cooldown_base = 0.0
        throttle.cooldown_max = 0.0
        throttle.max_wait = 0.0
    return client


def _patch_recorders(monkeypatch: pytest.MonkeyPatch, client: AsyncWebClient) -> None:
    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(client, "_record_transport_failure", _noop)
    monkeypatch.setattr(client, "_record_transport_success", _noop)
    monkeypatch.setattr(client, "_record_retryable_response_failure", _noop)
    monkeypatch.setattr(client, "_calc_retry_sleep_seconds", lambda attempt, after_cf_bypass=False: 0.0)


def test_limiters_use_dmm_specific_rate():
    limiters = AsyncWebLimiters()

    dmm_limiter = limiters.get("www.dmm.co.jp")
    assert dmm_limiter.max_rate == pytest.approx(3.0, rel=1e-6)

    other_limiter = limiters.get("www.example.com")
    assert other_limiter.max_rate == pytest.approx(limiters.DEFAULT_RATE, rel=1e-6)


def test_is_dmm_host_ignores_port():
    assert web_async._is_dmm_host("www.dmm.co.jp")
    assert web_async._is_dmm_host("WWW.DMM.CO.JP")
    assert web_async._is_dmm_host("www.dmm.co.jp:443")
    assert not web_async._is_dmm_host("awsimgsrc.dmm.co.jp")
    assert not web_async._is_dmm_host("")


def test_is_age_check_url():
    assert web_async._is_age_check_url(DMM_AGE_CHECK_URL)
    assert not web_async._is_age_check_url(DMM_DETAIL_URL)


def test_is_redirect_loop_error():
    assert web_async._is_redirect_loop_error(
        "请求异常: Failed to perform, curl: (47) Maximum (20) redirects followed. See ... 47"
    )
    assert not web_async._is_redirect_loop_error("请求异常: Failed to perform, curl: (7) connection refused")


@pytest.mark.asyncio
async def test_host_throttle_escalates_and_recovers():
    throttle = _HostThrottle(max_concurrency=1, cooldown_base=10.0, cooldown_max=25.0, max_wait=0.0)

    first = await throttle.register_throttled()
    second = await throttle.register_throttled()
    third = await throttle.register_throttled()
    fourth = await throttle.register_throttled()

    # 同一冷却窗口内重复命中只延长冷却，不重复升级
    assert first == pytest.approx(10.0)
    assert second == pytest.approx(10.0)
    assert third == pytest.approx(10.0)
    assert fourth == pytest.approx(10.0)

    # 冷却过期后再命中才会升级，并封顶在 cooldown_max
    throttle._cooldown_until = time.monotonic() - 1
    assert await throttle.register_throttled() == pytest.approx(20.0)
    throttle._cooldown_until = time.monotonic() - 1
    assert await throttle.register_throttled() == pytest.approx(25.0)


@pytest.mark.asyncio
async def test_host_throttle_acquire_times_out_during_cooldown():
    throttle = _HostThrottle(max_concurrency=1, cooldown_base=30.0, cooldown_max=30.0, max_wait=0.05)
    await throttle.register_throttled()

    assert await throttle.acquire() is False


@pytest.mark.asyncio
async def test_host_throttle_release_frees_slot():
    throttle = _HostThrottle(max_concurrency=1, cooldown_base=0.0, cooldown_max=0.0, max_wait=0.0)

    assert await throttle.acquire() is True
    throttle.release()
    assert await throttle.acquire() is True
    throttle.release()


@pytest.mark.asyncio
async def test_dmm_request_limits_redirects(monkeypatch: pytest.MonkeyPatch):
    client = _make_client()
    _patch_recorders(monkeypatch, client)
    calls: list[dict] = []

    async def fake_curl(**kwargs):
        calls.append(kwargs)
        return _FakeResponse(url=kwargs["url"])

    monkeypatch.setattr(client, "_curl_request", fake_curl)

    resp, error = await client.request("GET", DMM_DETAIL_URL)
    assert resp is not None and error == ""
    assert calls[0]["max_redirects"] == web_async._DMM_MAX_REDIRECTS


@pytest.mark.asyncio
async def test_non_dmm_request_keeps_default_redirects(monkeypatch: pytest.MonkeyPatch):
    client = _make_client()
    _patch_recorders(monkeypatch, client)
    calls: list[dict] = []

    async def fake_curl(**kwargs):
        calls.append(kwargs)
        return _FakeResponse(url=kwargs["url"])

    monkeypatch.setattr(client, "_curl_request", fake_curl)

    resp, _ = await client.request("GET", "https://www.example.com/")
    assert resp is not None
    assert calls[0]["max_redirects"] is None


@pytest.mark.asyncio
async def test_dmm_age_check_page_is_terminal(monkeypatch: pytest.MonkeyPatch):
    client = _make_client()
    _patch_recorders(monkeypatch, client)
    calls: list[dict] = []

    async def fake_curl(**kwargs):
        calls.append(kwargs)
        return _FakeResponse(url=DMM_AGE_CHECK_URL)

    monkeypatch.setattr(client, "_curl_request", fake_curl)

    resp, error = await client.request("GET", DMM_DETAIL_URL)
    assert resp is None
    assert "年龄确认" in error
    # 命中年龄确认页后不应继续重试放大请求
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_dmm_redirect_loop_is_terminal(monkeypatch: pytest.MonkeyPatch):
    client = _make_client()
    _patch_recorders(monkeypatch, client)
    calls: list[dict] = []

    async def fake_curl(**kwargs):
        calls.append(kwargs)
        raise RequestException("Failed to perform, curl: (47) Maximum (4) redirects followed.")

    monkeypatch.setattr(client, "_curl_request", fake_curl)

    resp, error = await client.request("GET", DMM_DETAIL_URL)
    assert resp is None
    assert "重定向循环" in error
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_dmm_429_stops_after_two_attempts(monkeypatch: pytest.MonkeyPatch):
    client = _make_client()
    _patch_recorders(monkeypatch, client)
    calls: list[dict] = []

    async def fake_curl(**kwargs):
        calls.append(kwargs)
        return _FakeResponse(url=kwargs["url"], status_code=429)

    monkeypatch.setattr(client, "_curl_request", fake_curl)

    resp, error = await client.request("GET", NORMAL_DETAIL_URL)
    assert resp is None
    assert "HTTP 429" in error
    # DMM 命中 429 后只允许一次重试，避免持续冲击站点
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_non_dmm_429_keeps_configured_retry(monkeypatch: pytest.MonkeyPatch):
    client = _make_client()
    _patch_recorders(monkeypatch, client)
    calls: list[dict] = []

    async def fake_curl(**kwargs):
        calls.append(kwargs)
        return _FakeResponse(url=kwargs["url"], status_code=429)

    monkeypatch.setattr(client, "_curl_request", fake_curl)

    resp, _ = await client.request("GET", "https://www.example.com/")
    assert resp is None
    # 未列入保护名单的主机保持原有重试次数
    assert len(calls) == client.retry


@pytest.mark.asyncio
async def test_pin_dmm_cookies_only_for_dmm_hosts():
    class _FakeJar:
        def __init__(self):
            self.items: list[tuple[str, str, str]] = []

        def set(self, name: str, value: str, domain: str = "", path: str = "", secure: bool = False) -> None:
            self.items.append((name, value, domain))

    class _FakeSession:
        def __init__(self):
            self.cookies = _FakeJar()

    dmm_session = _FakeSession()
    AsyncWebClient._pin_dmm_cookies(dmm_session, DMM_DETAIL_URL, {"age_check_done": "1"})
    assert dmm_session.cookies.items == [("age_check_done", "1", ".dmm.co.jp")]

    other_session = _FakeSession()
    AsyncWebClient._pin_dmm_cookies(other_session, "https://www.example.com/", {"age_check_done": "1"})
    assert other_session.cookies.items == []
