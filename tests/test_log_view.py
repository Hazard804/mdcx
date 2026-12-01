"""日志视图的行为测试: 增量拉取、级别过滤、以及从日志文件回读完整日志。"""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6", reason="日志视图依赖 PyQt6")

from PyQt6.QtWidgets import QApplication  # noqa: E402

from mdcx.models.log_hub import CHANNEL_MAIN, LEVEL_ERROR, LEVEL_RANK, LogFileSink, LogHub  # noqa: E402
from mdcx.views.log_view import LogView  # noqa: E402

_APP = None


@pytest.fixture(scope="module")
def qapp():
    global _APP
    _APP = QApplication.instance() or QApplication([])
    yield _APP


def _make_view(hub) -> LogView:
    view = LogView(CHANNEL_MAIN, hub=hub)
    view.show()
    return view


def test_pull_appends_incrementally(qapp):
    hub = LogHub()
    view = _make_view(hub)
    hub.write(CHANNEL_MAIN, "a\nb")
    view.pull()
    assert view.model.rowCount() == 2

    hub.write(CHANNEL_MAIN, "c")
    view.pull()
    assert view.model.rowCount() == 3
    assert view.model.record_at(2).text == "c"
    view.deleteLater()


def test_pull_is_capped_per_tick(qapp):
    hub = LogHub()
    view = _make_view(hub)
    hub.write(CHANNEL_MAIN, "\n".join(f"line {i}" for i in range(12000)))

    view.pull()
    assert view.model.rowCount() == view.MAX_PULL_PER_TICK
    for _ in range(6):
        view.pull()
    assert view.model.rowCount() == 12000
    view.deleteLater()


def test_level_filter(qapp):
    hub = LogHub()
    view = _make_view(hub)
    hub.write(CHANNEL_MAIN, "正常一行\n🔴 错误一行\n⚠ 警告一行")
    view.refresh()
    assert view.model.rowCount() == 3

    view._level_floor = LEVEL_RANK[LEVEL_ERROR]
    view.refresh()
    assert view.model.rowCount() == 1
    assert view.model.record_at(0).text == "🔴 错误一行"
    view.deleteLater()


def test_keyword_filter(qapp):
    hub = LogHub()
    view = _make_view(hub)
    # 分两次写入, 模拟两个不同任务; 同一块日志会共享首个番号作为来源
    hub.write(CHANNEL_MAIN, "ABP-123 成功")
    hub.write(CHANNEL_MAIN, "SSIS-456 失败")
    view._keyword = "abp-123"
    view.refresh()
    assert view.model.rowCount() == 1
    assert "ABP-123" in view.model.record_at(0).text
    view.deleteLater()


def test_browse_all_reaches_evicted_rows(qapp, tmp_path):
    """内存只留 100 行, 分页仍能翻到被淘汰的最早一行。"""
    hub = LogHub(max_lines=100, max_chars=10**9)
    sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,))
    view = _make_view(hub)
    view.set_log_sink(sink)

    for i in range(500):
        hub.write(CHANNEL_MAIN, f"line {i}")
        if i % 50 == 0:
            sink.flush()
    sink.flush()
    assert hub.stats(CHANNEL_MAIN)["dropped"] == 400

    view.browse_all()

    assert view._page_mode is True
    assert view.page_bar.isHidden() is False
    assert view.model.rowCount() == 500
    assert view.model.record_at(0).text == "line 0"
    assert "500" in view._status_label.text()
    view.deleteLater()


def test_page_navigation(qapp, tmp_path):
    """翻页只换当前页的记录, 总行数始终等于磁盘行数。"""
    hub = LogHub()
    sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,))
    view = _make_view(hub)
    view.set_log_sink(sink)
    view._page_size = 10

    for i in range(35):
        hub.write(CHANNEL_MAIN, f"line {i:02d}")
    sink.flush()

    view.browse_all()
    assert view._total_pages() == 4
    assert view._page_index == 3  # 默认停在最后一页
    assert view.model.rowCount() == 5

    view._load_page(0)
    assert view.model.rowCount() == 10
    assert view.model.record_at(0).text == "line 00"

    view._load_page(99)  # 越界收敛到末页
    assert view._page_index == 3

    view._load_page(-5)
    assert view._page_index == 0

    view.goto_edit.setText("23")
    view._on_goto_line()
    assert view._page_index == 2
    assert view.model.record_at(2).text == "line 22"
    view.deleteLater()


