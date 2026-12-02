"""主窗口可缩放布局的回归测试。

窗口原先被 `setFixedSize` 锁死, 所有页面都是绝对坐标。改成布局后有几个约束很容易
被后续改动悄悄破坏:

- 窗口必须允许放大 (maximum 不再是固定值), 否则又回到不可拉伸;
- 每个页面容器必须有布局, 否则放大后内容只占左上角;
- 底部保存栏的按钮必须保住设计宽度, 否则会被 QSS 下的 sizeHint 压成一个字;
- 无边框模式下边缘判定必须覆盖四边四角, 否则窗口拉不动。

这些都属于「不报错但一眼看出丑」的问题, 用测试兜住。
"""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6", reason="主窗口布局依赖 PyQt6")

from PyQt6.QtCore import QPoint, Qt  # noqa: E402
from PyQt6.QtWidgets import QApplication, QVBoxLayout  # noqa: E402

_APP = None


@pytest.fixture(scope="module")
def qapp():
    global _APP
    _APP = QApplication.instance() or QApplication([])
    yield _APP


@pytest.fixture(scope="module")
def window(qapp):
    from mdcx.controllers.main_window.main_window import MyMAinWindow

    instance = MyMAinWindow()
    instance.show()
    for _ in range(5):
        qapp.processEvents()
    yield instance
    instance.hide()
    instance.deleteLater()


def test_window_can_grow(window):
    """窗口必须可以放大, 最小尺寸保持设计稿尺寸."""
    assert window.minimumWidth() == 1089
    assert window.minimumHeight() == 700
    assert window.maximumWidth() > 1089
    assert window.maximumHeight() > 700


def test_pages_use_layouts(window):
    """每个页面容器都要有布局, 放大时内容才会跟随."""
    ui = window.Ui
    for name in ("page_log", "page_net", "page_tool", "page_setting", "page_about"):
        page = getattr(ui, name)
        assert page.layout() is not None, f"{name} 缺少布局"


def test_settings_bar_keeps_design_width(window):
    """底部保存栏的按钮不能被压成一个字."""
    ui = window.Ui
    assert ui.pushButton_save_config.minimumWidth() >= 241
    assert ui.pushButton_save_new_config.minimumWidth() >= 91
    assert ui.pushButton_init_config.minimumWidth() >= 91
    assert ui.comboBox_change_config.minimumWidth() >= 151


def test_tab_content_fills_width(window):
    """标签页内容区与分组都要铺满可用宽度, 否则右侧留一条大空白."""
    from PyQt6.QtWidgets import QGroupBox, QScrollArea

    window.resize(1600, 1000)
    for _ in range(8):
        QApplication.processEvents()
    ui = window.Ui
    ui.stackedWidget.setCurrentIndex(4)
    for _ in range(8):
        QApplication.processEvents()

    tab = ui.tabWidget.currentWidget()
    area = tab.findChild(QScrollArea)
    assert area is not None
    assert area.viewport().width() > 1200, "标签页没有铺满窗口"
    content = area.widget()
    assert content.width() >= area.viewport().width() - 2, "内容区没有跟随视口"
    for group_box in content.findChildren(QGroupBox, options=Qt.FindChildOption.FindDirectChildrenOnly):
        assert group_box.width() > 1200, f"{group_box.objectName()} 仍被最大宽度限制在 {group_box.width()}"


