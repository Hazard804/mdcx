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
import time
import webbrowser
import zlib
from pathlib import Path

from PyQt6.QtCore import QAbstractTableModel, QModelIndex, QRect, Qt, QTimer
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QGuiApplication, QKeySequence, QPainter, QPalette, QShortcut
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

# 任务色: 按来源番号稳定分配, 让并发刮削时交错的行能靠颜色归组。
# 只用于「来源」列, 不参与级别语义 (级别仍由色条与底色表达)。
_TASK_COLOR_LIGHT = (
    QColor("#0969da"),
    QColor("#1a7f78"),
    QColor("#8250df"),
    QColor("#bf3989"),
    QColor("#bc4c00"),
    QColor("#2f855a"),
    QColor("#a0416d"),
    QColor("#57606a"),
)
_TASK_COLOR_DARK = (
    QColor("#58a6ff"),
    QColor("#39c5bb"),
    QColor("#bc8cff"),
    QColor("#ff7bda"),
    QColor("#f0883e"),
    QColor("#4cc38a"),
    QColor("#ff9ecb"),
    QColor("#8b949e"),
)


def task_color_index(source: str) -> int:
    """把番号映射到固定的色槽。

    用 crc32 而不是内置 hash: 后者在 Python 里带进程级随机化,
    同一份日志两次打开会变颜色, 反而干扰记忆。
    """
    if not source:
        return -1
    return zlib.crc32(source.encode("utf-8", "replace")) % len(_TASK_COLOR_LIGHT)


def _compact_count(count: int) -> str:
    """状态栏用的紧凑计数: 12.3 万比 123,456 更省横向空间。"""
    if count >= 10_000:
        return f"{count / 10_000:.1f} 万"
    return f"{count:,}"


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
        self._hover = QColor("#eef2f7")
        self._hover_dark = QColor("#222c37")

    @staticmethod
    def _is_separator(text: str) -> bool:
        stripped = text.strip()
        if stripped.startswith("👇"):
            return True
        # 先用 startswith 挡掉绝大多数行, 避免对长文本做 set() 构造
        return len(stripped) >= 8 and stripped.startswith("=") and set(stripped) == {"="}

    def level_color(self, level: str) -> QColor:
        return (_LEVEL_COLOR_DARK if self.dark else _LEVEL_COLOR_LIGHT).get(level, QColor("#888888"))

    def task_color(self, source: str) -> QColor | None:
        """来源番号对应的任务色; 无来源时返回 None 交给调用方走默认色。"""
        index = task_color_index(source)
        if index < 0:
            return None
        return (_TASK_COLOR_DARK if self.dark else _TASK_COLOR_LIGHT)[index]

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
        elif option.state & QStyle.StateFlag.State_MouseOver:
            # 悬停给出淡底, 长日志里更容易跟住当前行
            painter.fillRect(rect, self._hover_dark if self.dark else self._hover)
        elif record is not None and record.level == LEVEL_ERROR:
            painter.fillRect(rect, self._error_bg_dark if self.dark else self._error_bg)
        elif record is not None and record.level == LEVEL_WARN:
            painter.fillRect(rect, self._warn_bg_dark if self.dark else self._warn_bg)

        if record is not None and record.level in (LEVEL_ERROR, LEVEL_WARN) and index.column() == 0:
            # 只画在首列, 否则每个单元格各画一条, 一行会出现四根色条
            painter.fillRect(QRect(rect.left(), rect.top(), 3, rect.height()), self.level_color(record.level))

        # 刮削任务的分隔行 (👇👇👇 / ====) 画一条上边框, 便于在长日志里定位任务边界
        if record is not None and self._is_separator(record.text):
            painter.setPen(self._separator_dark if self.dark else self._separator)
            # 首列左侧留白, 中间列不加内缩, 让线跨列连成一条
            left = rect.left() + (8 if index.column() == 0 else 0)
            right = rect.right() - (4 if index.column() == index.model().columnCount() - 1 else 0)
            painter.drawLine(left, rect.top(), right, rect.top())

        # 「来源」列: 左侧画任务色竖条, 并发时同番号的行靠颜色归组。
        # 只在这一列画, 否则一行会重复出现四条色带。
        if index.column() == 2 and record is not None and record.source:
            color = self.task_color(record.source)
            if color is not None:
                painter.fillRect(QRect(rect.left() + 2, rect.top() + 3, 2, rect.height() - 6), color)

        if selected:
            painter.setPen(QColor("#ffffff"))
        elif index.column() == 1 and record is not None:
            painter.setPen(self.level_color(record.level))
        elif index.column() == 2 and record is not None and record.source:
            task_pen = self.task_color(record.source)
            if task_pen is not None:
                painter.setPen(task_pen)
        else:
            painter.setPen(QColor("#e6edf3") if self.dark else QColor("#24292f"))

        text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        if index.column() == 3 and record is not None:
            stripped = record.text.strip()
            if stripped.startswith("👇"):
                # 原文是 50 个👇 的分隔行, 表格里换成固定文案, 避免占满整行且更易定位
                text = "▶  新的刮削任务"
            elif len(stripped) >= 8 and set(stripped) == {"="}:
                # 纯等号分隔行: 内容留空, 只显示上面画出的那条线
                text = ""
        metrics = QFontMetrics(self._font)
        available = max(0, rect.width() - 12)
        painter.drawText(
            rect.adjusted(8, 0, -4, 0),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            metrics.elidedText(text, Qt.TextElideMode.ElideRight, available),
        )
        painter.restore()


