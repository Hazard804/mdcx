"""配置控件工厂.

按 `mdcx.config.schema.FieldSpec` 创建 Qt 控件, 并负责双向读写, 让「加一个配置项」
不再需要在 `MDCx.py` / `load_config.py` / `save_config.py` 各写一遍样板代码.

分工约定:

- `create_widget()` 只负责造控件, 不关心配置值从哪来.
- `write_widget()` / `read_widget()` 是唯一的读写入口, 业务代码不再逐个
  `setText` / `isChecked` / `value`.
- `append_form_row()` 往已有的 `QGridLayout` 追加一行, 供现有页面逐步接入.
- `relayout_*()` 把固定坐标的既有页面改成布局管理, 让高度随内容自适应.

样式集中在文件顶部的常量里; 标签定宽右对齐、输入框等宽策略与现有配置页保持一致,
避免接入后视觉跳变.
"""

from dataclasses import dataclass
from typing import Any

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from mdcx.config.models import str_to_list
from mdcx.config.schema import ControlKind, FieldSpec
from mdcx.signals import signal

# 标签列宽度: 与现有配置页中 label 的 Fixed 宽度一致, 保证对齐
LABEL_MIN_WIDTH = 130
# 单行控件的统一高度
ROW_MIN_HEIGHT = 30
# 多行输入框的最小尺寸
MULTILINE_MIN_WIDTH = 400
MULTILINE_MIN_HEIGHT = 80
# 多行输入框的默认上限; QPlainTextEdit 自带较大的 sizeHint, 不限制的话布局会把 cookie
# 输入框拉到近 200px 高, 一个分组只能放下一两个站点
MULTILINE_MAX_HEIGHT = 96
# 多选复选框每行个数
MULTI_SELECT_COLUMNS = 3

# 单行输入框样式, 与配置页现有 lineEdit 保持一致
INPUT_STYLE = ' font: "Courier"; border: 1px solid rgba(0,0,0, 50); border-radius: 15px;'
# 多行输入框样式, 与现有 cookie 输入框保持一致
MULTILINE_STYLE = ' border: 1px solid rgba(0,0,0, 50); border-radius: 1px; font: "Courier";'


@dataclass(slots=True)
class FormRow:
    """一行表单的控件集合, 由 `append_action_row` 返回."""

    label: QLabel
    widget: QWidget
    button: QPushButton
    status: QLabel


class MultiSelectWidget(QWidget):
    """多选复选框组, 对应 `list[枚举]` 类型的配置项."""

    def __init__(self, spec: FieldSpec, parent: QWidget | None = None):
        super().__init__(parent)
        self.spec = spec
        self.checkboxes: list[tuple[Any, QCheckBox]] = []
        layout = QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setHorizontalSpacing(12)
        layout.setVerticalSpacing(4)
        for index, option in enumerate(spec.options):
            box = QCheckBox(option.label, self)
            box.setMinimumHeight(24)
            layout.addWidget(box, index // MULTI_SELECT_COLUMNS, index % MULTI_SELECT_COLUMNS)
            self.checkboxes.append((option.value, box))


class SliderWidget(QWidget):
    """滑块 + 读数, 对应需要限制范围的整数配置项.

    现有配置页用的是 QSlider + QLCDNumber 组合, 这里改用普通标签显示读数,
    以便跟随明暗主题; 两者取值语义完全一致.
    """

    def __init__(self, spec: FieldSpec, parent: QWidget | None = None):
        super().__init__(parent)
        self.spec = spec
        self._minimum = int(spec.minimum) if spec.minimum is not None else 0
        self._maximum = int(spec.maximum) if spec.maximum is not None else 100
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.slider = QSlider(Qt.Orientation.Horizontal, self)
        self.slider.setRange(self._minimum, self._maximum)
        self.slider.setMinimumWidth(300)
        self.display = QLabel(str(self._minimum), self)
        self.display.setMinimumWidth(48)
        self.display.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.slider, 1)
        layout.addWidget(self.display, 0)
        self.slider.valueChanged.connect(lambda value: self.display.setText(str(value)))

    def value(self) -> int:
        return self.slider.value()

    def setValue(self, value: int) -> None:
        self.slider.setValue(int(value))
        self.display.setText(str(self.slider.value()))


