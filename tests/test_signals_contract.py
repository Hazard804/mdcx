"""信号单例的属性契约测试。

`signal` / `signal_qt` 是跨模块的全局单例, 被 600 多处调用。删掉或改名一个属性不会在
导入期报错, 只会在运行到那行时抛 `AttributeError` —— 和这次 `show_log_text` 的事故同类。

本测试静态扫描所有导入了该单例的模块, 断言访问到的属性都能在 `Signals` 上解析到。
"""

import ast
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6", reason="信号单例依赖 PyQt6")

from PyQt6.QtWidgets import QApplication  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_DIR = PROJECT_ROOT / "mdcx"

_APP = None


@pytest.fixture(scope="module")
def signal_instance():
    global _APP
    _APP = QApplication.instance() or QApplication([])
    # Signals 被 @singleton 装饰后已不是类, 必须用实例做属性比对
    from mdcx.signals import signal_qt

    return signal_qt


def _signal_aliases(tree: ast.Module) -> set[str]:
    """找出本模块里指向信号单例的本地名字。"""
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.endswith("signals"):
            for alias in node.names:
                if alias.name in ("signal", "signal_qt"):
                    aliases.add(alias.asname or alias.name)
    return aliases


def _accessed_attrs() -> dict[str, set[str]]:
    used: dict[str, set[str]] = {}
    for path in PACKAGE_DIR.rglob("*.py"):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError:
            continue
        aliases = _signal_aliases(tree)
        if not aliases:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute):
                continue
            if not isinstance(node.value, ast.Name) or node.value.id not in aliases:
                continue
            if not isinstance(node.ctx, ast.Load):  # 赋值目标 (signal.stop = True) 不算访问
                continue
            used.setdefault(node.attr, set()).add(path.name)
    return used


def test_every_signal_attribute_exists(signal_instance):
    available = set(dir(signal_instance))
    missing = {name: sorted(sources) for name, sources in _accessed_attrs().items() if name not in available}

    assert not missing, (
        "以下属性被 signal / signal_qt 访问, 但 Signals 上不存在。"
        "删除信号或方法前, 请先清理全部调用点:\n"
        + "\n".join(f"  signal.{name}: {sources}" for name, sources in sorted(missing.items()))
    )


def test_log_signals_removed_are_really_gone(signal_instance):
    """旧的逐条日志信号已由 LogHub 水位拉取取代, 不应再出现在 Signals 上。"""
    for name in ("log_text", "net_info", "main_logs_show", "main_req_logs_show"):
        assert not hasattr(signal_instance, name), f"Signals 上仍有已废弃的 {name}"
