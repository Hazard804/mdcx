"""日志文案规范的契约测试。

三件事必须守住, 否则「按级别过滤」会静默失效:

1. 图标即级别: 行首图标决定级别, 因此只能用语义集里的图标;
2. 里程碑格式: 并发时每一行都要自解释 (序号 + 番号 + 阶段 + 结果);
3. 汇总字段: 「全部完成」与「手动停止」共用同一套字段, 不能各自漂移。
"""

import ast
from pathlib import Path

import pytest

from mdcx.models.log_style import (
    ICON_DONE,
    ICON_ERROR,
    ICON_INFO,
    ICON_SKIP,
    ICON_SUCCESS,
    ICON_TIME,
    ICON_WARN,
    block_footer,
    block_title,
    brief,
    format_duration,
    milestone,
    render_summary,
    task_prefix,
)

PACKAGE_DIR = Path(__file__).resolve().parent.parent / "mdcx"

# 历史遗留的装饰性图标。它们不承载语义, 却会让 infer_level 把普通信息当成
# 「无级别」而落到 INFO, 混进「警告以上」以外的所有过滤结果里。
BANNED_ICONS = (
    "🍯",
    "🍔",
    "🍕",
    "🍉",
    "🙈",
    "🙉",
    "🙊",
    "👆",
    "🚀",
    "🛠",
    "🍀",
    "🥺",
    "🟠",
    "🟡",
    "🟢",
    "🔴",
)


def test_icon_set_matches_level_semantics():
    """每个语义图标都应落在预期级别上, 避免新增图标时忘记同步 infer_level。"""
    from mdcx.models.log_hub import LEVEL_ERROR, LEVEL_INFO, LEVEL_SUCCESS, LEVEL_WARN, infer_level

    assert infer_level(f"{ICON_INFO} 进度") == LEVEL_INFO
    assert infer_level(f"{ICON_SUCCESS} 成功") == LEVEL_SUCCESS
    assert infer_level(f"{ICON_DONE} 完成") == LEVEL_SUCCESS
    assert infer_level(f"{ICON_WARN} 警告") == LEVEL_WARN
    assert infer_level(f"{ICON_ERROR} 失败") == LEVEL_ERROR
    assert infer_level(f"{ICON_SKIP} 跳过") == LEVEL_INFO
    assert infer_level(f"{ICON_TIME} 耗时") == LEVEL_INFO


def test_no_decorative_icons_in_log_calls():
    """日志调用里不能再出现装饰性图标。

    只扫描 ``show_log_text`` / ``show_traceback_log`` 的字符串字面量参数,
    注释与视图层的渲染兼容代码不受影响。
    """
    offenders: list[str] = []
    for path in PACKAGE_DIR.rglob("*.py"):
        if "views" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:  # pragma: no cover - 语法错误由其他测试负责
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", "") or getattr(node.func, "id", "")
            if name not in {"show_log_text", "show_traceback_log"}:
                continue
            for arg in node.args:
                if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
                    continue
                for icon in BANNED_ICONS:
                    if icon in arg.value:
                        offenders.append(f"{path.name}:{node.lineno} {icon} {arg.value[:40]}")
    assert not offenders, "日志仍在用装饰性图标:\n" + "\n".join(offenders)


class TestMilestone:
    def test_prefix_keeps_number_intact(self):
        """番号长度差异很大, 不做宽度填充, 避免破坏复制与搜索。"""
        assert task_prefix(3, 50, "ABP-123") == "[3/50] ABP-123"
        assert task_prefix(3, 50, "FC2-PPV-1234567") == "[3/50] FC2-PPV-1234567"

    def test_prefix_without_total_falls_back_to_number(self):
        assert task_prefix(0, 0, "ABP-123") == "ABP-123"

    def test_milestone_layout(self):
        assert milestone("🕷", 12, 50, "ABP-123", "抓取完成", "1.2s") == "🕷 [12/50] ABP-123 抓取完成 1.2s"

    def test_milestone_without_detail_has_no_trailing_space(self):
        assert milestone("✅", 12, 50, "ABP-123", "完成") == "✅ [12/50] ABP-123 完成"

    def test_block_title_carries_number(self):
        """详情块被其他任务的实时行隔开时, 块头必须能认出归属。"""
        assert "ABP-123" in block_title("ABP-123", 12, 50)
        assert "ABP-123" in block_footer("ABP-123")


class TestFormat:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (12.34, "12.3s"),
            (59.9, "59.9s"),
            (192.4, "3 分 12 秒"),
            (3725, "1 时 2 分"),
        ],
    )
    def test_duration(self, value, expected):
        assert format_duration(value) == expected

    def test_brief_collapses_multiline(self):
        assert brief("第一行\n第二行") == "第一行 第二行"

    def test_brief_truncates(self):
        assert brief("x" * 100, limit=10).endswith("…")


class TestSummary:
    def test_contains_all_fields(self):
        text = render_summary("完成", 10, 8, 2, 1733400000.0, 1733400192.4)
        assert "成功 8" in text and "失败 2" in text and "共 10" in text
        assert "3 分 12 秒" in text
        assert "区间" in text

    def test_failure_list_is_kept_in_full(self):
        text = render_summary(
            "完成",
            10,
            8,
            2,
            1733400000.0,
            1733400192.4,
            failures=[("ABP-123", "javdb 请求超时"), ("SSIS-001", "封面 404")],
        )
        assert "ABP-123" in text and "javdb 请求超时" in text
        assert "SSIS-001" in text and "封面 404" in text

    def test_pending_only_when_stopped(self):
        assert "未执行" not in render_summary("完成", 10, 10, 0, 0.0, 1.0)
        assert "未执行 4" in render_summary("已手动停止", 10, 6, 0, 0.0, 1.0, pending=4)

    def test_zero_total_does_not_divide_by_zero(self):
        assert "共 0" in render_summary("完成", 0, 0, 0, 100.0, 100.0)
