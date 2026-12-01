"""控制器方法契约的回归测试。

`MyMAinWindow` 的方法分散在 `main_window.py`、`init.py`、`load_config.py` 等多个文件,
再通过 `MyMAinWindow.xxx = xxx` 挂载回类上。这种写法下, 删掉或漏挂一个方法不会有任何
导入期报错, 只会在用户点到某个按钮时抛 `AttributeError`。

本测试静态扫描控制器里所有 `self.<name>(...)` 调用, 断言它们都能在类上解析到,
把「运行时才炸」变成「提交前就失败」。注意只匹配 `self.x(...)`, 不匹配 `self.timer.x(...)`。
"""

import ast
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6", reason="主窗口控制器依赖 PyQt6")

from PyQt6.QtWidgets import QApplication  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONTROLLER_DIR = PROJECT_ROOT / "mdcx" / "controllers" / "main_window"

_APP = None


@pytest.fixture(scope="module")
def window_class():
    global _APP
    _APP = QApplication.instance() or QApplication([])
    from mdcx.controllers.main_window.main_window import MyMAinWindow

    return MyMAinWindow


def _iter_window_bodies(tree: ast.Module):
    """只取会挂到 MyMAinWindow 上的代码体。

    控制器目录里还有独立的对话框类 (如 site_priority_dialog.py), 它们的 self 不是窗口,
    必须跳过, 否则会把对话框的方法误判成窗口缺失的方法。
    """
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            yield node
        elif isinstance(node, ast.ClassDef) and node.name == "MyMAinWindow":
            yield node


def _self_calls() -> dict[str, set[str]]:
    """收集控制器中所有 `self.<name>(...)` 形式的调用。"""
    calls: dict[str, set[str]] = {}
    for path in CONTROLLER_DIR.rglob("*.py"):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError:  # 语法错误的文件由 ruff 负责
            continue
        for body in _iter_window_bodies(tree):
            for node in ast.walk(body):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "self":
                    calls.setdefault(func.attr, set()).add(path.name)
    return calls


def test_every_self_call_is_defined(window_class):
    """控制器里的每个 self.xxx(...) 都必须在 MyMAinWindow 上可解析。"""
    available = set(dir(window_class))
    missing = {name: sorted(sources) for name, sources in _self_calls().items() if name not in available}

    assert not missing, (
        "以下方法被控制器以 self.xxx(...) 调用, 但 MyMAinWindow 上不存在。"
        "新增方法记得在 main_window.py 末尾用 `MyMAinWindow.xxx = xxx` 挂载;\n"
        + "\n".join(f"  self.{name}(): {sources}" for name, sources in sorted(missing.items()))
    )


def test_log_entry_points_exist(window_class):
    """日志入口是跨文件高频调用的接口, 单独锁死, 避免再次被误删。"""
    for name in ("show_log_text", "show_net_info"):
        assert hasattr(window_class, name), f"MyMAinWindow 缺少日志入口 {name}()"