class PathPickerWidget(QWidget):
    """路径输入框 + 浏览按钮, 对应目录类配置项."""

    def __init__(self, spec: FieldSpec, parent: QWidget | None = None):
        super().__init__(parent)
        self.spec = spec
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.line_edit = QLineEdit(self)
        self.line_edit.setMinimumHeight(ROW_MIN_HEIGHT)
        self.line_edit.setStyleSheet(INPUT_STYLE)
        if spec.placeholder:
            self.line_edit.setPlaceholderText(spec.placeholder)
        self.button = QPushButton("浏览…", self)
        self.button.setMinimumHeight(ROW_MIN_HEIGHT)
        self.button.clicked.connect(self._choose)
        layout.addWidget(self.line_edit, 1)
        layout.addWidget(self.button, 0)

    def _choose(self) -> None:
        current = self.line_edit.text().strip()
        chosen = QFileDialog.getExistingDirectory(self, self.spec.title or "选择目录", current)
        if chosen:
            self.line_edit.setText(chosen)


def _make_combo_box(spec: FieldSpec) -> QComboBox:
    combo = QComboBox()
    combo.setMinimumHeight(ROW_MIN_HEIGHT)
    for option in spec.options:
        combo.addItem(option.label, option.value)
    return combo


def _apply_common(widget: QWidget, spec: FieldSpec) -> None:
    """给控件挂上说明文字, 供悬停提示; 顺带统一最小高度."""
    tooltip = spec.description or spec.title
    if tooltip:
        widget.setToolTip(tooltip)
    # 组合型容器与复选框自己决定高度, 强行压到 30px 会把滑块等控件压扁
    stretchable = (ControlKind.BOOL, ControlKind.INT_SLIDER)
    if spec.control not in stretchable and not isinstance(widget, MultiSelectWidget):
        widget.setMinimumHeight(ROW_MIN_HEIGHT)


def create_widget(spec: FieldSpec) -> QWidget:
    """按 spec 造一个控件, 类型由 `spec.control` 决定.

    Args:
        spec: 字段元数据.

    Returns:
        对应类型的 Qt 控件. 调用方应通过 `read_widget` / `write_widget` 读写,
        不要直接依赖具体控件类型; 控件由 `addWidget` 时自动归属父容器.
    """
    widget: QWidget
    match spec.control:
        case ControlKind.BOOL:
            box = QCheckBox(spec.title)
            box.setMinimumHeight(24)
            widget = box
        case ControlKind.INT:
            spin = QSpinBox()
            spin.setRange(
                int(spec.minimum) if spec.minimum is not None else 0,
                int(spec.maximum) if spec.maximum is not None else 999999,
            )
            spin.setStyleSheet(INPUT_STYLE)
            widget = spin
        case ControlKind.INT_SLIDER:
            widget = SliderWidget(spec)
        case ControlKind.FLOAT:
            double_spin = QDoubleSpinBox()
            double_spin.setDecimals(1)
            double_spin.setRange(
                spec.minimum if spec.minimum is not None else 0.0,
                spec.maximum if spec.maximum is not None else 999999.0,
            )
            double_spin.setStyleSheet(INPUT_STYLE)
            widget = double_spin
        case ControlKind.MULTILINE:
            edit = QPlainTextEdit()
            edit.setMinimumSize(MULTILINE_MIN_WIDTH, MULTILINE_MIN_HEIGHT)
            edit.setMaximumHeight(
                int(spec.maximum) if spec.maximum is not None else MULTILINE_MAX_HEIGHT,
            )
            edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            edit.setStyleSheet(MULTILINE_STYLE)
            if spec.placeholder:
                edit.setPlaceholderText(spec.placeholder)
            widget = edit
        case ControlKind.PATH:
            widget = PathPickerWidget(spec)
        case ControlKind.SELECT:
            widget = _make_combo_box(spec)
        case ControlKind.MULTI_SELECT:
            widget = MultiSelectWidget(spec)
        case _:
            line_edit = QLineEdit()
            line_edit.setStyleSheet(INPUT_STYLE)
            if spec.placeholder:
                line_edit.setPlaceholderText(spec.placeholder)
            widget = line_edit

    _apply_common(widget, spec)
    return widget


