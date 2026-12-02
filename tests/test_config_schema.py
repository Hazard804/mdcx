"""配置字段元数据与控件工厂的回归测试.

覆盖三件事:

1. `mdcx.config.schema` 能把 `Config` 的标量字段全部反射成 `FieldSpec`, 且不支持的
   字段有明确原因, 不会静默消失.
2. 枚举的 `names()` 与成员数一致, 不一致时标签逐位对齐而不是整体错位.
3. `mdcx.views.config_form` 对每种控件类型都能 `write → read` 往返一致, 并且类型不符时
   回退到默认值而不是抛异常.
"""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6", reason="配置控件依赖 PyQt6")

from PyQt6.QtCore import Qt  # noqa: E402
from PyQt6.QtWidgets import (  # noqa: E402
    QApplication,
    QCheckBox,
    QComboBox,
    QGridLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QSizePolicy,
    QWidget,
)

from mdcx.config.enums import ReadMode, Switch  # noqa: E402
from mdcx.config.models import Config  # noqa: E402
from mdcx.config.schema import (  # noqa: E402
    ControlKind,
    check_enum_labels,
    describe_unsupported,
    get_field_spec,
    get_field_specs,
    iter_field_specs,
)
from mdcx.views.config_form import (  # noqa: E402
    LABEL_MIN_WIDTH,
    MultiSelectWidget,
    append_action_row,
    append_form_row,
    create_widget,
    make_label,
    read_widget,
    write_widget,
)

# QApplication 必须在整个测试会话内保持存活, 否则控件与信号会在用例之间被回收
_APP = None


@pytest.fixture(scope="session")
def qapp():
    global _APP
    _APP = QApplication.instance() or QApplication([])
    yield _APP


# 已知无法自动生成控件的顶层字段, 新增时应当同步更新本清单与原因
EXPECTED_UNSUPPORTED = {
    "field_configs",
    "type_field_configs",
    "site_configs",
    "translate_config",
    "timed_interval",
    "rest_time",
}


def test_all_supported_fields_produce_specs():
    """Config 里除已知不支持项外的每个顶层字段都能拿到 FieldSpec."""
    specs = list(iter_field_specs(Config))
    assert specs, "未提取到任何字段元数据"

    produced = {spec.key for spec in specs}
    missing = set(Config.model_fields) - produced - EXPECTED_UNSUPPORTED
    assert not missing, f"以下字段既没有 spec 也不在跳过清单里: {sorted(missing)}"


def test_unsupported_fields_are_explained():
    """不支持自动生成控件的字段, 必须给出具体原因而不是静默跳过."""
    unsupported = describe_unsupported(Config)
    assert set(unsupported) == EXPECTED_UNSUPPORTED, f"跳过清单发生变化: {sorted(unsupported)}"
    for name, reason in unsupported.items():
        assert reason, f"{name} 缺少跳过原因"


def test_enum_labels_match_members():
    """配置里用到的枚举, names() 项数必须与成员数一致."""
    problems = check_enum_labels(Config)
    assert not problems, "枚举标签与成员不一致: " + "; ".join(problems)


def test_switch_names_covers_deprecated_member():
    """Switch 里已废弃的成员也必须有标签, 否则后续标签会整体错位."""
    assert len(Switch.names()) == len(list(Switch))
    assert Switch.names()[-1] == "IPv4 Only"


def test_spec_metadata_fields():
    """标题、默认值、敏感标记都应从模型声明里取到."""
    spec = get_field_spec("thread_number")
    assert spec.title == "并发数"
    assert spec.default == 50
    assert spec.control is ControlKind.INT
    assert not spec.secret

    secret = get_field_spec("translate_config.baidu_key")
    assert secret.secret, "密钥类字段应被标记为敏感"
    assert secret.path == "translate_config.baidu_key"


def test_nested_specs_require_recursive_flag():
    """默认只展开顶层字段, 只有显式 recursive 才进入嵌套模型."""
    top_level = {spec.key for spec in iter_field_specs(Config)}
    assert "translate_config" not in top_level

    recursive = {spec.path for spec in iter_field_specs(Config, recursive=True)}
    assert "translate_config.baidu_key" in recursive


def test_get_field_specs_keeps_requested_order():
    specs = get_field_specs("proxy", "use_proxy", "thread_number")
    assert [spec.key for spec in specs] == ["proxy", "use_proxy", "thread_number"]


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("use_proxy", True),
        ("thread_number", 88),
        ("file_size", 12.5),
        ("proxy", "http://127.0.0.1:7890"),
        ("scrape_like", "speed"),
        ("mark_fixed", "corner"),
        ("folders", ["a", "b"]),
        ("read_mode", [ReadMode.HAS_NFO_UPDATE, ReadMode.READ_UPDATE_NFO]),
    ],
)
def test_widget_roundtrip(qapp, path, value):
    """每种可自动生成的控件类型都必须 write → read 往返一致."""
    spec = get_field_spec(path)
    widget = create_widget(spec)
    write_widget(spec, widget, value)
    assert read_widget(spec, widget) == value


