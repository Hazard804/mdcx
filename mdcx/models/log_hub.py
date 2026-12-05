"""结构化日志中枢。

业务代码仍然通过 ``signal.show_log_text()`` 写入原始文本, 本模块负责:

1. 把一整块文本拆成行级 :class:`LogRecord` (级别、来源番号、时间戳);
2. 按通道做环形缓冲, 以「行数 + 字符数」双上限淘汰最旧记录, 内存恒定;
3. 通过 seq 水位支持视图增量拉取, 不逐条发 Qt 信号, 避免信号风暴;
4. 可选地把全量日志交给 :class:`LogFileSink` 异步落盘, 保证内存有界但磁盘不丢。

写路径只做拆行与追加, 临界区极短, 允许刮削线程并发写入。
"""

import html
import re
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

# region 级别与通道

LEVEL_DEBUG = "DEBUG"
LEVEL_INFO = "INFO"
LEVEL_SUCCESS = "SUCCESS"
LEVEL_WARN = "WARN"
LEVEL_ERROR = "ERROR"

# 级别由低到高, 用于过滤阈值
LEVEL_RANK = {
    LEVEL_DEBUG: 0,
    LEVEL_INFO: 1,
    LEVEL_SUCCESS: 2,
    LEVEL_WARN: 3,
    LEVEL_ERROR: 4,
}

LEVEL_LABELS = {
    LEVEL_DEBUG: "调试",
    LEVEL_INFO: "信息",
    LEVEL_SUCCESS: "成功",
    LEVEL_WARN: "警告",
    LEVEL_ERROR: "错误",
}

CHANNEL_MAIN = "main"  # 刮削主日志
CHANNEL_REQUEST = "request"  # 网络请求明细
CHANNEL_NET = "net"  # 网络连通性检测

DEFAULT_MAX_LINES = 200_000
DEFAULT_MAX_CHARS = 32 * 1024 * 1024

# 落盘文件名后缀: 主日志用 stamp.txt, 其余通道用 stamp.request.txt / stamp.net.txt
_CHANNEL_SUFFIX = {
    CHANNEL_MAIN: "",
    CHANNEL_REQUEST: ".request",
    CHANNEL_NET: ".net",
}

# endregion

# region 番号上下文

# 当前正在刮削的番号。用 ContextVar 而不是线程局部变量: 刮削任务都是
# asyncio.Task, 每个任务拿一份 context 拷贝, 天然互不干扰, 也不会漏给别的任务。
# 网络请求日志本身只有 URL 没有番号, 靠它补齐「来源」列。
_current_number: ContextVar[str] = ContextVar("mdcx_log_number", default="")


def set_log_number(number: object) -> None:
    """标记当前任务后续日志的来源番号; 传空值表示清除。"""
    _current_number.set(str(number or "").strip())


def current_log_number() -> str:
    return _current_number.get()


# 当前任务的进度上下文 (已启动序号, 总数)。里程碑日志靠它拼出 [12/50] 前缀。
# 与番号一样用 ContextVar: 每个刮削任务独立, 深层调用点无需层层传参。
_task_progress: ContextVar[tuple[int, int]] = ContextVar("mdcx_task_progress", default=(0, 0))


def set_task_progress(seq: object, total: object) -> None:
    """标记当前任务的进度序号; 传 0 表示不在任务内。"""
    try:
        _task_progress.set((int(seq or 0), int(total or 0)))
    except (TypeError, ValueError):
        _task_progress.set((0, 0))


def current_task_progress() -> tuple[int, int]:
    return _task_progress.get()


# endregion

# region 文本解析

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
# 番号: 大写的 2~6 位站点前缀 + 2~5 位数字, 允许 - 或 _ 分隔
_NUMBER_RE = re.compile(r"\b([A-Z]{2,6})[-_]?(\d{2,5})\b")

# 只剥离日志里真实出现过的富文本标签, 避免把 "<timeout>" 这类正文当成标签吃掉
_ANCHOR_RE = re.compile(r"<a\s[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"</?(?:span|font|b|i|u|strong|em|code|pre|p|div|body|html|head)\b[^>]*>", re.IGNORECASE)
_BREAK_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)

_ERROR_MARKS = ("🔴", "❌", "⛔", "🛑")
_WARN_MARKS = ("⚠", "🟡", "🟠")
_SUCCESS_MARKS = ("✅", "🍀", "🎉", "🟢")