def make_label(spec: FieldSpec, parent: QWidget | None = None, *, align_to: QLabel | None = None) -> QLabel:
    """造一个与现有配置页一致的标签: 定宽、右对齐.

    Args:
        spec: 字段元数据.
        parent: 父控件.
        align_to: 参照标签; 传入后直接继承它的宽度与对齐方式, 用于往既有栅格追加行时
            保持列宽不变, 避免新行把整列撑宽而影响其他行.
    """
    label = QLabel(spec.title, parent)
    if align_to is not None:
        label.setMinimumSize(align_to.minimumSize())
        label.setMaximumSize(align_to.maximumSize())
        label.setSizePolicy(align_to.sizePolicy())
        label.setLayoutDirection(align_to.layoutDirection())
        label.setFrameShape(align_to.frameShape())
        label.setAlignment(align_to.alignment())
    else:
        label.setMinimumSize(LABEL_MIN_WIDTH, ROW_MIN_HEIGHT)
        label.setMaximumWidth(LABEL_MIN_WIDTH)
        # 标签不参与水平拉伸, 与配置页现有 label 的尺寸策略保持一致
        label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        label.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTrailing | Qt.AlignmentFlag.AlignVCenter)
    if spec.description:
        label.setToolTip(spec.description)
    return label


def write_widget(spec: FieldSpec, widget: QWidget, value: Any) -> None:
    """把配置值写入控件; 类型不符时回退到默认值, 不让单个坏值拖垮整页加载."""
    try:
        _write(spec, widget, value)
    except (TypeError, ValueError, AttributeError) as error:
        signal.show_log_text(f"⚠️ 配置项 {spec.path} 写入失败, 已回退默认值: {error}")
        try:
            _write(spec, widget, spec.default)
        except Exception:
            pass


def _write(spec: FieldSpec, widget: QWidget, value: Any) -> None:
    match spec.control:
        case ControlKind.BOOL:
            widget.setChecked(bool(value))
        case ControlKind.INT:
            widget.setValue(int(value))
        case ControlKind.INT_SLIDER:
            widget.setValue(int(value))
        case ControlKind.FLOAT:
            widget.setValue(float(value))
        case ControlKind.MULTILINE:
            widget.setPlainText("" if value is None else str(value))
        case ControlKind.PATH:
            widget.line_edit.setText("" if value is None else str(value))
        case ControlKind.SELECT:
            _select_value(widget, value, spec)
        case ControlKind.MULTI_SELECT:
            selected = set(value or [])
            for option_value, box in widget.checkboxes:
                box.setChecked(option_value in selected)
        case ControlKind.STR_LIST:
            items = value or []
            widget.setText(spec.separator.join(str(item) for item in items))
        case _:
            widget.setText("" if value is None else str(value))


def _select_value(widget: QComboBox, value: Any, spec: FieldSpec) -> None:
    """按值选中下拉项; 值不在选项里时回退到默认值, 再不行就选第一项."""
    for index in range(widget.count()):
        if widget.itemData(index) == value:
            widget.setCurrentIndex(index)
            return
    for index in range(widget.count()):
        if widget.itemData(index) == spec.default:
            widget.setCurrentIndex(index)
            return
    if widget.count():
        widget.setCurrentIndex(0)


def read_widget(spec: FieldSpec, widget: QWidget) -> Any:
    """从控件读出配置值; 控件类型与 spec 不符或取值异常时返回默认值."""
    try:
        return _read(spec, widget)
    except (TypeError, ValueError, AttributeError) as error:
        signal.show_log_text(f"⚠️ 配置项 {spec.path} 读取失败, 已回退默认值: {error}")
        return spec.default


def _read(spec: FieldSpec, widget: QWidget) -> Any:
    match spec.control:
        case ControlKind.BOOL:
            return widget.isChecked()
        case ControlKind.INT:
            return int(widget.value())
        case ControlKind.INT_SLIDER:
            return int(widget.value())
        case ControlKind.FLOAT:
            return float(widget.value())
        case ControlKind.MULTILINE:
            return widget.toPlainText()
        case ControlKind.PATH:
            return widget.line_edit.text().strip()
        case ControlKind.SELECT:
            data = widget.currentData()
            return spec.default if data is None else data
        case ControlKind.MULTI_SELECT:
            return [option_value for option_value, box in widget.checkboxes if box.isChecked()]
        case ControlKind.STR_LIST:
            return str_to_list(widget.text(), spec.separator)
        case _:
            return widget.text().strip()


