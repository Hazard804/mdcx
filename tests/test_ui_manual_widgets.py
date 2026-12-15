"""主窗口 UI 契约的回归测试。

`mdcx/views/MDCx.py` 最初由 pyuic6 生成, 之后长期手工维护, 是主窗口 UI 的唯一来源。
一旦有人误用 `pyuic6` 重新生成, 控件名会随 pyuic 的自动编号规则漂移, 业务代码里的
`self.Ui.<name>` 引用会静默失效, 表现为界面元素消失或运行时 AttributeError。

本测试把这种「静默漂移」变成「测试立刻失败」。配套约束见 `AGENTS.md` 与 `CONTRIBUTING.md`。
"""

import os
import re
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6", reason="主窗口界面依赖 PyQt6")

from PyQt6.QtWidgets import QApplication, QMainWindow  # noqa: E402

from mdcx.views.MDCx import Ui_MDCx  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
VIEWS_DIR = PROJECT_ROOT / "mdcx" / "views"
CONTROLLER_DIR = PROJECT_ROOT / "mdcx" / "controllers" / "main_window"

# 这些控件由控制器按配置动态创建, 不在 setupUi 中, 因此不计入静态契约。
RUNTIME_CREATED = {
    "checkBox_baidu",
    "label_baidu_appid",
    "label_baidu_key",
    "lineEdit_baidu_appid",
    "lineEdit_baidu_key",
    "lineEdit_movie_number",
    "horizontalLayout_fc2ppvdb_cookie",
    "label_fc2ppvdb_cookie",
    "label_fc2ppvdb_cookie_result",
    "plainTextEdit_cookie_fc2ppvdb",
    "pushButton_check_fc2ppvdb_cookie",
    "horizontalLayout_avfan_cookie",
    "label_avfan_cookie",
    "label_avfan_cookie_result",
    "plainTextEdit_cookie_avfan",
    "pushButton_check_avfan_cookie",
}

# QApplication 必须在整个测试会话内保持存活: mdcx.signals 里的 QObject 绑定在它上面,
# 一旦被回收, 后续测试访问 signal 会抛 "wrapped C/C++ object has been deleted"。
_APP = None


@pytest.fixture(scope="session")
def qapp():
    global _APP
    _APP = QApplication.instance() or QApplication([])
    yield _APP


@pytest.fixture(scope="module")
def ui(qapp):
    window = QMainWindow()
    instance = Ui_MDCx()
    instance.setupUi(window)
    yield instance
    window.deleteLater()


def _referenced_widgets() -> dict[str, set[str]]:
    """收集主窗口控制器中引用的所有 UI 控件及其来源文件。"""
    refs: dict[str, set[str]] = {}
    for path in CONTROLLER_DIR.rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        for name in set(re.findall(r"self\.Ui\.(\w+)", text)):
            refs.setdefault(name, set()).add(path.name)
    refs.pop("setupUi", None)  # 方法调用, 不是控件
    return refs


def test_every_referenced_widget_exists(ui):
    """控制器引用的每个静态控件都必须在 setupUi 后存在。

    这条断言覆盖 500 多个真实引用, 比手工维护控件清单更可靠: 新增界面控件后,
    只要控制器里写了 self.Ui.xxx, 就会被自动纳入校验。
    """
    available = set(dir(ui))
    missing = {
        name: sorted(sources)
        for name, sources in _referenced_widgets().items()
        if name not in available and name not in RUNTIME_CREATED
    }

    assert not missing, (
        "以下控件被控制器引用, 但在 Ui_MDCx 中不存在。主窗口很可能被 pyuic6 重新生成过, "
        "导致控件名漂移; 请用 git 恢复 mdcx/views/MDCx.py, 不要重新生成。\n"
        + "\n".join(f"  {name}: {sources}" for name, sources in sorted(missing.items()))
    )


def test_amazon_jubei_checkbox_is_wired(ui):
    """Amazon 下载组的 Jubei 辅助开关: 文本与布局容器都属于界面契约。"""
    checkbox = ui.checkBox_amazon_jubei_search
    assert checkbox.text() == "启用 Jubei 辅助搜索 Amazon"
    assert ui.label_amazon_jubei_search.text() == "需日本节点，按番号/标题先定位 ASIN"
    assert ui.horizontalLayoutWidget_71.parent() is ui.groupBox_52
    assert ui.groupBox_52.geometry().height() >= 216


def test_skip_failed_files_checkbox_is_wired(ui):
    """跳过失败文件的开关: 文本与布局位置都属于界面契约。"""
    checkbox = ui.checkBox_skip_failed_files
    assert checkbox.text() == "跳过本次运行中刮削失败的文件（重启程序后重置）"
    assert checkbox.toolTip().startswith("仅在本次运行内有效")

    layout = ui.gridLayout_3
    row, column, row_span, column_span = layout.getItemPosition(layout.indexOf(checkbox))
    assert (row, column, row_span, column_span) == (2, 0, 1, 2)


def test_no_stale_ui_file():
    """MDCx.ui 已被移除: 它与运行界面存在布局漂移, 留着会让人误以为可以重新生成。"""
    assert not (VIEWS_DIR / "MDCx.ui").exists(), (
        "mdcx/views/MDCx.ui 不应存在。主窗口 UI 的唯一来源是 MDCx.py; "
        "如需查看历史设计稿, 请从 git 历史获取, 不要放回工作区。"
    )


def test_poster_cut_tool_ui_file_kept():
    """裁剪窗口仍走 Designer 工作流, .ui 必须保留。"""
    assert (VIEWS_DIR / "posterCutTool.ui").exists()