def test_resize_edges_detect_all_sides(window):
    """无边框模式的边缘判定要覆盖四边与四角."""
    window.window_radius = 5
    width, height = window.width(), window.height()
    margin = window.RESIZE_MARGIN

    assert window._resize_edges(QPoint(0, height // 2)) & Qt.Edge.LeftEdge
    assert window._resize_edges(QPoint(width - 1, height // 2)) & Qt.Edge.RightEdge
    assert window._resize_edges(QPoint(width // 2, 0)) & Qt.Edge.TopEdge
    assert window._resize_edges(QPoint(width // 2, height - 1)) & Qt.Edge.BottomEdge
    assert window._resize_edges(QPoint(width // 2, height // 2)) == Qt.Edge(0)
    # 容差内才算边缘, 容差外按下应当走拖动
    inside = QPoint(margin + 5, margin + 5)
    assert window._resize_edges(inside) == Qt.Edge(0)


def test_resize_cursor_matches_edges(window):
    assert window._cursor_for_edges(Qt.Edge.BottomEdge) == Qt.CursorShape.SizeVerCursor
    assert window._cursor_for_edges(Qt.Edge.LeftEdge) == Qt.CursorShape.SizeHorCursor
    assert window._cursor_for_edges(Qt.Edge.LeftEdge | Qt.Edge.TopEdge) == Qt.CursorShape.SizeFDiagCursor
    assert window._cursor_for_edges(Qt.Edge.RightEdge | Qt.Edge.TopEdge) == Qt.CursorShape.SizeBDiagCursor
    assert window._cursor_for_edges(Qt.Edge(0)) == Qt.CursorShape.ArrowCursor


def test_with_system_titlebar_edges_are_ignored(window):
    """有系统标题栏时不适合自己接管边缘, 交给窗口管理器."""
    original = window.window_radius
    window.window_radius = 0
    try:
        assert window._resize_edges(QPoint(0, 0)) == Qt.Edge(0)
    finally:
        window.window_radius = original


@pytest.mark.skipif(os.name != "nt", reason="nativeEvent 的 MSG 解析只在 Windows 生效")
def test_native_event_leaves_other_messages_unhandled(window):
    """非 WM_NCHITTEST 的消息必须原样放过, 否则窗口拿不到正常绘制/尺寸协商."""
    import ctypes.wintypes

    window.window_radius = 5
    msg = ctypes.wintypes.MSG()
    msg.message = 0x0046  # WM_WINDOWPOSCHANGING, 窗口首次显示时第一个到达的消息
    handled, result = window.nativeEvent(b"windows_generic_MSG", ctypes.addressof(msg))
    assert handled is False
    assert result == 0


@pytest.mark.skipif(os.name != "nt", reason="nativeEvent 的 MSG 解析只在 Windows 生效")
def test_native_event_returns_hit_test_code_on_edge(window):
    """边缘的 WM_NCHITTEST 要交出系统约定的 HT* 编码, 交给系统做缩放."""
    import ctypes.wintypes

    window.window_radius = 5
    msg = ctypes.wintypes.MSG()
    msg.message = 0x0084  # WM_NCHITTEST
    x, y = 1, window.height() // 2
    msg.lParam = (y << 16) | (x & 0xFFFF)
    handled, result = window.nativeEvent(b"windows_generic_MSG", ctypes.addressof(msg))
    assert handled is True
    assert result == 10  # HTLEFT


@pytest.mark.skipif(os.name != "nt", reason="nativeEvent 的 MSG 解析只在 Windows 生效")
def test_native_event_ignores_pointer_that_is_not_a_msg(window):
    """非 MSG 事件类型的 message 指向别的结构体, 不能当 MSG 解析."""
    window.window_radius = 5
    handled, result = window.nativeEvent(b"windows_other_MSG", 0)
    assert handled is False
    assert result == 0


def test_sidebar_bottom_info_is_below_nav(window):
    """侧边栏的版本信息要贴底, 且不压住导航按钮."""
    ui = window.Ui
    version_bottom = ui.label_show_version.mapTo(ui.widget_setting, QPoint(0, 0)).y()
    nav_bottom = ui.widget_buttons.mapTo(ui.widget_setting, QPoint(0, 0)).y() + ui.widget_buttons.height()
    assert version_bottom >= nav_bottom


def test_page_log_has_vertical_layout(window):
    layout = window.Ui.page_log.layout()
    assert isinstance(layout, QVBoxLayout)
    assert layout.count() == 3  # 顶部按钮行 + 两段日志


def test_field_binding_widgets_exist(window):
    """搜索跳转依赖的「字段 → 控件」绑定表不能引用已删除/改名的控件."""
    from PyQt6.QtWidgets import QWidget

    from mdcx.config.pages import FIELD_WIDGETS

    # 绑定表里既有配置页的控件, 也有工具页/主界面的
    missing = [name for name in FIELD_WIDGETS.values() if window.findChild(QWidget, name) is None]
    assert not missing, f"绑定表里的控件已不存在: {missing}"
