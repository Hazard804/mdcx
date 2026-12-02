"""配置项搜索面板.

配置页有 12 个标签页、150 多个字段, 原先只能靠翻页用肉眼找. 这里提供一个
`Ctrl+F` 唤出的浮层: 输入关键字实时列出命中的配置项及所属页面, 回车跳转并高亮。

只做「查找与定位」, 不负责读写配置值 —— 值仍由各控件自己保存。
"""

from PyQt6.QtCore import QEvent, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QPalette
from PyQt6.QtWidgets import (
    QDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
)

from mdcx.config.schema import FieldMatch, search_fields

# 单条结果的高度: 两行(标题 + 说明) / 一行
ITEM_HEIGHT = 52
COMPACT_ITEM_HEIGHT = 32


class ConfigSearchDialog(QDialog):
    """配置项搜索浮层.

    信号:
        field_selected: 用户选中某项时发出, 携带 `FieldMatch`, 由调用方负责跳转.
    """

    field_selected = pyqtSignal(object)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setModal(True)
        self.setObjectName("configSearchDialog")
        self.setMinimumWidth(560)
        self.setMaximumHeight(460)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 10)
        layout.setSpacing(8)

        self.edit = QLineEdit(self)
        self.edit.setObjectName("configSearchInput")
        self.edit.setPlaceholderText("搜索配置项：名称、说明或所在页面")
        self.edit.setMinimumHeight(38)
        self.edit.textChanged.connect(self._refresh)
        self.edit.installEventFilter(self)
        layout.addWidget(self.edit)

        self.results = QListWidget(self)
        self.results.setObjectName("configSearchResults")
        self.results.setWordWrap(True)
        self.results.itemActivated.connect(self._activate_current)
        self.results.itemClicked.connect(self._activate_current)
        layout.addWidget(self.results, 1)

        self.hint = QLabel("↑↓ 选择 · Enter 跳转 · Esc 关闭", self)
        self.hint.setObjectName("configSearchHint")
        self.hint.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.hint)

        self.setStyleSheet(self._build_style())

    def _build_style(self) -> str:
        """跟随当前调色板取色, 明暗主题都能用."""
        palette = self.palette()
        window = palette.color(QPalette.ColorRole.Window).name()
        base = palette.color(QPalette.ColorRole.Base).name()
        text = palette.color(QPalette.ColorRole.WindowText).name()
        mid = palette.color(QPalette.ColorRole.Mid).name()
        highlight = palette.color(QPalette.ColorRole.Highlight).name()
        highlight_text = palette.color(QPalette.ColorRole.HighlightedText).name()
        return f"""
        QDialog#configSearchDialog {{
            background: {window};
            border: 1px solid {mid};
            border-radius: 10px;
        }}
        QLineEdit#configSearchInput {{
            background: {base};
            color: {text};
            border: 1px solid {mid};
            border-radius: 8px;
            padding: 0 12px;
            font-size: 14px;
        }}
        QListWidget#configSearchResults {{
            background: {base};
            color: {text};
            border: 1px solid {mid};
            border-radius: 8px;
            outline: none;
        }}
        QListWidget#configSearchResults::item {{
            padding: 4px 8px;
            border-radius: 6px;
        }}
        QListWidget#configSearchResults::item:selected {{
            background: {highlight};
            color: {highlight_text};
        }}
        QLabel#configSearchHint {{
            color: {mid};
            font-size: 12px;
        }}
        """

    # region 交互
    def prepare(self, keyword: str = "") -> None:
        """展示前重置状态; 可预填关键字以便选中文字后直接再搜."""
        self.edit.setText(keyword)
        self._refresh(keyword)
        self.edit.setFocus()

    def _refresh(self, keyword: str) -> None:
        self.results.clear()
        matches = search_fields(keyword)
        if not keyword.strip():
            self._add_placeholder("输入关键字开始搜索")
            return
        if not matches:
            self._add_placeholder("没有匹配的配置项")
            return
        for match in matches:
            self._add_item(match)
        self.results.setCurrentRow(0)

    def _add_placeholder(self, text: str) -> None:
        item = QListWidgetItem(text)
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        item.setSizeHint(QSize(0, 36))
        self.results.addItem(item)

    def _add_item(self, match: FieldMatch) -> None:
        title = match.spec.title or match.spec.key
        detail = (match.spec.description or "").strip()
        if detail:
            if len(detail) > 60:
                detail = detail[:58] + "…"
            text, height = f"{title}    [{match.label}]\n{detail}", ITEM_HEIGHT
        else:
            # 没有说明文字时只占一行, 避免展示用户看不懂的英文字段名
            text, height = f"{title}    [{match.label}]", COMPACT_ITEM_HEIGHT
        item = QListWidgetItem(text)
        item.setData(Qt.ItemDataRole.UserRole, match)
        item.setSizeHint(QSize(0, height))
        self.results.addItem(item)

    def _activate_current(self, *_args) -> None:
        item = self.results.currentItem()
        if item is None:
            return
        match = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(match, FieldMatch):
            self.field_selected.emit(match)
            self.accept()

    def eventFilter(self, a0, a1):
        """把方向键与回车留在输入框里也能用."""
        if a0 is self.edit and a1.type() == QEvent.Type.KeyPress:
            key = a1.key()
            if key in (Qt.Key.Key_Down, Qt.Key.Key_Up):
                row = self.results.currentRow()
                count = self.results.count()
                if count:
                    delta = 1 if key == Qt.Key.Key_Down else -1
                    self.results.setCurrentRow(max(0, min(count - 1, row + delta)))
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self._activate_current()
                return True
            if key == Qt.Key.Key_Escape:
                self.reject()
                return True
        return super().eventFilter(a0, a1)

    # endregion