def append_action_row(
    grid: QGridLayout,
    row: int,
    spec: FieldSpec,
    *,
    action_text: str,
    align_to: QLabel | None = None,
) -> "FormRow":
    """追加「标签 + 输入框」, 并在下一行追加「操作按钮 + 状态标签」.

    配置页里「cookie 输入 + 检查cookie」「密钥 + 测试连通性」都是这个形态,
    集中到这里, 避免每接一个站点就复制一遍按钮行样板.

    Args:
        grid: 目标栅格布局.
        row: 输入框所在行; 按钮行占用 `row + 1`.
        spec: 字段元数据.
        action_text: 按钮文字.
        align_to: 参照标签, 用于继承既有列宽.

    Returns:
        该行的全部控件, 调用方自行连接按钮信号并保存引用.
    """
    widget = create_widget(spec)
    label = make_label(spec, align_to=align_to)
    grid.addWidget(label, row, 0, 1, 1)
    grid.addWidget(widget, row, 1, 1, 1)

    action_bar = QHBoxLayout()
    action_bar.setContentsMargins(0, 0, 0, 0)
    button = QPushButton(action_text)
    button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    status = QLabel("")
    status.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    status.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    action_bar.addWidget(button)
    action_bar.addWidget(status)
    grid.addLayout(action_bar, row + 1, 1, 1, 1)
    return FormRow(label=label, widget=widget, button=button, status=status)


def append_form_row(
    grid: QGridLayout,
    row: int,
    spec: FieldSpec,
    *,
    with_label: bool = True,
) -> QWidget:
    """往已有的 `QGridLayout` 追加一行「标签 + 控件」.

    复选框自带文字说明, 因此 `BOOL` 类型默认占满整行, 不额外造标签.

    Returns:
        新建的控件, 交给调用方保存以便后续 `read_widget` / `write_widget`.
    """
    widget = create_widget(spec)
    if not with_label or spec.control is ControlKind.BOOL:
        grid.addWidget(widget, row, 0, 1, 2 if with_label else 1)
        return widget
    grid.addWidget(make_label(spec), row, 0, 1, 1)
    grid.addWidget(widget, row, 1, 1, 1)
    return widget


# ---------------------------------------------------------------------------
# 固定坐标 → 布局管理
# ---------------------------------------------------------------------------
# 配置页最初由 Qt Designer 生成, 每个 tab 都是「固定尺寸的滚动内容 + 固定坐标的分组」.
# 在这种结构下加控件必须手工挪开下方所有控件并重算总高度, 忘改就会静默截断,
# 底部按钮栏也会压在滚动区上. 下面三个函数在运行时把三层容器依次换成布局,
# 控件名与父子关系保持不变, 因此 load_config / save_config 里的引用无需改动.

# 分组内部留白, 与设计器里 layoutWidget 的常见偏移一致
GROUP_BOX_MARGINS = (20, 30, 20, 20)
# 滚动内容区留白与分组间距; 间距取 18 接近原先手工排版的疏密
CONTENT_MARGINS = (30, 20, 30, 20)
CONTENT_SPACING = 18
# 判定两个散件是否处于同一行的纵坐标容差; 设计稿里同一行的按钮与输入框常差 10px
# (按钮高 40 居中, 输入框高 30), 容差取小了会把它们拆成两行
ROW_TOLERANCE = 12
# 递归展开固定坐标子容器的最大层数, 防止异常自引用结构无限递归
MAX_RELAYOUT_DEPTH = 3
# 「复选框/单选钮 + 说明文字」这类纯文本行的最小行高
COMPACT_ROW_HEIGHT = 28
# Qt 的尺寸上限, 用于把设计稿里限死的最大宽/高放开
WIDGET_SIZE_MAX = 16777215


_TEXTUAL_WIDGETS = (QCheckBox, QRadioButton, QLabel)


