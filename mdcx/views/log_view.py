"""虚拟化日志视图。

QTextBrowser 会把每一条日志都变成 QTextDocument 里的一个段落, 段落数量一多,
内存与布局成本同步上涨, 只能靠清屏控制。这里改成 QAbstractTableModel + QTableView:
数据只存指针列表, 视图只渲染视口内的几十行, 因此十万行量级仍然可以流畅滚动。

刷新走「seq 水位」: 定时向 LogHub 取增量, 只插入新增行, 不重排已有行。

实时模式只覆盖内存里的环形缓冲(20 万行)。要看本次运行的完整日志时切到分页模式:
模型只持有磁盘上的一页(3 万行), 靠 LogFileSink 的稀疏索引定位任意位置,
因此三百万行与三万行的内存占用、翻页耗时都一样。
"""

import os
import re
import subprocess
import sys
import webbrowser
from pathlib import Path

from PyQt6.QtCore import QAbstractTableModel, QModelIndex, QRect, Qt, QTimer
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QGuiApplication, QPainter
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from ..models.log_hub import (
    CHANNEL_MAIN,
    LEVEL_DEBUG,
    LEVEL_ERROR,
    LEVEL_INFO,
    LEVEL_LABELS,
    LEVEL_RANK,
    LEVEL_SUCCESS,
    LEVEL_WARN,
    LogRecord,
    log_hub,
    parse_log_line,
)

_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)

# 级别色: 浅色 / 深色各一套, 保证两种主题下都能读
_LEVEL_COLOR_LIGHT = {
    LEVEL_DEBUG: QColor("#8a8f98"),
    LEVEL_INFO: QColor("#57606a"),
    LEVEL_SUCCESS: QColor("#2f855a"),
    LEVEL_WARN: QColor("#b7791f"),
    LEVEL_ERROR: QColor("#c0392b"),
}
_LEVEL_COLOR_DARK = {
    LEVEL_DEBUG: QColor("#8b949e"),
    LEVEL_INFO: QColor("#c9d1d9"),
    LEVEL_SUCCESS: QColor("#4cc38a"),
    LEVEL_WARN: QColor("#f0b429"),
    LEVEL_ERROR: QColor("#ff7b72"),
}

_FILTER_OPTIONS = (
    ("全部级别", 0),
    ("常规以上", LEVEL_RANK[LEVEL_INFO]),
    ("警告以上", LEVEL_RANK[LEVEL_WARN]),
    ("仅错误", LEVEL_RANK[LEVEL_ERROR]),
)