def test_str_list_roundtrip_uses_spec_separator(qapp):
    """list[str] 的分隔符来自 spec, 不接受硬编码."""
    spec = get_field_spec("folders")
    widget = create_widget(spec)
    write_widget(spec, widget, ["x", "y", "z"])
    assert widget.text() == "x,y,z"
    assert read_widget(spec, widget) == ["x", "y", "z"]


def test_multi_select_uses_checkbox_group(qapp):
    """list[枚举] 生成一组复选框, 勾选状态直接映射到枚举成员."""
    spec = get_field_spec("read_mode")
    widget = create_widget(spec)
    assert isinstance(widget, MultiSelectWidget)
    assert len(widget.checkboxes) == len(list(ReadMode))

    write_widget(spec, widget, [ReadMode.NO_NFO_SCRAPE])
    checked = [value for value, box in widget.checkboxes if box.isChecked()]
    assert checked == [ReadMode.NO_NFO_SCRAPE]


def test_select_falls_back_to_default_for_unknown_value(qapp):
    """下拉框收到非法值时应回退到模型默认值, 而不是留空."""
    spec = get_field_spec("scrape_like")
    widget = create_widget(spec)
    assert isinstance(widget, QComboBox)
    write_widget(spec, widget, "不存在的模式")
    assert read_widget(spec, widget) == spec.default


def test_read_widget_returns_default_on_type_mismatch(qapp):
    """控件类型与 spec 不符时回退默认值, 不发生异常."""
    spec = get_field_spec("thread_number")
    wrong_widget = QLabel("not a spinbox")
    assert read_widget(spec, wrong_widget) == spec.default


def test_make_label_is_fixed_width_and_right_aligned(qapp):
    """标签定宽右对齐, 且悬停能看到模型里的字段说明."""
    spec = get_field_spec("mark_fixed")
    label = make_label(spec)
    assert label.minimumWidth() == LABEL_MIN_WIDTH
    assert label.layoutDirection() == Qt.LayoutDirection.RightToLeft
    assert label.toolTip() == spec.description


def test_cookie_fields_are_multiline():
    """cookie 字段必须保持多行控件.

    这类字段是 `str`, 若模型里漏掉 `json_schema_extra={"control": "multiline"}`, 会被推断成
    QLineEdit, 而 `init.py` 里是按 `setPlainText` 连接的, 启动时直接 AttributeError.
    """
    for key in ("javdb", "fc2ppvdb", "javbus", "avfan"):
        spec = get_field_spec(key)
        assert spec.control is ControlKind.MULTILINE, f"{key} 应为多行输入, 实际是 {spec.control}"


def test_make_label_does_not_stretch(qapp):
    """标签不参与水平拉伸, 与配置页现有 label 的策略一致."""
    spec = get_field_spec("proxy")
    label = make_label(spec)
    assert label.sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Fixed
    assert label.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Preferred


def test_make_label_inherits_reference_policy(qapp):
    """传入参照控件时, 尺寸、策略、对齐全部跟随参照控件, 避免撑宽既有列."""
    reference = QLabel("DeepL API：")
    reference.setFixedWidth(96)
    reference.setAlignment(Qt.AlignmentFlag.AlignRight)
    spec = get_field_spec("translate_config.baidu_appid")

    label = make_label(spec, align_to=reference)
    assert label.minimumWidth() == 96
    assert label.maximumWidth() == 96
    assert label.alignment() == reference.alignment()
    assert label.sizePolicy() == reference.sizePolicy()


def test_append_action_row_builds_label_widget_button_status(qapp):
    """cookie 类型的一行应产出四个控件, 且按钮行紧跟在输入行下面."""
    host = QWidget()
    grid = QGridLayout(host)
    spec = get_field_spec("avfan")
    row = append_action_row(grid, 4, spec, action_text="检查cookie")

    assert isinstance(row.label, QLabel)
    assert isinstance(row.widget, QPlainTextEdit)
    assert row.button.text() == "检查cookie"
    assert row.status.text() == ""
    assert grid.itemAtPosition(4, 0).widget() is row.label
    assert grid.itemAtPosition(4, 1).widget() is row.widget
    assert grid.itemAtPosition(5, 1) is not None, "按钮行应占用下一行"


def test_append_form_row_checkbox_spans_without_label(qapp):
    """复选框自带文字, 追加时不额外造标签, 避免说明重复."""
    host = QWidget()
    grid = QGridLayout(host)
    spec = get_field_spec("use_proxy")
    widget = append_form_row(grid, 0, spec)
    assert isinstance(widget, QCheckBox)
    assert widget.text() == spec.title
    # 跨两列时 QGridLayout 在第 0 列与第 1 列都会返回同一个 item
    second_column = grid.itemAtPosition(0, 1)
    assert second_column is not None, "复选框应占满整行"
    assert second_column.widget() is widget


def test_append_form_row_text_has_label(qapp):
    host = QWidget()
    grid = QGridLayout(host)
    spec = get_field_spec("proxy")
    widget = append_form_row(grid, 0, spec)
    assert isinstance(widget, QLineEdit)
    left = grid.itemAtPosition(0, 0)
    assert left is not None
    assert isinstance(left.widget(), QLabel)
