"""日志级别契约: 图标映射, 以及 show_traceback_log 只能接收异常。

曾经有十余处普通日志走了 show_traceback_log, 结果「🔎 遍历待刮削目录」「🎉 全部完成」
这类正常信息在界面上全是红色。这里用静态扫描把口子堵住。
"""

import ast
from pathlib import Path

import pytest

from mdcx.models.log_hub import (
    CHANNEL_MAIN,
    LEVEL_ERROR,
    LEVEL_INFO,
    LEVEL_SUCCESS,
    LEVEL_WARN,
    LogHub,
    infer_level,
)

PACKAGE_DIR = Path(__file__).resolve().parent.parent / "mdcx"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("🔎 遍历待刮削目录....", LEVEL_INFO),
        ("🔎 [javdb] 请求 https://javdb.com/v/AbCd123 返回 200", LEVEL_INFO),
        ("🍔 ABP-123 download trailer...", LEVEL_INFO),
        ("🕷 12:00:01 1/10 xxx.mp4 刮削完成！", LEVEL_INFO),
        ("💡 已添加刮削！", LEVEL_INFO),
        ("✅ 已保存 NFO", LEVEL_SUCCESS),
        ("🍀 Trailer done!", LEVEL_SUCCESS),
        ("🎉 All finished!!! Total 10", LEVEL_SUCCESS),
        ("⚠ 演员字段为空", LEVEL_WARN),
        ("🟡 站点响应较慢", LEVEL_WARN),
        ("🔴 [Failed] Reason: 请求超时", LEVEL_ERROR),
        ("❌ Cookie 无效！", LEVEL_ERROR),
        ("⛔️ 刮削已手动停止", LEVEL_ERROR),
        ("Traceback (most recent call last):", LEVEL_ERROR),
        (" 普通文本没有任何图标", LEVEL_INFO),
        ("", LEVEL_INFO),
    ],
)
def test_infer_level_by_icon(text, expected):
    assert infer_level(text) == expected


def test_plain_info_log_is_not_error_in_hub():
    """用户实际报的问题: 这条日志必须落到 INFO, 不能是 ERROR。"""
    hub = LogHub()
    hub.write(CHANNEL_MAIN, "🔎 遍历待刮削目录....")
    records, _last, _dropped = hub.snapshot(CHANNEL_MAIN, -1)
    assert len(records) == 1
    assert records[0].level == LEVEL_INFO


def _literal_calls() -> list[str]:
    """找出把字符串字面量传给 show_traceback_log 的地方。"""
    offenders: list[str] = []
    for path in PACKAGE_DIR.rglob("*.py"):
        if "__pycache__" in str(path):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            func = node.func
            if not isinstance(func, ast.Attribute) or func.attr != "show_traceback_log":
                continue
            if isinstance(node.args[0], (ast.Constant, ast.JoinedStr)):
                offenders.append(f"{path.relative_to(PACKAGE_DIR.parent)}:{node.lineno}")
    return offenders


def test_traceback_log_only_takes_exceptions():
    """show_traceback_log 整块标 ERROR, 只能传异常对象, 不能传写死的文案。

    正常日志请用 show_log_text, 级别由图标推断。
    """
    offenders = _literal_calls()
    assert not offenders, (
        "以下位置把字面量传给了 show_traceback_log, 会被错误标记为 ERROR, 改用 show_log_text: " + ", ".join(offenders)
    )