_HEAD_SCAN = 24
# 单行上限: 防止异常把整段 JSON / 二进制内容当成一行日志, 直接吃掉内存预算
MAX_LINE_CHARS = 4000
# 控制字符会破坏表格绘制, 保留 \t \n \r
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def infer_level(text: str) -> str:
    """按行首图标与关键字推断级别。

    业务代码的日志以图标表达语义 (🔴 失败 / ⚠ 警告 / ✅ 成功), 这里复用同一套约定,
    使得 371 个既有调用点无需改动即可获得级别信息。
    """
    head = text.lstrip()[:_HEAD_SCAN]
    if any(mark in head for mark in _ERROR_MARKS):
        return LEVEL_ERROR
    if any(mark in head for mark in _WARN_MARKS):
        return LEVEL_WARN
    if any(mark in head for mark in _SUCCESS_MARKS):
        return LEVEL_SUCCESS
    lower = head.lower()
    if "traceback" in lower or " error" in lower or lower.startswith("error"):
        return LEVEL_ERROR
    if "warn" in lower:
        return LEVEL_WARN
    return LEVEL_INFO


def extract_number(text: str) -> str:
    """从一段日志里提取番号作为来源标记。

    先剔除 URL 再匹配, 避免把 ``/v/AbCd123`` 这类站点内链误判成番号。
    绝大多数日志行不含链接, 用 ``in`` 先挡一次, 省掉整串的正则替换。
    """
    if not text:
        return ""
    probe = _URL_RE.sub(" ", text) if "http" in text else text
    match = _NUMBER_RE.search(probe)
    if not match:
        return ""
    return f"{match.group(1)}-{match.group(2)}"


def clean_rich_text(text: str) -> str:
    """把日志里的富文本片段转回可读纯文本。

    历史日志有两条富文本来源: 手写的 ``<a>`` / ``<font>`` 提示文案, 以及 ``add_html()``
    把裸 URL 包成的链接。表格视图只渲染纯文本, 这里统一展开链接、剥离已知标签,
    并保留 URL 本身, 双击仍然可以打开。
    """

    def _anchor(match: re.Match[str]) -> str:
        href = match.group(1).strip()
        label = match.group(2).strip()
        if not label or label == href:
            return href
        return f"{label} {href}"

    text = _ANCHOR_RE.sub(_anchor, text)
    text = _BREAK_RE.sub("\n", text)
    text = _TAG_RE.sub("", text)
    return _CONTROL_RE.sub("", html.unescape(text))


# endregion


@dataclass(slots=True)
class LogRecord:
    """一行日志。``seq`` 在通道内单调递增, 视图靠它做增量拉取。"""

    seq: int
    ts: float
    level: str
    source: str
    text: str
    channel: str

    @property
    def clock(self) -> str:
        return time.strftime("%H:%M:%S", time.localtime(self.ts))

    @property
    def stamp(self) -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.ts))


# 落盘格式: 2026-12-01 20:30:15 [ERROR  ] [ABP-123] 内容
# 只有来源非空时才写 [番号] 段, 旧日志文件没有这一段, 解析时按可选处理。
_LOG_LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \[(\w+)\s*\] (?:\[([^\[\]\s]{2,24})\] )?(.*)$")

# 同一天的时间戳只解析一次基准, 回读几十万行时避免反复 strptime
_day_cache: tuple[str, float] = ("", 0.0)
# 同一个刮削块内的行通常共享同一秒, 缓存上一次结果可省掉大部分换算
_stamp_cache: tuple[str, float] = ("", 0.0)