class LogTableView(QTableView):
    """日志表格: 空态提示 + 滚到页边继续翻页。"""

    # 翻页冷却: 触摸板的惯性滚动会连发多个 wheel 事件, 不加冷却会一次翻好几页
    FLIP_COOLDOWN = 0.25

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.empty_title = "暂无日志"
        self.empty_hint = ""
        # 由 LogView 注入: 滚到页首/页尾时调用, 返回是否真的翻了页
        self.edge_handler = None
        self._last_flip = 0.0

    def set_empty_state(self, title: str, hint: str = "") -> None:
        if (title, hint) == (self.empty_title, self.empty_hint):
            return
        self.empty_title = title
        self.empty_hint = hint
        self.viewport().update()

    def wheelEvent(self, event):
        bar = self.verticalScrollBar()
        delta = event.angleDelta().y()
        # 只有「已经贴在页边还继续滚」才翻页, 页内有内容时保持原生的平滑滚动
        if bar.maximum() > 0 and self.edge_handler is not None and delta:
            at_top = bar.value() <= 0
            at_bottom = bar.value() >= bar.maximum()
            if (delta > 0 and at_top) or (delta < 0 and at_bottom):
                now = time.monotonic()
                if now - self._last_flip >= self.FLIP_COOLDOWN and self.edge_handler(-1 if delta > 0 else 1):
                    self._last_flip = now
                    event.accept()
                    return
        super().wheelEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        model = self.model()
        if (model is not None and model.rowCount() > 0) or not self.empty_title:
            return
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        rect = self.viewport().rect()
        title_font = QFont(self.font())
        title_font.setPointSize(max(10, title_font.pointSize() + 1))
        color = self.palette().color(QPalette.ColorRole.PlaceholderText)
        hint_color = QColor(color)
        hint_color.setAlpha(170)

        title_rect = QRect(rect.left(), rect.center().y() - 28, rect.width(), 22)
        painter.setFont(title_font)
        painter.setPen(color)
        painter.drawText(title_rect, Qt.AlignmentFlag.AlignCenter, self.empty_title)
        if self.empty_hint:
            painter.setFont(self.font())
            painter.setPen(hint_color)
            painter.drawText(
                QRect(rect.left(), rect.center().y() - 2, rect.width(), 18),
                Qt.AlignmentFlag.AlignCenter,
                self.empty_hint,
            )
        painter.end()


