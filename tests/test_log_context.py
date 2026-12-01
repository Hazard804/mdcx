"""日志来源番号的上下文传递。

网络请求日志本身只有 URL, 番号必须由刮削任务在进入时标记,
否则「请求日志」面板的来源列永远是空的。
"""

import asyncio

import pytest

from mdcx.models import log_hub as hub_module
from mdcx.models.log_hub import (
    CHANNEL_MAIN,
    CHANNEL_REQUEST,
    LogFileSink,
    LogHub,
    current_log_number,
    parse_log_line,
    set_log_number,
)
from mdcx.signals import signal_qt


class TestContext:
    def test_default_is_empty(self):
        assert current_log_number() == ""

    def test_set_and_clear(self):
        set_log_number("ABP-123")
        assert current_log_number() == "ABP-123"
        set_log_number("")
        assert current_log_number() == ""

    def test_none_becomes_empty(self):
        set_log_number("ABP-123")
        set_log_number(None)
        assert current_log_number() == ""

    def test_isolation_between_tasks(self):
        """每个刮削任务持有自己的 context 拷贝, 不能互相串号。"""
        seen: list[str] = []

        async def worker(number: str, delay: float) -> str:
            set_log_number(number)
            await asyncio.sleep(delay)
            value = current_log_number()
            seen.append(value)
            return value

        async def main() -> list[str]:
            return await asyncio.gather(worker("ABP-111", 0.02), worker("SSIS-222", 0.01))

        result = asyncio.run(main())
        assert result == ["ABP-111", "SSIS-222"]
        assert sorted(seen) == ["ABP-111", "SSIS-222"]
        # 任务内部设置的上下文不会泄漏到外部
        assert current_log_number() == ""


class TestWriteWithContext:
    def test_add_log_uses_context(self):
        set_log_number("SSIS-456")
        signal_qt.add_log("✅ GET https://javdb.com/v/abc 成功")
        set_log_number("")
        records, _, _ = hub_module.log_hub.snapshot(CHANNEL_REQUEST, -1)
        assert records[-1].source == "SSIS-456"

    def test_add_log_without_context_falls_back(self):
        set_log_number("")
        signal_qt.add_log("✅ ABP-999 请求完成")
        records, _, _ = hub_module.log_hub.snapshot(CHANNEL_REQUEST, -1)
        assert records[-1].source == "ABP-999"

    def test_show_log_text_uses_context(self):
        set_log_number("FC2-123456")
        signal_qt.show_log_text(" ✅ 已保存 NFO")
        set_log_number("")
        records, _, _ = hub_module.log_hub.snapshot(CHANNEL_MAIN, -1)
        assert records[-1].source == "FC2-123456"

    def test_traceback_uses_context(self, capsys):
        set_log_number("ABP-321")
        signal_qt.show_traceback_log("Traceback (most recent call last):\n  boom")
        set_log_number("")
        capsys.readouterr()
        records, _, _ = hub_module.log_hub.snapshot(CHANNEL_MAIN, -1)
        tail = records[-2:]
        assert [record.source for record in tail] == ["ABP-321", "ABP-321"]
        assert all(record.level == "ERROR" for record in tail)


class TestPersistence:
    def test_source_survives_round_trip(self, tmp_path):
        hub = LogHub()
        sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,))
        hub.write(CHANNEL_MAIN, "✅ GET https://x/y 成功", source="ABP-123")
        hub.write(CHANNEL_MAIN, "普通行")
        sink.flush()

        rows = sink.read_page(0, 10, CHANNEL_MAIN)
        assert [row.source for row in rows] == ["ABP-123", ""]
        assert [row.text for row in rows] == ["✅ GET https://x/y 成功", "普通行"]

    def test_bracket_text_is_not_mistaken_for_source(self, tmp_path):
        """正文以 [CF] 开头的行不能被当成「来源」。"""
        hub = LogHub()
        sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,))
        hub.write(CHANNEL_MAIN, "[CF] 命中挑战页", source="")
        sink.flush()

        row = sink.read_page(0, 1, CHANNEL_MAIN)[0]
        assert row.source == ""
        assert row.text == "[CF] 命中挑战页"

    def test_legacy_line_without_source_still_parses(self):
        record = parse_log_line("2026-12-01 21:00:00 [INFO   ] 旧格式一行")
        assert record is not None
        assert record.source == ""
        assert record.text == "旧格式一行"

    def test_source_with_space_is_not_written(self, tmp_path):
        hub = LogHub()
        sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,))
        hub.write(CHANNEL_MAIN, "内容", source="not a number")
        sink.flush()

        assert "[not a number]" not in sink.files(CHANNEL_MAIN)[0].read_text(encoding="utf-8")
        assert sink.read_page(0, 1, CHANNEL_MAIN)[0].source == ""

    def test_request_log_file_keeps_source(self, tmp_path):
        hub = LogHub()
        sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_REQUEST,))
        hub.write(CHANNEL_REQUEST, "🔴 GET https://javdb.com/v/1 失败", source="ABP-001")
        sink.flush()

        raw = sink.files(CHANNEL_REQUEST)[0].read_text(encoding="utf-8")
        assert "[ABP-001]" in raw
        assert sink.read_page(0, 1, CHANNEL_REQUEST)[0].source == "ABP-001"


@pytest.fixture(autouse=True)
def _clear_context():
    set_log_number("")
    yield
    set_log_number("")
