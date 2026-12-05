"""日志文案与图标的统一规范。

业务日志过去由各调用点自由拼字符串, 出现了三类问题: 中英混杂、装饰性 emoji 泛滥、
同一事件在不同层级重复输出。本模块把「用什么图标、阶段怎么叫、任务前缀怎么拼」
收敛到一处, 让 700 余个调用点有共同的书写基准。

图标与级别一一对应: 行首出现哪个图标, :func:`mdcx.models.log_hub.infer_level`
就判成对应级别。因此新增日志时优先复用这里的常量, 不要自创图标, 否则级别会落回 INFO。
"""

import re
import unicodedata
from dataclasses import dataclass, field

# region 语义图标

# 与级别一一对应, 只出现在行首。顺序与严重程度一致。
ICON_INFO = "🕷"  # 任务里程碑、一般进度
ICON_SUCCESS = "✅"  # 单步成功 (抓取/图片/NFO 等)
ICON_DONE = "🎉"  # 整体完成, 比单步成功高一档, 只在全局汇总用
ICON_WARN = "⚠️"  # 警告、降级、跳过但仍继续
ICON_ERROR = "❌"  # 失败、异常
ICON_SKIP = "⏭"  # 主动跳过, 不属于失败
ICON_NOTE = "ℹ️"  # 说明性信息、配置提示
ICON_TIME = "⏱"  # 耗时、倒计时

# endregion

# region 阶段名

# 单文件刮削的里程碑阶段, 顺序即执行顺序。
# 里程碑走实时输出 (每任务 3~6 条), 阶段内部的细节仍进 LogBuffer 整块输出。
STAGE_START = "开始"
STAGE_CRAWL = "抓取"
STAGE_TRANSLATE = "翻译"
STAGE_IMAGE = "图片"
STAGE_NFO = "NFO"
STAGE_MOVE = "移动"
STAGE_DONE = "完成"
STAGE_FAIL = "失败"

# endregion

# region 前缀与格式


def task_prefix(seq: int, total: int, number: str) -> str:
    """任务前缀, 形如 ``[12/50] ABP-123``。

    并发刮削时多个任务的行会交错, 靠这个前缀让每一行自解释:
    序号说明整体进度, 番号说明属于哪个任务, 配合视图的「来源」列着色即可追踪。

    不做宽度填充: 番号长度差异很大 (``FC2-PPV-1234567`` 与 ``ABP-123``),
    强行对齐反而要在中间补空格, 破坏复制粘贴与搜索。对不齐就让它对不齐。
    """
    if total:
        return f"[{seq}/{total}] {number}"
    return number


def milestone(icon: str, seq: int, total: int, number: str, stage: str, detail: str = "") -> str:
    """拼一条任务里程碑: ``🕷 [12/50] ABP-123 抓取完成 1.2s``。

    ``detail`` 为空时只输出阶段名, 避免出现悬空的分隔符。
    """
    head = f"{icon} {task_prefix(seq, total, number)} {stage}"
    return f"{head} {detail}".rstrip() if detail else head


def seconds(value: float) -> str:
    """耗时统一成 ``1.2s``。避免同一个项目里 ``S`` / ``s`` / ``秒`` 三种写法并存。"""
    return f"{value:.1f}s"


def brief(text: object, limit: int = 60) -> str:
    """把多行异常压成一行短句, 供里程碑使用。

    完整原因仍然留在详情块里, 这里只取够用户判断「是不是同一类问题」的长度。
    """
    one_line = " ".join(str(text or "").split())
    return one_line if len(one_line) <= limit else one_line[:limit] + "…"


# poster_from / thumb_from 的内部取值 -> 日志用词。站点名 (javdb / Amazon) 不在表内, 原样输出。
_IMAGE_FROM_LABELS = {
    "copy thumb": "复制缩略图",
    "copy cd-thumb": "复制 CD 缩略图",
    "thumb center": "缩略图居中裁剪",
    "thumb right": "缩略图右裁",
    "thumb face": "缩略图人脸裁剪",
    "cut": "手动裁剪",
}


def image_from_label(value: object) -> str:
    """把图片来源的内部标识转成用户看得懂的词, 站点名原样返回。"""
    text = str(value or "")
    return _IMAGE_FROM_LABELS.get(text, text)


def block_title(number: str, seq: int = 0, total: int = 0) -> str:
    """单文件详情块的块头。

    替代历史上的 ``"👇" * 50``: 块头直接写番号, 即使块被其他任务的实时行隔开,
    也能一眼看出这段详情属于谁。
    """
    prefix = task_prefix(seq, total, number) if total else number
    return f"──── 详情 {prefix} ────"


def block_footer(number: str) -> str:
    """单文件详情块的块尾, 与 :func:`block_title` 呼应。"""
    return f"──── 详情结束 {number} ────"


# region 字段来源

# 字段来源是刮削结果里用户最关心的部分: 哪个字段取自哪个站点。
# 历史实现按「每个字段一段」输出, 优先级设置与分隔线在 19 个字段里重复 19 遍,
# 失败站点也会在每个字段下重复出现。这里改成两段紧凑的表:
#   1. 字段 → 站点 (主表, 一眼看清来源)
#   2. 被舍弃的候选 (降级为细节, 需要排查时看)
# 站点本身的耗时与成败由 site_log 一行表达, 不在这里重复。