def test_global_search_jumps_to_first_hit(qapp, tmp_path):
    hub = LogHub()
    sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,))
    view = _make_view(hub)
    view.set_log_sink(sink)
    view._page_size = 10

    for i in range(35):
        hub.write(CHANNEL_MAIN, f"line {i:02d}")
    sink.flush()

    view.browse_all()
    view.search_edit.setText("line 31")
    view._global_search()

    assert view._page_index == 3
    assert "命中" in view.hit_label.text()
    assert view._search_hits == [31]
    view.deleteLater()


def test_browse_all_without_sink_is_noop(qapp):
    hub = LogHub()
    view = _make_view(hub)
    hub.write(CHANNEL_MAIN, "a")

    assert view.load_button.isEnabled() is False
    view.browse_all()
    assert view.model.rowCount() == 0
    assert view._page_mode is False
    view.deleteLater()


def test_paged_mode_pauses_live_stream(qapp, tmp_path):
    """分页模式浏览的是磁盘快照, 期间产生的实时日志不能混进来。"""
    hub = LogHub()
    sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,))
    view = _make_view(hub)
    view.set_log_sink(sink)

    for i in range(10):
        hub.write(CHANNEL_MAIN, f"line {i}")
    sink.flush()

    view.browse_all()
    hub.write(CHANNEL_MAIN, "during page")
    view.pull()
    assert view.model.rowCount() == 10

    view.back_to_live()
    view.pull()
    assert view._page_mode is False
    assert view.page_bar.isHidden() is True
    assert view.model.record_at(view.model.rowCount() - 1).text == "during page"
    view.deleteLater()


def test_browse_all_is_idempotent(qapp, tmp_path):
    """重复进入分页应重建当前页, 而不是把同一批记录再追加一遍。"""
    hub = LogHub()
    sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,))
    view = _make_view(hub)
    view.set_log_sink(sink)

    for i in range(30):
        hub.write(CHANNEL_MAIN, f"line {i}")
    sink.flush()

    view.browse_all()
    assert view.model.rowCount() == 30
    view.browse_all()
    assert view.model.rowCount() == 30
    view.deleteLater()


def test_paged_mode_disables_level_filter(qapp, tmp_path):
    """分页是全量浏览, 页内过滤会让页码与跳转行号失真, 因此进入分页时关掉。"""
    hub = LogHub()
    sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,))
    view = _make_view(hub)
    view.set_log_sink(sink)
    hub.write(CHANNEL_MAIN, "🔴 错误一行\n正常一行")
    sink.flush()

    view._level_floor = LEVEL_RANK[LEVEL_ERROR]
    view.browse_all()
    assert view.level_combo.isEnabled() is False
    assert view._level_floor == 0

    view.back_to_live()
    assert view.level_combo.isEnabled() is True
    view.deleteLater()


def test_last_page_is_clipped_to_snapshot(qapp, tmp_path):
    """进入分页后后台仍会落盘, 末页不能把新追加的行算进来。"""
    hub = LogHub()
    sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,))
    view = _make_view(hub)
    view.set_log_sink(sink)
    view._page_size = 10

    for i in range(25):
        hub.write(CHANNEL_MAIN, f"line {i:02d}")
    sink.flush()

    view.browse_all()
    total = view._total_lines
    assert total == 25

    hub.write(CHANNEL_MAIN, "after snapshot")
    sink.flush()

    view._load_page(view._total_pages() - 1)
    assert view._page_index * view._page_size + view.model.rowCount() == total
    view.deleteLater()