def _apply_row_size_policy(widget: QWidget, design_width: int) -> None:
    """按「行内角色」给控件设定尺寸策略.

    按坐标重排后, 所有控件都会拿到 `Preferred` 策略, 按钮会被拉成整行宽的横条,
    输入框反而可能缩到很小. 这里按设计稿宽度还原各自的角色:

    - 按钮/下拉框: 固定为设计宽度, 只占该占的位置;
    - 输入框/多行框: 横向伸展, 吃掉行内剩余空间.
    """
    if design_width <= 0:
        return
    if isinstance(widget, (QPushButton, QComboBox)):
        widget.setFixedWidth(design_width)
    elif isinstance(widget, (QLineEdit, QPlainTextEdit)):
        widget.setSizePolicy(QSizePolicy.Policy.Expanding, widget.sizePolicy().verticalPolicy())


def relayout_group_box(
    container: QWidget,
    *,
    margins: tuple[int, int, int, int] = GROUP_BOX_MARGINS,
    _depth: int = 0,
) -> str:
    """把分组 (或任意容器) 内部由固定坐标改为布局.

    分两种情况:

    - 只包一个子控件 (配置页里绝大多数是内含 QGridLayout 的 `layoutWidget`): 套一层
      QVBoxLayout, 高度随内容自适应.
    - 包多个散件 (gridLayoutWidget 加若干说明文字/按钮/复选框): 按纵坐标分行,
      同一行的控件放进 QHBoxLayout, 再整体垂直排列. 这类分组没有 layout 时
      `sizeHint()` 返回 -1, 外层布局会把它压到 0 高而裁掉内容, 因此也必须改为布局.

    内部仍是固定坐标的子容器 (如没有布局的 QFrame) 自身也没有有效 sizeHint,
    这里会递归展开, 否则它会被压成 0 高, 里面的控件全部溢出.

    Returns:
        `"single"` / `"rows"` 表示采用的布局方式, `"skip"` 表示已有布局或没有子控件.
    """
    if container.layout() is not None:
        return "skip"
    children = container.findChildren(QWidget, options=Qt.FindChildOption.FindDirectChildrenOnly)
    if not children:
        return "skip"

    if _depth < MAX_RELAYOUT_DEPTH:
        for child in children:
            if child.sizeHint().height() < 0:
                relayout_group_box(child, margins=margins, _depth=_depth + 1)

    if len(children) == 1:
        layout = QVBoxLayout(container)
        layout.setContentsMargins(*margins)
        layout.addWidget(children[0])
        return "single"

    children.sort(key=lambda child: (child.geometry().y(), child.geometry().x()))
    design_widths = {child: child.geometry().width() for child in children}
    rows: list[list[QWidget]] = []
    for child in children:
        if rows and abs(rows[-1][0].geometry().y() - child.geometry().y()) <= ROW_TOLERANCE:
            rows[-1].append(child)
        else:
            rows.append([child])

    layout = QVBoxLayout(container)
    layout.setContentsMargins(*margins)
    layout.setSpacing(8)
    for row in rows:
        # 行内按横坐标排序: 容差合并会把 y 更小的按钮先收进来, 不排序会让按钮跑到最左边
        row.sort(key=lambda child: child.geometry().x())
        if len(row) == 1:
            _apply_row_size_policy(row[0], design_widths[row[0]])
            layout.addWidget(row[0])
            continue
        line = QHBoxLayout()
        line.setSpacing(8)
        for child in row:
            _apply_row_size_policy(child, design_widths[child])
            line.addWidget(child)
        layout.addLayout(line)
    return "rows"


def normalize_compact_rows(container: QWidget, *, min_height: int = COMPACT_ROW_HEIGHT) -> int:
    """给「复选框/单选钮 + 说明文字」的紧凑列表行补足最小行高.

    这类列表在设计器里靠容器的固定高度把多余空间均分给各行, 视觉行高约 28px.
    改成布局后容器只拿到 `sizeHint()` 的 16px, 每行挤成一条, 可读性与点击区域都退化.
    这里只处理「行内全是文本类控件」的水平布局: 含输入框、按钮的行不受影响.

    Returns:
        实际调整过的行数.
    """
    adjusted = 0
    for line in container.findChildren(QHBoxLayout):
        widgets = [line.itemAt(index).widget() for index in range(line.count()) if line.itemAt(index)]
        widgets = [widget for widget in widgets if widget is not None]
        if not widgets or not all(isinstance(widget, _TEXTUAL_WIDGETS) for widget in widgets):
            continue
        if any(widget.minimumHeight() >= min_height for widget in widgets):
            continue
        for widget in widgets:
            widget.setMinimumHeight(min_height)
        adjusted += 1
    return adjusted