class LogView(QWidget):
    """一个完整的日志面板: 工具条 + 虚拟化表格 + 新日志浮标。"""

    # 单次刷新最多插入的行数: 长时间后台后积压的记录分多帧消费, 避免卡住主线程
    MAX_PULL_PER_TICK = 5000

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
        # 用户滚离底部导致实际上暂停跟随 (复选框仍然是勾选状态)
        self._paused = False
        self._log_dir: Path | None = None
        self._enabled = True
        self._sink = None
        # 用户点过「清空视图」: 空表是因为清空, 不是因为没有日志
        self._cleared = False
        # 进入分页前用户选的级别筛选, 退出分页时还原
        self._saved_filter_index = 0
        # 分页浏览状态: 关闭时走内存实时流, 打开时只持有磁盘上的一页
        self._page_mode = False
        self._page_index = 0
        # 每页行数: 三万行约 50ms 读完并解析, 翻页时不会有明显停顿
        self._page_size = 30_000
        self._total_lines = 0
        self._search_hits: list[int] = []

        self.model = LogTableModel(self)
        self.delegate = LogItemDelegate(self)
        self.table = LogTableView(self)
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
        # 表头不做排序, 去掉可点击的手型反馈, 免得用户以为点它会有反应
        self.table.horizontalHeader().setSectionsClickable(False)
        self.table.edge_handler = self._on_table_edge
        self.table.verticalScrollBar().valueChanged.connect(self._on_scrolled)

        self.jump_button = QPushButton("", self.table)
        self.jump_button.setObjectName("pushButton_log_jump")
        # 不抢焦点: 点击若让按钮获得焦点, 表格的行布局会失效, 此刻 scrollToBottom()
        # 读到的滚动范围还是 0, 结果反而滚到最顶部
        self.jump_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.jump_button.setToolTip("回到最新日志, 并继续自动跟随")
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

        # 行高是延迟计算的, 插入记录或控件显隐后 scrollToBottom 会读到旧的滚动范围,
        # 用这个 0 间隔定时器在下一轮事件循环里把视图真正对齐到底部
        self._settle_timer = QTimer(self)
        self._settle_timer.setSingleShot(True)
        self._settle_timer.setInterval(0)
        self._settle_timer.timeout.connect(self._settle_at_bottom)

        self.timer = QTimer(self)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self.pull)
        self.timer.start()

        # 键盘: Ctrl+F 定位搜索, Ctrl+C 复制选中行, Esc 清搜索 / 退出分页
        QShortcut(
            QKeySequence.StandardKey.Find, self, context=Qt.ShortcutContext.WidgetWithChildrenShortcut
        ).activated.connect(self._focus_search)
        QShortcut(
            QKeySequence.StandardKey.Copy, self.table, context=Qt.ShortcutContext.WidgetShortcut
        ).activated.connect(self._copy_selected)
        QShortcut(
            QKeySequence(Qt.Key.Key_Escape), self, context=Qt.ShortcutContext.WidgetWithChildrenShortcut
        ).activated.connect(self._on_escape)

        self._update_status()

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
        self.search_edit.setToolTip("输入即筛选（Ctrl+F 定位到这里）; 分页浏览时按回车全文搜索")
        self.search_edit.textChanged.connect(self._on_search_changed)
        self.search_edit.returnPressed.connect(self._global_search)

        self.follow_check = QCheckBox("自动跟随", bar)
        self.follow_check.setObjectName("checkBox_log_follow")
        self.follow_check.setChecked(True)
        self.follow_check.setToolTip("新日志到达时自动滚到底部; 往上翻阅时会自动暂停, 滚回底部即恢复")
        self.follow_check.toggled.connect(self._on_follow_toggled)

        self.clear_button = QPushButton("清空视图", bar)
        self.clear_button.setObjectName("pushButton_log_clear")
        self.clear_button.setFixedWidth(72)
        self.clear_button.setToolTip("只清空当前窗口的显示, 已保存的日志文件不受影响")
        self.clear_button.clicked.connect(self.clear_view)

        self.folder_button = QPushButton("日志目录", bar)
        self.folder_button.setObjectName("pushButton_log_folder")
        self.folder_button.setFixedWidth(72)
        self.folder_button.setToolTip("打开日志文件夹, 可查看本次运行的全部日志文件")
        self.folder_button.clicked.connect(self._open_log_dir)

        self.load_button = QPushButton("浏览全部", bar)
        self.load_button.setObjectName("pushButton_log_load")
        self.load_button.setFixedWidth(72)
        self.load_button.setToolTip("按页浏览本次运行写入磁盘的全部日志, 可翻到任意位置")
        self.load_button.setEnabled(False)
        self.load_button.clicked.connect(self.browse_all)

        self._status_label = QLabel("", bar)
        self._status_label.setObjectName("label_log_status")
        self._status_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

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
            self.load_button.setToolTip(
                "按页浏览本次运行写入磁盘的全部日志, 可翻到任意位置"
                if sink is not None
                else "需要开启「设置」-「保存日志」才能回看完整日志"
            )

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
        self._cleared = False
        self.model.reset_records(records)
        self._update_status()
        self.jump_button.hide()
        if self._follow:
            self._scroll_to_latest()

    def clear_view(self) -> None:
        """只清空当前视图, 不移除 LogHub 中的记录与磁盘文件。"""
        if self._page_mode:
            self.back_to_live()
            return
        self.model.clear()
        self._last_seq = self._hub.channel(self.channel).last_seq
        self._pending_new = 0
        self._cleared = True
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
            self._scroll_to_latest()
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
        """回到最新日志, 并把「自动跟随」一并恢复。

        用户点这个浮标就是想看新的了, 若还保持关闭跟随, 下一批日志又会停住,
        于是浮标反复出现, 看起来像坏了。
        """
        self._pending_new = 0
        self.jump_button.hide()
        self._paused = False
        if not self._follow:
            self._follow = True
            if self.follow_check is not None:
                self.follow_check.blockSignals(True)
                self.follow_check.setChecked(True)
                self.follow_check.blockSignals(False)
        self._scroll_to_latest()

    def _on_scrolled(self) -> None:
        """滚动位置变化: 同步「暂停跟随」状态, 回到底部时清掉积压计数。"""
        if self._page_mode:
            return
        paused = not self._is_at_bottom()
        if paused != self._paused:
            self._paused = paused
            self._update_status()
        if not paused and self._pending_new:
            self._pending_new = 0
            self.jump_button.hide()
            self._update_status()

    def _on_table_edge(self, direction: int) -> bool:
        """滚到页首/页尾继续滚时翻页; 返回是否真的翻了。"""
        if not self._page_mode:
            return False
        if direction < 0 and self._page_index > 0:
            self._load_page(self._page_index - 1, anchor="bottom")
            return True
        if direction > 0 and self._page_index < self._total_pages() - 1:
            self._load_page(self._page_index + 1, anchor="top")
            return True
        return False

    def _focus_search(self) -> None:
        if self.search_edit is not None:
            self.search_edit.setFocus()
            self.search_edit.selectAll()

    def _on_escape(self) -> None:
        if self.search_edit is not None and self.search_edit.hasFocus() and self.search_edit.text():
            self.search_edit.clear()
            return
        if self._page_mode:
            self.back_to_live()

    def _scroll_to_latest(self) -> None:
        """滚到最新一行。

        ``scrollToBottom()`` 依赖「行布局已经算完」: 刚插入一批记录、或按钮显隐让布局
        失效时, 它读到的滚动范围还是 0, 会直接停在顶部。所以先滚一次, 再由下一轮事件
        循环按真实范围补齐。
        """
        self.table.scrollToBottom()
        self._settle_timer.start()

    def _settle_at_bottom(self) -> None:
        # 用户在等待期间滚上去了 (出现了新日志计数), 就不要把人拽回来
        if self._page_mode or self._pending_new > 0:
            return
        bar = self.table.verticalScrollBar()
        if bar.maximum() > 0 and bar.value() != bar.maximum():
            bar.setValue(bar.maximum())

    def _update_jump_button(self) -> None:
        if self._pending_new <= 0:
            self.jump_button.hide()
            return
        self.jump_button.setText(f"↓ {self._pending_new:,} 条新日志")
        self.jump_button.adjustSize()
        self.jump_button.resize(max(132, self.jump_button.width() + 16), 26)
        self._place_jump_button()
        self.jump_button.raise_()
        self.jump_button.show()

    def _place_jump_button(self) -> None:
        """浮标贴在视口右下角, 以视口为准, 不会压住滚动条。"""
        viewport = self.table.viewport()
        origin = viewport.mapTo(self.table, viewport.rect().topLeft())
        self.jump_button.move(
            origin.x() + viewport.width() - self.jump_button.width() - 12,
            origin.y() + viewport.height() - self.jump_button.height() - 12,
        )

    def _update_status(self) -> None:
        self._update_empty_state()
        if self._status_label is None:
            return
        shown = self.model.rowCount()
        if self._page_mode:
            self._status_label.setText(f"共 {self._total_lines:,} 条 · 只读快照")
            self._status_label.setToolTip("正在浏览磁盘上的完整日志, 实时日志暂不追加; 按 Esc 或「回到实时」退出")
            return
        stats = self._hub.stats(self.channel)
        active = stats.get("active", shown)
        # 工具栏宽度有限, 状态文案取紧凑写法, 细节放 tooltip
        parts = [f"{shown:,} / {active:,} 条" if (self._level_floor or self._keyword) else f"{shown:,} 条"]
        tips = [f"当前显示 {shown:,} 条, 内存中共 {active:,} 条"]
        if self._paused and self._follow:
            parts.append("暂停跟随")
            tips.append("已滚离底部, 新日志不会自动滚动; 滚回底部或点右下角浮标即可恢复")
        dropped = stats.get("dropped", 0)
        if dropped:
            parts.append(f"省略 {_compact_count(dropped)} 条")
            tips.append(f"内存环形缓冲已淘汰 {dropped:,} 条早期日志, 可点「浏览全部」从磁盘回看")
        self._status_label.setText(" · ".join(parts))
        self._status_label.setToolTip("\n".join(tips))

    def _update_empty_state(self) -> None:
        """表格为空时给一句说明, 否则用户只会看到一片空白。"""
        if self.model.rowCount() > 0:
            return
        if not self._enabled:
            self.table.set_empty_state("日志已关闭", "可在「设置」中重新开启对应日志")
        elif self._page_mode:
            self.table.set_empty_state("这一页没有记录", "")
        elif self._level_floor or self._keyword:
            self.table.set_empty_state("没有匹配的日志", "换个关键字, 或把级别切回「全部级别」")
        elif self._cleared:
            self.table.set_empty_state("视图已清空", "新日志仍会继续显示, 历史记录可在「浏览全部」里回看")
        else:
            self.table.set_empty_state("暂无日志", "开始刮削后, 日志会实时出现在这里")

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
        self._cleared = False
        self._paused = False
        self.jump_button.hide()
        self.page_bar.show()
        if self.load_button is not None:
            self.load_button.setEnabled(False)
            self.load_button.setText("浏览中…")
        if self.clear_button is not None:
            self.clear_button.setEnabled(False)
            self.clear_button.setToolTip("分页浏览的是磁盘上的完整日志, 无需清空")
        if self.follow_check is not None:
            self.follow_check.setEnabled(False)
        if self.search_edit is not None:
            self.search_edit.setPlaceholderText("搜索全部日志（回车）")
        self.hit_label.setText("")
        self.hit_label.setToolTip("分页模式是全量浏览, 逐个输入不会过滤; 按回车在磁盘日志里全文搜索")
        # 分页是全量浏览: 级别过滤若只作用于当前页, 页码与跳转行号都会失真,
        # 所以这里关掉它, 定位交给「搜索」。
        self._level_floor = 0
        if self.level_combo is not None:
            self._saved_filter_index = self.level_combo.currentIndex()
            self.level_combo.blockSignals(True)
            self.level_combo.setCurrentIndex(0)
            self.level_combo.blockSignals(False)
            self.level_combo.setEnabled(False)
            self.level_combo.setToolTip("分页浏览的是全量日志, 级别筛选暂时关闭")
        self.model.set_filter(0, "")
        self._load_page(self._total_pages() - 1)

    def back_to_live(self) -> None:
        """退出分页, 回到内存实时流并恢复跟随。"""
        if not self._page_mode:
            return
        self._page_mode = False
        self._search_hits = []
        self.page_bar.hide()
        if self.load_button is not None:
            self.load_button.setEnabled(self._sink is not None)
            self.load_button.setText("浏览全部")
        if self.clear_button is not None:
            self.clear_button.setEnabled(True)
            self.clear_button.setToolTip("只清空当前窗口的显示, 已保存的日志文件不受影响")
        if self.search_edit is not None:
            self.search_edit.setPlaceholderText("搜索关键字 / 番号")
        if self.follow_check is not None:
            self.follow_check.setEnabled(True)
        if self.level_combo is not None:
            self.level_combo.setEnabled(True)
            self.level_combo.setToolTip("")
            self.level_combo.blockSignals(True)
            self.level_combo.setCurrentIndex(self._saved_filter_index)
            self.level_combo.blockSignals(False)
            self._level_floor = _FILTER_OPTIONS[max(0, self.level_combo.currentIndex())][1]
        self.hit_label.setText("")
        self.hit_label.setToolTip("")
        self.model.set_page([], 0, 0)
        self.refresh()
        # 回到实时就是回来看最新的, 不管之前跟随是否关着
        self._scroll_to_latest()

    def _load_page(self, index: int, anchor: str = "auto") -> None:
        """加载某一页。

        ``anchor`` 决定加载后停在哪一端: ``auto`` 在末页贴底、其余页贴顶;
        滚轮翻页时显式指定, 让内容视觉上是连续的。
        """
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
        if anchor == "bottom" or (anchor == "auto" and index >= pages - 1):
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
        if not raw.isdigit():
            self.hit_label.setText(f"请输入 1 – {self._total_lines:,} 的行号")
            return
        if self._sink is None or self._total_lines <= 0:
            return
        number = int(raw)
        line = min(max(0, number - 1), self._total_lines - 1)  # 用户按 1 起数
        self._load_page(line // self._page_size)
        self._scroll_to_offset(line - self._page_index * self._page_size)
        if number != line + 1:
            self.hit_label.setText(f"已跳到第 {line + 1:,} 行（原输入 {number:,} 超出范围）")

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
            # 分页模式的搜索是「回车触发的全局扫描」, 不做逐字符过滤;
            # 但要让用户知道输入已经生效在等回车, 否则看着像输入框坏了
            self.hit_label.setText("按回车在全文中搜索" if self._keyword else "")
            return
        self._filter_timer.start()

    def _on_follow_toggled(self, checked: bool) -> None:
        self._follow = checked
        if checked:
            self._jump_to_bottom()

    def _open_link_at(self, index: QModelIndex) -> None:
        """双击打开行内链接; 没有链接就什么都不做。

        以前这里会顺手把整行写进剪贴板, 用户完全不知情, 反而覆盖掉正要粘贴的内容。
        """
        record = self.model.record_at(index.row())
        if record is None:
            return
        match = _URL_RE.search(record.text)
        if match:
            webbrowser.open(match.group(0))

    def _show_context_menu(self, pos) -> None:
        index = self.table.indexAt(pos)
        record = self.model.record_at(index.row()) if index.isValid() else None
        has_selection = bool(self.table.selectionModel().selectedRows())
        menu = QMenu(self)

        copy_row = menu.addAction("复制此行")
        copy_row.setEnabled(record is not None)
        copy_selected = menu.addAction("复制选中行")
        copy_selected.setEnabled(has_selection)
        copy_all = menu.addAction("复制全部（本页）" if self._page_mode else "复制全部可见")
        copy_all.setEnabled(self.model.rowCount() > 0)
        menu.addSeparator()
        open_link = menu.addAction("打开链接")
        open_link.setEnabled(bool(record and _URL_RE.search(record.text)))
        menu.addSeparator()
        clear_action = menu.addAction("清空视图")
        # 分页浏览的是磁盘快照, 清空它没有意义
        clear_action.setEnabled(self.model.rowCount() > 0 and not self._page_mode)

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
        if not rows:
            # 没选中时按当前行复制, 比什么都不做更符合直觉
            current = self.table.currentIndex()
            rows = [current.row()] if current.isValid() else []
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
            self._place_jump_button()