@dataclass
class FieldTrace:
    """单个字段的取值过程。"""

    field: str
    winner: str = ""  # 最终采用的站点, 空表示没有来源提供
    summary: str = ""  # 值摘要 (人数 / 字数 / 尺寸), 避免把长文本塞进表格
    candidates: list[tuple[str, str]] = field(default_factory=list)  # (站点, 摘要)
    drops: list[tuple[str, str]] = field(default_factory=list)  # (站点, 舍弃原因)


def _display_width(text: str) -> int:
    """按显示宽度计数: 中日韩字符占 2 列, 用于表格对齐。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def pad_display(text: str, width: int) -> str:
    """按显示宽度右侧补空格: 中日韩字符占 2 列, 用 ljust 会对不齐。"""
    return text + " " * max(0, width - _display_width(text))


def summarize_value(field: str, value: object) -> str:
    """把字段值压成一句摘要。

    完整值由 ``show_movie_info`` 单独输出, 这里只回答「拿到了什么规模的数据」,
    因此长文本不重复, 只给字数。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    if field in ("actors", "all_actors"):
        count = len([item for item in re.split(r"[,，]", text) if item.strip()])
        return f"{count} 人"
    if field == "extrafanart":
        count = len([item for item in re.split(r"[,，]", text) if item.strip()])
        return f"{count} 张"
    if field in ("tags", "directors"):
        count = len([item for item in re.split(r"[,，]", text) if item.strip()])
        return f"{count} 个"
    if field == "outline":
        return f"{len(text)} 字"
    if field == "runtime":
        return f"{text} 分钟"
    if field in ("poster", "thumb", "trailer"):
        return "已获取"
    return brief(text, 28)


def render_field_sources(traces: list[FieldTrace], show_drops: bool = True) -> str:
    """渲染「字段来源」块: 字段 → 站点 的对照表。

    站点本身的耗时与成败由 ``site_log`` 单独一行表达, 这里不重复。
    ``show_drops`` 为 False 时省略「舍弃的候选」段。
    """
    lines: list[str] = [" 📒 字段来源"]
    if traces:
        for trace in traces:
            label = field_label(trace.field)
            if trace.winner:
                # 「所有图片都试一遍」模式下, 主字段之外还有候选来源; 只写 winner 会丢掉这部分信息
                extra = f"（另有 {len(trace.candidates)} 个候选）" if trace.candidates else ""
                lines.append(f"   {pad_display(label, 10)}{pad_display(trace.winner, 12)}{trace.summary}{extra}")
            elif trace.candidates:
                sites_text = "、".join(f"{site} {summary}".strip() for site, summary in trace.candidates)
                lines.append(f"   {pad_display(label, 10)}{pad_display('候选', 12)}{sites_text}")
            else:
                lines.append(f"   {pad_display(label, 10)}{pad_display('—', 12)}未获取")

    if show_drops:
        drops = [(trace, drop) for trace in traces for drop in trace.drops]
        if drops:
            lines.append("")
            lines.append(" 🔎 舍弃的候选")
            for trace, (site, reason) in drops:
                lines.append(f"   {pad_display(field_label(trace.field), 10)}{pad_display(site, 12)}{reason}")

    return "\n".join(lines)


def field_label(name: str) -> str:
    """字段英文名转中文标签。延迟导入避免 models 与 core 的循环依赖。"""
    from ..core.naming.fields import FIELD_DESCRIPTIONS

    return FIELD_DESCRIPTIONS.get(str(name), str(name))


# endregion

# region 汇总


def format_duration(value: float) -> str:
    """把秒数写成可读时长: 12.3s / 3 分 12 秒 / 1 时 3 分。"""
    if value < 60:
        return f"{value:.1f}s"
    total = int(round(value))
    hours, remain = divmod(total, 3600)
    minutes, secs = divmod(remain, 60)
    if hours:
        return f"{hours} 时 {minutes} 分"
    return f"{minutes} 分 {secs} 秒"


def render_summary(
    kind: str,
    total: int,
    success: int,
    failed: int,
    start_ts: float,
    end_ts: float,
    failures: list[tuple[str, str]] | None = None,
    pending: int = 0,
    result_icon: str = ICON_DONE,
) -> str:
    """渲染本次刮削的汇总块, 「全部完成」与「手动停止」共用同一套字段与顺序。

    历史上这两处各写一份: 完成时用 ``ljust(15)``、停止时用 ``ljust(13)``,
    停止还漏了「总数」。统一到这里后, 两边的信息项不会再漂移。

    ``result_icon`` 由调用方指定: 正常完成用 ``🎉``, 手动停止用 ``⏭``,
    避免「被中止」的汇总也用庆祝图标。
    """
    import time as _time

    used = max(0.0, end_ts - start_ts)
    average = used / total if total else used
    lines = [
        f"──────── 本次{kind} ────────",
        f"{result_icon} 结果   成功 {success} · 失败 {failed} · 共 {total}",
        f"{ICON_TIME} 耗时   {format_duration(used)}（平均 {format_duration(average)}/个）",
        f"🕒 区间   {_time.strftime('%Y-%m-%d %H:%M:%S', _time.localtime(start_ts))}"
        f" → {_time.strftime('%H:%M:%S', _time.localtime(end_ts))}",
    ]
    if pending:
        lines.append(f"{ICON_SKIP} 未执行 {pending}")
    if failures:
        lines.append(f"{ICON_ERROR} 失败")
        for index, (path, reason) in enumerate(failures, 1):
            lines.append(f"   {index}. {path}")
            if reason:
                lines.append(f"      {reason}")
    lines.append("────────────────────────────")
    return "\n".join(lines)


# endregion