class LogTableModel(QAbstractTableModel):
    """日志表格模型, 只持有可见记录的引用列表。"""

    HEADERS = ("时间", "级别", "来源", "内容")

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows: list[LogRecord] = []
        self._level_floor = 0
        self._keyword = ""
        # 完整日志载入后可能远超内存环形缓冲的长度, 模型上限按载入规模放宽
        self.max_rows = 300_000
        # 分页模式: 当前页在全局的起始行号与磁盘总行数
        self.page_start = 0
        self.total_rows = 0

    # region Qt 接口
    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.HEADERS[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        record = self._rows[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            column = index.column()
            if column == 0:
                return record.clock
            if column == 1:
                return LEVEL_LABELS.get(record.level, record.level)
            if column == 2:
                return record.source
            return record.text
        if role == Qt.ItemDataRole.ToolTipRole:
            return f"{record.stamp} {record.text}"
        return None

    # endregion

    def record_at(self, row: int) -> LogRecord | None:
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def match(self, record: LogRecord) -> bool:
        if LEVEL_RANK.get(record.level, 0) < self._level_floor:
            return False
        if self._keyword:
            return self._keyword in record.text.lower() or self._keyword in record.source.lower()
        return True

    def append_records(self, records: list[LogRecord]) -> int:
        accepted = [record for record in records if self.match(record)]
        if not accepted:
            return 0
        start = len(self._rows)
        self.beginInsertRows(QModelIndex(), start, start + len(accepted) - 1)
        self._rows.extend(accepted)
        self.endInsertRows()
        self._trim()
        return len(accepted)

    def _trim(self) -> None:
        overflow = len(self._rows) - self.max_rows
        if overflow <= 0:
            return
        self.beginRemoveRows(QModelIndex(), 0, overflow - 1)
        del self._rows[:overflow]
        self.endRemoveRows()

    def reset_records(self, records: list[LogRecord]) -> None:
        self.beginResetModel()
        self._rows = [record for record in records if self.match(record)][-self.max_rows :]
        self.endResetModel()

    def set_page(self, records: list[LogRecord], page_start: int = 0, total_rows: int = 0) -> None:
        """切换分页: 模型只持有当前页, 因此内存与总行数无关。"""
        filtered = [record for record in records if self.match(record)]
        self.beginResetModel()
        self._rows = filtered
        self.page_start = page_start
        self.total_rows = total_rows
        self.endResetModel()

    def set_filter(self, level_floor: int, keyword: str) -> None:
        self._level_floor = level_floor
        self._keyword = (keyword or "").strip().lower()

    def clear(self) -> None:
        if not self._rows:
            return
        self.beginResetModel()
        self._rows = []
        self.endResetModel()


class LogItemDelegate(QStyledItemDelegate):
    """单行自绘: 级别色条 + 错误/警告行底色, 避免富文本控件的布局开销。"""

    ROW_HEIGHT = 20

    def __init__(self, parent=None):
        super().__init__(parent)
        self.dark = False
        self._font = QFont()
        self._font.setPointSize(9)
        self._selected = QColor("#2d6cdf")
        self._selected_dark = QColor("#2f5f9e")
        self._error_bg = QColor("#fdecea")
        self._error_bg_dark = QColor("#3a2320")
        self._warn_bg = QColor("#fff8e6")
        self._warn_bg_dark = QColor("#332a17")
        self._separator = QColor("#d0d7de")
        self._separator_dark = QColor("#30363d")

    @staticmethod
    def _is_separator(text: str) -> bool:
        stripped = text.strip()
        if stripped.startswith("👇"):
            return True
        # 先用 startswith 挡掉绝大多数行, 避免对长文本做 set() 构造
        return len(stripped) >= 8 and stripped.startswith("=") and set(stripped) == {"="}

    def level_color(self, level: str) -> QColor:
        return (_LEVEL_COLOR_DARK if self.dark else _LEVEL_COLOR_LIGHT).get(level, QColor("#888888"))

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        size.setHeight(self.ROW_HEIGHT)
        return size

    def paint(self, painter: QPainter, option, index):
        record = index.model().record_at(index.row())
        painter.save()
        painter.setFont(self._font)
        rect: QRect = option.rect
        selected = bool(option.state & QStyle.StateFlag.State_Selected)

        if selected:
            painter.fillRect(rect, self._selected_dark if self.dark else self._selected)
        elif record is not None and record.level == LEVEL_ERROR:
            painter.fillRect(rect, self._error_bg_dark if self.dark else self._error_bg)
        elif record is not None and record.level == LEVEL_WARN:
            painter.fillRect(rect, self._warn_bg_dark if self.dark else self._warn_bg)

        if record is not None and record.level in (LEVEL_ERROR, LEVEL_WARN):
            painter.fillRect(QRect(rect.left(), rect.top(), 3, rect.height()), self.level_color(record.level))

        # 刮削任务的分隔行 (👇👇👇 / ====) 画一条上边框, 便于在长日志里定位任务边界
        if record is not None and self._is_separator(record.text):
            painter.setPen(self._separator_dark if self.dark else self._separator)
            painter.drawLine(rect.left() + 8, rect.top(), rect.right() - 4, rect.top())

        if selected:
            painter.setPen(QColor("#ffffff"))
        elif index.column() == 1 and record is not None:
            painter.setPen(self.level_color(record.level))
        else:
            painter.setPen(QColor("#e6edf3") if self.dark else QColor("#24292f"))

        text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        if index.column() == 3 and record is not None and record.text.strip().startswith("👇"):
            # 原文是 50 个👇 的分隔行, 表格里换成固定文案, 避免占满整行且更易定位
            text = "▶  新的刮削任务"
        metrics = QFontMetrics(self._font)
        available = max(0, rect.width() - 12)
        painter.drawText(
            rect.adjusted(8, 0, -4, 0),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            metrics.elidedText(text, Qt.TextElideMode.ElideRight, available),
        )
        painter.restore()


class LogView(QWidget):
    """一个完整的日志面板: 工具条 + 虚拟化表格 + 新日志浮标。"""

    # 单次刷新最多插入的行数: 长时间后台后积压的记录分多帧消费, 避免卡住主线程
    MAX_PULL_PER_TICK = 5000
    # 载入完整日志时每帧解析的行数
    LOAD_ROWS_PER_TICK = 5000

    def __init__(self, channel: str = CHANNEL_MAIN, parent=None, *, show_toolbar: bool = True, hub=None):
        super().__init__(parent)
        self.channel = channel
        self._hub = hub if hub is not None else log_hub
        self._last_seq = -1
        self._dropped_seen = 0
        self._pending_new = 0
        self._level_floor = 0
        self._keyword = ""
        self._follow = True
        self._log_dir: Path | None = None
        self._enabled = True
        self._sink = None
        # 分页浏览状态: 关闭时走内存实时流, 打开时只持有磁盘上的一页
        self._page_mode = False
        self._page_index = 0
        # 每页行数: 三万行约 50ms 读完并解析, 翻页时不会有明显停顿
        self._page_size = 30_000
        self._total_lines = 0
        self._search_hits: list[int] = []

        self.model = LogTableModel(self)
        self.delegate = LogItemDelegate(self)
        self.table = QTableView(self)
        self.table.setObjectName("tableView_log")
        self.table.setModel(self.model)
        self.table.setItemDelegate(self.delegate)
        self.table.setWordWrap(False)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(LogItemDelegate.ROW_HEIGHT)
        self.table.verticalHeader().setMinimumSectionSize(LogItemDelegate.ROW_HEIGHT)
        self.table.horizontalHeader().setHighlightSections(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 70)
        self.table.setColumnWidth(1, 56)
        self.table.setColumnWidth(2, 104)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)
        self.table.doubleClicked.connect(self._open_link_at)

        self.jump_button = QPushButton("", self.table)
        self.jump_button.setObjectName("pushButton_log_jump")
        self.jump_button.hide()
        self.jump_button.clicked.connect(self._jump_to_bottom)

        self.level_combo = None
        self.search_edit = None
        self.follow_check = None
        self.load_button = None
        self._status_label = None
        self.toolbar = self._build_toolbar() if show_toolbar else None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        if self.toolbar is not None:
            layout.addWidget(self.toolbar)
        layout.addWidget(self.table, 1)
        self.page_bar = self._build_page_bar()
        layout.addWidget(self.page_bar)
        self.page_bar.hide()

        # 过滤输入做 250ms 防抖, 避免每个字符都重建十万行视图
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(250)
        self._filter_timer.timeout.connect(self.refresh)

        self.timer = QTimer(self)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self.pull)
        self.timer.start()

    # region 构建
    def _build_toolbar(self) -> QWidget:
        bar = QWidget(self)
        bar.setObjectName("widget_log_toolbar")
        bar.setFixedHeight(30)
        row = QHBoxLayout(bar)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)

        self.level_combo = QComboBox(bar)
        self.level_combo.setObjectName("comboBox_log_level")
        for label, _rank in _FILTER_OPTIONS:
            self.level_combo.addItem(label)
        self.level_combo.setFixedWidth(92)
        self.level_combo.currentIndexChanged.connect(self._on_filter_changed)

        self.search_edit = QLineEdit(bar)
        self.search_edit.setObjectName("lineEdit_log_search")
        self.search_edit.setPlaceholderText("搜索关键字 / 番号")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setFixedWidth(180)
        self.search_edit.textChanged.connect(self._on_search_changed)
        self.search_edit.returnPressed.connect(self._global_search)

        self.follow_check = QCheckBox("自动跟随", bar)
        self.follow_check.setObjectName("checkBox_log_follow")
        self.follow_check.setChecked(True)
        self.follow_check.toggled.connect(self._on_follow_toggled)

        self.clear_button = QPushButton("清空视图", bar)
        self.clear_button.setObjectName("pushButton_log_clear")
        self.clear_button.setFixedWidth(72)
        self.clear_button.clicked.connect(self.clear_view)

        self.folder_button = QPushButton("日志目录", bar)
        self.folder_button.setObjectName("pushButton_log_folder")
        self.folder_button.setFixedWidth(72)
        self.folder_button.clicked.connect(self._open_log_dir)

        self.load_button = QPushButton("浏览全部", bar)
        self.load_button.setObjectName("pushButton_log_load")
        self.load_button.setFixedWidth(72)
        self.load_button.setToolTip("按页浏览本次运行写入磁盘的全部日志, 可翻到任意位置")
        self.load_button.setEnabled(False)
        self.load_button.clicked.connect(self.browse_all)

        self._status_label = QLabel("", bar)
        self._status_label.setObjectName("label_log_status")

        row.addWidget(self.level_combo)
        row.addWidget(self.search_edit)
        row.addWidget(self.follow_check)
        row.addWidget(self.clear_button)
        row.addWidget(self.folder_button)
        row.addWidget(self.load_button)
        row.addStretch(1)
        row.addWidget(self._status_label)
        return bar

    def _build_page_bar(self) -> QWidget:
        """分页浏览条: 只在「浏览全部」模式下出现, 实时模式不占高度。"""
        bar = QWidget(self)
        bar.setObjectName("widget_log_pagebar")
        bar.setFixedHeight(26)
        row = QHBoxLayout(bar)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)

        self.first_button = QPushButton("首页", bar)
        self.first_button.setObjectName("pushButton_log_first")
        self.first_button.setFixedWidth(44)
        self.first_button.clicked.connect(lambda: self._load_page(0))

        self.prev_button = QPushButton("上页", bar)
        self.prev_button.setObjectName("pushButton_log_prev")
        self.prev_button.setFixedWidth(44)
        self.prev_button.clicked.connect(lambda: self._load_page(self._page_index - 1))

        self.page_label = QLabel("第 1 / 1 页", bar)
        self.page_label.setObjectName("label_log_page")
        self.page_label.setFixedWidth(96)
        self.page_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.next_button = QPushButton("下页", bar)
        self.next_button.setObjectName("pushButton_log_next")
        self.next_button.setFixedWidth(44)
        self.next_button.clicked.connect(lambda: self._load_page(self._page_index + 1))

        self.last_button = QPushButton("末页", bar)
        self.last_button.setObjectName("pushButton_log_last")
        self.last_button.setFixedWidth(44)
        self.last_button.clicked.connect(lambda: self._load_page(self._total_pages() - 1))

        self.goto_edit = QLineEdit(bar)
        self.goto_edit.setObjectName("lineEdit_log_goto")
        self.goto_edit.setPlaceholderText("跳转行号")
        self.goto_edit.setFixedWidth(88)
        self.goto_edit.returnPressed.connect(self._on_goto_line)

        self.live_button = QPushButton("回到实时", bar)
        self.live_button.setObjectName("pushButton_log_live")
        self.live_button.setFixedWidth(76)
        self.live_button.clicked.connect(self.back_to_live)

        self.hit_label = QLabel("", bar)
        self.hit_label.setObjectName("label_log_hits")

        row.addWidget(self.first_button)
        row.addWidget(self.prev_button)
        row.addWidget(self.page_label)
        row.addWidget(self.next_button)
        row.addWidget(self.last_button)
        row.addWidget(self.goto_edit)
        row.addWidget(self.live_button)
        row.addWidget(self.hit_label)
        row.addStretch(1)
        return bar

    # endregion

    # region 外部接口
    def set_log_dir(self, path: Path | str | None) -> None:
        self._log_dir = Path(path) if path else None

    def set_log_sink(self, sink) -> None:
        """注入本次运行的日志文件 sink, 用于分页浏览完整日志。"""
        if self._page_mode:
            self.back_to_live()
        self._sink = sink
        if self.load_button is not None:
            self.load_button.setEnabled(sink is not None)

    def set_enabled(self, enabled: bool) -> None:
        """配置关闭某类日志时停止消费, 避免把明细塞进视图。"""
        if self._enabled == enabled:
            return
        self._enabled = enabled
        if not enabled:
            self.back_to_live()
            self.clear_view()

    def set_dark(self, dark: bool) -> None:
        self.delegate.dark = dark
        self.table.viewport().update()

    def refresh(self) -> None:
        """过滤条件变化后重建视图: 实时模式重取内存, 分页模式重读当前页。"""
        self.model.set_filter(self._level_floor, self._keyword)
        if self._page_mode:
            self._load_page(self._page_index)
            return
        records, last, dropped = self._hub.snapshot(self.channel, -1)
        self._last_seq = last
        self._dropped_seen = dropped
        self._pending_new = 0
        self.model.reset_records(records)
        self._update_status()
        self.jump_button.hide()
        if self._follow:
            self.table.scrollToBottom()

    def clear_view(self) -> None:
        """只清空当前视图, 不移除 LogHub 中的记录与磁盘文件。"""
        if self._page_mode:
            self.back_to_live()
            return
        self.model.clear()
        self._last_seq = self._hub.channel(self.channel).last_seq
        self._pending_new = 0
        self.jump_button.hide()
        self._update_status()

    # endregion

    # region 增量拉取
    def pull(self) -> None:
        # 分页浏览的是磁盘快照, 再追加实时记录会与页内容重复并打乱顺序
        if not self._enabled or not self.isVisible() or self._page_mode:
            return
        records, last, dropped = self._hub.snapshot(self.channel, self._last_seq)
        if dropped != self._dropped_seen:
            self._dropped_seen = dropped
            self._update_status()
        if not records:
            self._last_seq = last
            return

        # 切页或长时间后台后可能积压大量记录, 分批插入避免一次卡住主线程
        if len(records) > self.MAX_PULL_PER_TICK:
            records = records[: self.MAX_PULL_PER_TICK]
        self._last_seq = records[-1].seq

        at_bottom = self._is_at_bottom()
        added = self.model.append_records(records)
        if at_bottom and self._follow:
            self.table.scrollToBottom()
        elif added:
            self._pending_new += added
            self._update_jump_button()
            self._update_status()
            return
        self._update_status()

    def _is_at_bottom(self) -> bool:
        bar = self.table.verticalScrollBar()
        return bar.value() >= bar.maximum() - 4

    def _jump_to_bottom(self) -> None:
        self.table.scrollToBottom()
        self._pending_new = 0
        self.jump_button.hide()

    def _update_jump_button(self) -> None:
        if self._pending_new <= 0:
            self.jump_button.hide()
            return
        self.jump_button.setText(f"↓ {self._pending_new} 条新日志")
        self.jump_button.adjustSize()
        self.jump_button.resize(max(120, self.jump_button.width() + 16), 26)
        self.jump_button.move(self.table.width() - self.jump_button.width() - 28, self.table.height() - 40)
        self.jump_button.raise_()
        self.jump_button.show()

    def _update_status(self) -> None:
        if self._status_label is None:
            return
        total = self.model.rowCount()
        if self._page_mode:
            self._status_label.setText(f"第 {self._page_index + 1}/{self._total_pages()} 页 · 共 {self._total_lines:,} 条")
            self._status_label.setToolTip("正在浏览磁盘上的完整日志, 实时日志暂不追加")
            return
        dropped = self._hub.stats(self.channel)["dropped"]
        text = f"{total:,} 条"
        if dropped:
            text += f" · 已省略 {dropped:,} 条早期日志"
        self._status_label.setText(text)

    # endregion

    # region 分页浏览
    def _total_pages(self) -> int:
        return max(1, (self._total_lines + self._page_size - 1) // self._page_size)

    def browse_all(self) -> None:
        """进入分页模式, 浏览本次运行写入磁盘的全部日志。

        模型只持有当前页, 因此内存占用与日志总量无关: 三百万行也只是换一页读一页。
        """
        if self._sink is None:
            return
        try:
            self._sink.flush()
        except Exception:
            pass
        total = self._sink.count_lines(self.channel)
        if total <= 0:
            if self._status_label is not None:
                self._status_label.setText("暂无落盘日志")
            return
        self._page_mode = True
        self._total_lines = total
        self._search_hits = []
        self._pending_new = 0
        self.jump_button.hide()
        self.page_bar.show()
        self.load_button.setEnabled(False)
        if self.follow_check is not None:
            self.follow_check.setEnabled(False)
        self.hit_label.setText("")
        # 分页是全量浏览: 级别过滤若只作用于当前页, 页码与跳转行号都会失真,
        # 所以这里关掉它, 定位交给「搜索」。
        self._level_floor = 0
        if self.level_combo is not None:
            self.level_combo.setEnabled(False)
        self.model.set_filter(0, "")
        self._load_page(self._total_pages() - 1)

    def back_to_live(self) -> None:
        """退出分页, 回到内存实时流并恢复跟随。"""
        if not self._page_mode:
            return
        self._page_mode = False
        self._search_hits = []
        self.page_bar.hide()
        self.load_button.setEnabled(self._sink is not None)
        if self.follow_check is not None:
            self.follow_check.setEnabled(True)
        if self.level_combo is not None:
            self.level_combo.setEnabled(True)
            self._level_floor = _FILTER_OPTIONS[max(0, self.level_combo.currentIndex())][1]
        self.hit_label.setText("")
        self.model.set_page([], 0, 0)
        self.refresh()

    def _load_page(self, index: int) -> None:
        if not self._page_mode or self._sink is None:
            return
        pages = self._total_pages()
        index = max(0, min(index, pages - 1))
        start = index * self._page_size
        records = self._sink.read_page(start, self._page_size, self.channel)
        # 进入分页后后台仍在落盘, 末页可能读到新追加的行; 按快照总行数裁掉, 保证页码稳定
        room = self._total_lines - start
        if room >= 0 and len(records) > room:
            records = records[:room]
        self._page_index = index
        self.model.set_page(records, start, self._total_lines)
        self._update_page_bar()
        self._update_status()
        if index >= pages - 1:
            self.table.scrollToBottom()
        else:
            self.table.scrollToTop()
        self.goto_edit.clear()

    def _update_page_bar(self) -> None:
        pages = self._total_pages()
        self.page_label.setText(f"第 {self._page_index + 1} / {pages} 页")
        has_prev = self._page_index > 0
        has_next = self._page_index < pages - 1
        self.first_button.setEnabled(has_prev)
        self.prev_button.setEnabled(has_prev)
        self.next_button.setEnabled(has_next)
        self.last_button.setEnabled(has_next)

    def _on_goto_line(self) -> None:
        raw = self.goto_edit.text().strip().replace(",", "")
        if not raw.isdigit() or self._sink is None or self._total_lines <= 0:
            return
        line = min(max(0, int(raw) - 1), self._total_lines - 1)  # 用户按 1 起数
        self._load_page(line // self._page_size)
        self._scroll_to_offset(line - self._page_index * self._page_size)

    def _scroll_to_offset(self, offset: int) -> None:
        if 0 <= offset < self.model.rowCount():
            self.table.scrollTo(self.model.index(offset, 3), QAbstractItemView.ScrollHint.PositionAtCenter)

    def _global_search(self) -> None:
        """分页模式下按字节扫描全部日志, 跳到第一个命中所在的页。"""
        keyword = self.search_edit.text().strip() if self.search_edit is not None else ""
        if not self._page_mode or self._sink is None or not keyword:
            return
        try:
            self._sink.flush()
        except Exception:
            pass
        hits = self._sink.search(keyword, self.channel, limit=5000)
        self._search_hits = hits
        if not hits:
            self.hit_label.setText("无匹配")
            return
        self.hit_label.setText(f"命中 {len(hits):,} 处 · 首个在第 {hits[0] + 1:,} 行")
        self._load_page(hits[0] // self._page_size)
        self._scroll_to_offset(hits[0] - self._page_index * self._page_size)

    def load_full_log(self) -> None:
        """兼容旧入口: 等价于「浏览全部」。"""
        self.browse_all()

    # endregion

    # region 交互
    def _on_filter_changed(self) -> None:
        if self.level_combo is not None:
            self._level_floor = _FILTER_OPTIONS[max(0, self.level_combo.currentIndex())][1]
        self._filter_timer.start()

    def _on_search_changed(self) -> None:
        if self.search_edit is not None:
            self._keyword = self.search_edit.text().strip().lower()
        if self._page_mode:
            # 分页模式的搜索是「回车触发的全局扫描」, 不做逐字符过滤
            return
        self._filter_timer.start()

    def _on_follow_toggled(self, checked: bool) -> None:
        self._follow = checked
        if checked:
            self._jump_to_bottom()

    def _open_link_at(self, index: QModelIndex) -> None:
        record = self.model.record_at(index.row())
        if record is None:
            return
        match = _URL_RE.search(record.text)
        if match:
            webbrowser.open(match.group(0))
        else:
            QGuiApplication.clipboard().setText(record.text)

    def _show_context_menu(self, pos) -> None:
        index = self.table.indexAt(pos)
        record = self.model.record_at(index.row()) if index.isValid() else None
        menu = QMenu(self)

        copy_row = menu.addAction("复制此行")
        copy_selected = menu.addAction("复制选中行")
        copy_all = menu.addAction("复制全部可见")
        menu.addSeparator()
        open_link = menu.addAction("打开链接")
        open_link.setEnabled(bool(record and _URL_RE.search(record.text)))
        menu.addSeparator()
        clear_action = menu.addAction("清空视图")

        action = menu.exec(self.table.viewport().mapToGlobal(pos))
        if action is None:
            return
        if action is copy_row and record is not None:
            QGuiApplication.clipboard().setText(record.text)
        elif action is copy_selected:
            self._copy_selected()
        elif action is copy_all:
            self._copy_all()
        elif action is open_link and record is not None:
            self._open_link_at(index)
        elif action is clear_action:
            self.clear_view()

    def _copy_selected(self) -> None:
        rows = sorted({index.row() for index in self.table.selectionModel().selectedRows()})
        lines = [record.text for record in (self.model.record_at(row) for row in rows) if record]
        if lines:
            QGuiApplication.clipboard().setText("\n".join(lines))

    def _copy_all(self) -> None:
        lines = [record.text for record in (self.model.record_at(row) for row in range(self.model.rowCount())) if record]
        if lines:
            QGuiApplication.clipboard().setText("\n".join(lines))

    def _open_log_dir(self) -> None:
        if self._log_dir is None:
            return
        path = str(self._log_dir)
        os.makedirs(path, exist_ok=True)
        try:
            if sys.platform == "win32":
                os.startfile(path)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except OSError:
            pass

    # endregion

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.jump_button.isVisible():
            self.jump_button.move(self.table.width() - self.jump_button.width() - 28, self.table.height() - 40)