def _stamp_to_ts(stamp: str) -> float:
    global _day_cache, _stamp_cache
    if stamp == _stamp_cache[0]:
        return _stamp_cache[1]
    day = stamp[:10]
    if day != _day_cache[0]:
        try:
            base = time.mktime(time.strptime(f"{day} 00:00:00", "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            base = time.time()
        _day_cache = (day, base)
    try:
        value = _day_cache[1] + int(stamp[11:13]) * 3600 + int(stamp[14:16]) * 60 + int(stamp[17:19])
    except ValueError:
        value = _day_cache[1]
    _stamp_cache = (stamp, value)
    return value


def parse_log_line(line: str, channel: str = CHANNEL_MAIN) -> LogRecord | None:
    """把落盘格式还原成 :class:`LogRecord`, 供分页浏览回读使用。"""
    text = line.rstrip("\r\n")
    if not text:
        return None
    match = _LOG_LINE_RE.match(text)
    if not match:
        return None
    stamp, level, tag, body = match.groups()
    source = ""
    if tag:
        # 带数字的才算番号; 正文本身以 [CF] / [javdb] 开头的, 还原回内容
        if any(ch.isdigit() for ch in tag):
            source = tag
        else:
            body = f"[{tag}] {body}"
    if level not in LEVEL_RANK:
        level = LEVEL_INFO
    return LogRecord(-1, _stamp_to_ts(stamp), level, source or extract_number(body), body, channel)


def format_log_record(record: LogRecord) -> str:
    """把一条记录格式化成落盘行, 来源番号仅在可安全回读时写入。"""
    source = record.source
    if source and " " not in source and "[" not in source and "]" not in source:
        return f"{record.stamp} [{record.level:<7}] [{source}] {record.text}"
    return f"{record.stamp} [{record.level:<7}] {record.text}"


class _Channel:
    """单个日志通道的环形缓冲。

    用 ``start`` 逻辑偏移代替 ``deque``: 列表随机访问是 O(1), 淘汰只推进偏移,
    累积到一定量再整体压缩, 避免每次淘汰都搬移整表。
    """

    __slots__ = ("base_seq", "chars", "dropped", "lock", "max_chars", "max_lines", "name", "records", "start")

    def __init__(self, name: str, max_lines: int, max_chars: int):
        self.name = name
        self.max_lines = max_lines
        self.max_chars = max_chars
        self.records: list[LogRecord] = []
        self.start = 0  # 活跃区起点在 records 中的下标
        self.base_seq = 0  # records[0] 对应的 seq
        self.chars = 0
        self.dropped = 0
        self.lock = threading.Lock()

    @property
    def first_seq(self) -> int:
        return self.base_seq + self.start

    @property
    def last_seq(self) -> int:
        return self.base_seq + len(self.records) - 1

    def append(self, level: str, text: str, source: str, ts: float) -> None:
        # 调用方必须持有 self.lock
        seq = self.last_seq + 1
        self.records.append(LogRecord(seq, ts, level, source, text, self.name))
        self.chars += len(text)
        self._evict()

    def _evict(self) -> None:
        # 调用方必须持有 self.lock
        overflow = len(self.records) - self.start - self.max_lines
        if overflow > 0:
            for idx in range(self.start, self.start + overflow):
                self.chars -= len(self.records[idx].text)
            self.start += overflow
            self.dropped += overflow

        while self.chars > self.max_chars and len(self.records) - self.start > 1:
            self.chars -= len(self.records[self.start].text)
            self.start += 1
            self.dropped += 1

        # 已淘汰的引用不能一直挂在列表头部, 达到一定量后整体压缩一次
        if self.start > 8192 and self.start * 2 >= len(self.records):
            del self.records[: self.start]
            self.base_seq += self.start
            self.start = 0

    def snapshot(self, after_seq: int) -> tuple[list[LogRecord], int, int]:
        """返回 ``after_seq`` 之后的新记录、最新 seq、累计淘汰数。

        若视图落后到记录已被淘汰, 自动从当前最旧记录开始, 不会报错。
        """
        with self.lock:
            if not self.records:
                return [], -1, self.dropped
            last = self.last_seq
            begin = max(after_seq + 1, self.first_seq)
            if begin > last:
                return [], last, self.dropped
            return self.records[begin - self.base_seq :], last, self.dropped

    def clear(self) -> None:
        with self.lock:
            self.records.clear()
            self.start = 0
            self.base_seq = 0
            self.chars = 0

    def stats(self) -> dict[str, int]:
        with self.lock:
            return {
                "active": len(self.records) - self.start,
                "dropped": self.dropped,
                "chars": self.chars,
                "first_seq": self.first_seq,
                "last_seq": self.last_seq,
            }


class LogHub:
    """多通道日志中枢, 线程安全。"""

    def __init__(self, max_lines: int = DEFAULT_MAX_LINES, max_chars: int = DEFAULT_MAX_CHARS):
        self.max_lines = max_lines
        self.max_chars = max_chars
        self._channels: dict[str, _Channel] = {}
        self._lock = threading.Lock()

    def channel(self, name: str) -> _Channel:
        with self._lock:
            channel = self._channels.get(name)
            if channel is None:
                channel = _Channel(name, self.max_lines, self.max_chars)
                self._channels[name] = channel
            return channel

    def write(
        self,
        channel: str,
        text: object,
        level: str | None = None,
        source: str | None = None,
        default_level: str | None = None,
    ) -> int:
        """写入一段文本, 返回写入的行数。

        空行会被跳过: 视图是行级表格, 空行只会白占位置; 任务分隔线仍然保留,
        由视图负责渲染分组感。

        ``level`` 与 ``default_level`` 的区别:

        - ``level``: 强制级别, 整段文本的所有行都用它 (异常堆栈用这个)。
        - ``default_level``: 块级级别, 作用于「不是告警也不是错误」的行。
          单文件详情块用它降为 DEBUG: 块内的 ``✅ 封面完成`` 这类过程信息跟着降级,
          而 ``❌`` / ``⚠️`` 行仍按原级别保留, 不会被吞掉。
        """
        if text is None:
            return 0
        raw = clean_rich_text(str(text))
        if not raw.strip():
            return 0

        ts = time.time()
        lines = [line for line in raw.splitlines() if line.strip()]
        if not lines:
            return 0

        default_source = extract_number(raw) if source is None else source
        target = self.channel(channel)
        with target.lock:
            for line in lines:
                if len(line) > MAX_LINE_CHARS:
                    line = line[:MAX_LINE_CHARS] + " …（超长内容已截断）"
                if level is not None:
                    line_level = level
                else:
                    line_level = infer_level(line)
                    # 块级降级保留告警与错误: 详情块里的失败行仍然要能被「警告以上」筛出来
                    if default_level is not None and line_level in (LEVEL_INFO, LEVEL_SUCCESS):
                        line_level = default_level
                target.append(line_level, line, default_source, ts)
        return len(lines)

    def snapshot(self, channel: str, after_seq: int) -> tuple[list[LogRecord], int, int]:
        return self.channel(channel).snapshot(after_seq)

    def clear(self, channel: str) -> None:
        self.channel(channel).clear()

    def stats(self, channel: str) -> dict[str, int]:
        return self.channel(channel).stats()


class LogFileSink:
    """后台线程把各通道的日志追加到轮转文件。

    采用「拉模式」: 定时从 hub 取增量, 不在业务写路径上做任何 IO。
    本次运行产生的所有文件都会保留 (只清理历史运行的文件), 因此磁盘始终是
    「本次启动到关闭」的完整日志, 视图可以按需回读。

    写入时顺带维护稀疏索引, 使视图可以按页读取几百万行日志而不必全部驻留内存。
    """

    # 锚点间隔: 越大索引越省内存, 但跳页时要多读几行才能对齐。一万行约 3ms。
    INDEX_STRIDE = 10_000

    def __init__(
        self,
        log_dir: Path,
        hub: LogHub,
        channels: tuple[str, ...] = (CHANNEL_MAIN, CHANNEL_REQUEST, CHANNEL_NET),
        max_bytes: int = 8 * 1024 * 1024,
        interval: float = 0.8,
        max_history: int = 2000,
        max_history_bytes: int = 2 * 1024 * 1024 * 1024,
    ):
        self.log_dir = Path(log_dir)
        self.hub = hub
        self.channels = channels
        self.max_bytes = max_bytes
        self.interval = interval
        self.max_history = max_history
        self.max_history_bytes = max_history_bytes
        self._marks: dict[str, int] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # 每个通道独立的文件句柄/大小/轮转序号, 避免请求明细混进主日志
        self._files: dict[str, BinaryIO] = {}
        self._sizes: dict[str, int] = {}
        self._indices: dict[str, int] = {}
        self._channel_files: dict[str, list[Path]] = {}
        # 分页浏览用: 每 INDEX_STRIDE 行记一个 (全局行号, 文件序号, 文件内字节偏移)
        # 三百万行只需约 300 个锚点(约 20KB), 换来 O(1) 定位任意页
        self._anchors: dict[str, list[tuple[int, int, int]]] = {}
        self._line_counts: dict[str, int] = {}
        self._offsets: dict[str, int] = {}
        self._lock = threading.Lock()
        self._paused = threading.Event()
        self.written_lines = 0
        self._run_stamp = time.strftime("%Y-%m-%d-%H-%M-%S", time.localtime())

    def start(self) -> None:
        if self._thread is not None:
            return
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._thread = threading.Thread(target=self._run, name="LogFileSink", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None
        with self._lock:
            self._close()

    def pause(self) -> None:
        """暂停后台定时落盘 (回读完整日志时用, 避免文件被并发追加)。"""
        self._paused.set()

    def resume(self) -> None:
        self._paused.clear()

    def flushed_seq(self, channel: str) -> int:
        """已落盘到的 hub 序号。"""
        with self._lock:
            return self._marks.get(channel, -1)

    def _run(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(self.interval)
            if self._paused.is_set():
                continue
            try:
                self.flush()
            except Exception:
                # 落盘失败不能影响主流程, 下一轮继续尝试
                pass
        try:
            self.flush()
        except Exception:
            pass

    def flush(self) -> None:
        with self._lock:
            pending: list[tuple[str, str, int]] = []
            next_marks = dict(self._marks)
            for channel in self.channels:
                records, last, _dropped = self.hub.snapshot(channel, self._marks.get(channel, -1))
                next_marks[channel] = last
                if not records:
                    continue
                lines = "\n".join(format_log_record(record) for record in records)
                pending.append((channel, lines + "\n", len(records)))
            if not pending:
                self._marks = next_marks
                return
            # 先写盘再推进水位: 写入失败时下一轮会重试, 宁可重复也不丢日志
            for channel, text, _count in pending:
                self._write(channel, text)
            self._marks = next_marks
            self.written_lines += sum(count for _channel, _text, count in pending)

    @property
    def path(self) -> Path | None:
        """主日志当前文件, 供界面提示用。"""
        paths = self.files(CHANNEL_MAIN)
        return paths[-1] if paths else None

    def files(self, channel: str = CHANNEL_MAIN) -> list[Path]:
        """指定通道本次运行产生的日志文件, 按写入顺序排列。"""
        with self._lock:
            return list(self._channel_files.get(channel, []))

    def iter_lines(self, channel: str = CHANNEL_MAIN):
        """按写入顺序逐行读取指定通道本次运行的全部日志。"""
        for path in self.files(channel):
            try:
                with open(path, encoding="utf-8", errors="replace") as handle:
                    yield from handle
            except OSError:
                continue

    def count_lines(self, channel: str = CHANNEL_MAIN) -> int:
        """已落盘的完整行数, 分页浏览用它算总页数。"""
        with self._lock:
            return self._line_counts.get(channel, 0)

    def read_page(self, start: int, count: int, channel: str = CHANNEL_MAIN) -> list[LogRecord]:
        """按全局行号读取一段记录, 用于分页浏览。

        先从最近的锚点 seek, 再顺序读; 最多空读 ``INDEX_STRIDE`` 行,
        因此任意页的定位成本与总行数无关。
        """
        with self._lock:
            total = self._line_counts.get(channel, 0)
            anchors = list(self._anchors.get(channel, []))
            files = list(self._channel_files.get(channel, []))
        if not files or not anchors or count <= 0:
            return []
        start = max(0, start)
        if start >= total:
            return []

        anchor_index = min(start // self.INDEX_STRIDE, len(anchors) - 1)
        line_no, file_index, offset = anchors[anchor_index]

        records: list[LogRecord] = []
        handle = None
        try:
            while file_index < len(files) and len(records) < count:
                if handle is None:
                    try:
                        handle = open(files[file_index], "rb")
                    except OSError:
                        break
                    handle.seek(offset)
                raw = handle.readline()
                if not raw:
                    handle.close()
                    handle = None
                    file_index += 1
                    offset = 0
                    continue
                if line_no >= start:
                    record = parse_log_line(raw.decode("utf-8", "replace"), channel)
                    if record is not None:
                        records.append(record)
                line_no += 1
        finally:
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
        return records

    def search(self, keyword: str, channel: str = CHANNEL_MAIN, limit: int = 500) -> list[int]:
        """在本次运行的全部日志里按字节查找, 返回命中的全局行号。

        先整块判断文件是否含关键字, 不含就只数行号直接跳过; 含才逐行定位。
        三百万行(约 240MB)全量扫描在百毫秒级, 不需要建倒排索引。
        """
        needle = keyword.strip().encode("utf-8")
        if not needle:
            return []
        hits: list[int] = []
        line_no = 0
        for path in self.files(channel):
            try:
                data = path.read_bytes()
            except OSError:
                continue
            if needle not in data:
                line_no += data.count(b"\n")
                continue
            for index, raw in enumerate(data.split(b"\n")):
                if needle in raw:
                    hits.append(line_no + index)
                    if len(hits) >= limit:
                        return hits
            line_no += data.count(b"\n")
        return hits

    def _write(self, channel: str, text: str) -> None:
        data = text.encode("utf-8")
        handle = self._files.get(channel)
        if handle is None or self._sizes.get(channel, 0) + len(data) > self.max_bytes:
            self._open_next(channel)
            handle = self._files[channel]
        # 先登记索引再写盘: 索引记录的是本块写入前的位置
        self._index_block(channel, data)
        # 二进制写入: 文本模式在 Windows 上会把 \n 变成 \r\n, 使记录的字节偏移与实际文件错位
        handle.write(data)
        handle.flush()
        self._sizes[channel] = self._sizes.get(channel, 0) + len(data)

    def _index_block(self, channel: str, data: bytes) -> None:
        """把即将写入的字节块纳入行号索引。

        绝大多数块不会跨越锚点边界, 走一次 ``count`` 的快路径; 只有跨界的块
        才逐行定位, 因此对写入吞吐几乎没有影响。
        """
        stride = self.INDEX_STRIDE
        line_no = self._line_counts.get(channel, 0)
        offset = self._offsets.get(channel, 0)
        file_idx = self._indices.get(channel, 1) - 1
        anchors = self._anchors.setdefault(channel, [])
        if not anchors:
            anchors.append((0, 0, 0))

        counts = data.count(b"\n")
        if not counts:
            self._offsets[channel] = offset + len(data)
            return

        # 块内第一个尚未登记的锚点行号。首行本身可能就是锚点位置, 要一并覆盖。
        next_anchor = ((line_no + stride - 1) // stride) * stride
        while next_anchor <= anchors[-1][0]:
            next_anchor += stride
        if next_anchor > line_no + counts - 1:
            self._line_counts[channel] = line_no + counts
            self._offsets[channel] = offset + len(data)
            return

        pos = 0
        cursor = line_no
        while pos < len(data):
            newline = data.find(b"\n", pos)
            if newline < 0:
                # 结尾是不带换行的半行, 下一次写入会接上
                break
            if cursor == next_anchor and cursor != 0:
                anchors.append((cursor, file_idx, offset + pos))
                next_anchor += stride
            pos = newline + 1
            cursor += 1
        self._line_counts[channel] = cursor
        self._offsets[channel] = offset + pos

    def _open_next(self, channel: str) -> None:
        self._close(channel)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        index = self._indices.get(channel, 0)
        part = "" if index == 0 else f"-{index}"
        suffix = _CHANNEL_SUFFIX.get(channel, f".{channel}")
        path = self.log_dir / f"{self._run_stamp}{part}{suffix}.txt"
        self._files[channel] = open(path, "wb")
        self._channel_files.setdefault(channel, []).append(path)
        self._sizes[channel] = 0
        self._offsets[channel] = 0
        self._indices[channel] = index + 1
        self._prune()

    def _prune(self) -> None:
        """限制历史日志占用。

        本次运行产生的文件一律保留 (分页浏览依赖它们), 只清理更早的运行。
        按总字节配额而非天数控制: 按天数会把用户几个月前想留的日志一起删掉;
        只按文件数也不够用 —— 单次极端运行自己就能产生几十个文件。
        """
        if self.max_history <= 0 and self.max_history_bytes <= 0:
            return
        entries: list[tuple[float, int, Path]] = []
        for path in self.log_dir.glob("*.txt"):
            if path.name.startswith(self._run_stamp):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            entries.append((stat.st_mtime, stat.st_size, path))
        if not entries:
            return
        entries.sort()
        total = sum(size for _mtime, size, _path in entries)
        remaining = len(entries)
        for _mtime, size, path in entries:
            over_count = self.max_history > 0 and remaining > self.max_history
            over_bytes = self.max_history_bytes > 0 and total > self.max_history_bytes
            if not over_count and not over_bytes:
                break
            try:
                path.unlink()
            except OSError:
                continue
            total -= size
            remaining -= 1

    def _close(self, channel: str | None = None) -> None:
        targets = [channel] if channel is not None else list(self._files)
        for name in targets:
            handle = self._files.pop(name, None)
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass


log_hub = LogHub()