def _required_content_height(layout: QVBoxLayout) -> int:
    """按「垂直堆叠」语义累加出内容区真实需要的高度.

    分组内部有自动换行的标签时 `hasHeightForWidth()` 会一路向上传播, 此时 QVBoxLayout
    的 `sizeHint()` 取的是各子项的最大值而不是累加, 算出来的高度远小于实际需要,
    结果是内容区被压矮、下半部分控件跑到可视区之外. 这里绕开该逻辑直接累加.
    """
    margins = layout.contentsMargins()
    total = margins.top() + margins.bottom()
    counted = 0
    for index in range(layout.count()):
        item = layout.itemAt(index)
        widget = item.widget()
        if widget is None or widget.isHidden():
            # 末尾弹簧与运行时隐藏的面板都不占高度
            continue
        total += max(widget.sizeHint().height(), widget.minimumSizeHint().height())
        counted += 1
    if counted > 1:
        total += layout.spacing() * (counted - 1)
    return total


def relayout_scroll_content(
    area: QScrollArea,
    *,
    margins: tuple[int, int, int, int] = CONTENT_MARGINS,
    spacing: int = CONTENT_SPACING,
) -> int:
    """把滚动内容区由固定高度改为垂直布局, 让总高度随分组数量自适应.

    子控件按原先的纵坐标顺序入列, 保持既有视觉顺序.

    Returns:
        参与布局的子控件个数; 已有布局时返回 0.
    """
    content = area.widget()
    if content is None or content.layout() is not None:
        return 0
    children = content.findChildren(QWidget, options=Qt.FindChildOption.FindDirectChildrenOnly)
    children.sort(key=lambda child: (child.geometry().y(), child.geometry().x()))
    layout = QVBoxLayout(content)
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    for child in children:
        # 分组高度由自身内容决定, 不参与纵向拉伸; 多余空间留给末尾弹簧,
        # 否则内容区比实际需要高时, 多出来的高度会被分进各分组, 把里面的输入框撑大
        policy = child.sizePolicy()
        policy.setVerticalPolicy(QSizePolicy.Policy.Maximum)
        child.setSizePolicy(policy)
        # 设计稿按固定坐标给分组限过最大宽度 (如 739), 布局化后应当跟随窗口铺满
        if child.maximumWidth() < WIDGET_SIZE_MAX:
            child.setMaximumWidth(WIDGET_SIZE_MAX)
        layout.addWidget(child)
    # 用末尾弹簧实现「顶部对齐」; 不要用 setAlignment, 它会让布局的最小高度算错
    layout.addStretch(1)
    # MDCx.py 里给内容区写过固定的高度与最小高度, 都要清掉才能按内容伸缩
    content.setMinimumHeight(0)
    content.setMinimumWidth(0)
    content.setMinimumHeight(_required_content_height(layout))
    # 内容高度改由布局决定, 不再使用 MDCx.py 里写死的值
    area.setWidgetResizable(True)
    return len(children)


def relayout_settings_tabs(tab_widget: QTabWidget) -> int:
    """让每个 tab 内的滚动区铺满 tab, 高度随 tab 容器自适应.

    原先滚动区是 `setGeometry(0, 0, 796, 658)` 的固定尺寸, tab 容器一变矮就会被裁掉;
    改为布局后, 底部按钮栏占用的高度就能从滚动区里让出来.

    Returns:
        完成改造的 tab 个数.
    """
    changed = 0
    for index in range(tab_widget.count()):
        tab = tab_widget.widget(index)
        if tab is None or tab.layout() is not None:
            continue
        areas = tab.findChildren(QScrollArea, options=Qt.FindChildOption.FindDirectChildrenOnly)
        if len(areas) != 1:
            continue
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(areas[0])
        changed += 1
    return changed
