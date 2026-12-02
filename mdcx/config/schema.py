"""配置字段元数据层.

把 `mdcx.config.models.Config` 反射成 `FieldSpec` 列表, 供配置界面的控件工厂消费.
目的是让「新增一个配置项」只需要在 Pydantic 模型里声明一次, 而不是同时手改
`views/MDCx.py`、`load_config.py`、`save_config.py` 三处样板代码.

设计边界:

- 只处理能自动生成控件的类型: 基础标量、`Literal`、单值枚举、`list[str]`、`list[枚举]`.
  `dict[...]`、`timedelta` 与复杂嵌套结构一律跳过, 继续交给现有专用对话框
  (如 `site_priority_dialog.py`) 或手工控件, 跳过原因可通过 `describe_unsupported()` 查询.
- 不修改任何现有控件名, 也不参与配置文件迁移; 真值来源仍是 `mdcx/config/models.py`.
- 枚举的中文标签统一取自枚举自身的 `names()`, 与成员数不一致时逐位对齐并回退到成员名,
  不会整体错位; 具体问题可用 `check_enum_labels()` 列出.
"""

import types
import typing
from dataclasses import dataclass, replace
from datetime import timedelta
from enum import Enum, StrEnum
from typing import Annotated, Any, Literal, get_args, get_origin

from pydantic import AnyUrl, BaseModel
from pydantic.fields import FieldInfo

from .models import Config
from .pages import FIELD_PAGES, HIDDEN_FIELDS


class ControlKind(StrEnum):
    """配置项对应的控件类型."""

    BOOL = "bool"
    INT = "int"
    INT_SLIDER = "int_slider"
    FLOAT = "float"
    TEXT = "text"
    MULTILINE = "multiline"
    PATH = "path"
    SELECT = "select"
    MULTI_SELECT = "multi_select"
    STR_LIST = "str_list"


@dataclass(frozen=True, slots=True)
class Option:
    """下拉框或多选项的一项.

    `value` 保留原始类型 (枚举成员或字面量字符串), 直接写回配置时无需再做转换.
    """

    value: Any
    label: str


@dataclass(frozen=True, slots=True)
class FieldSpec:
    """单个配置项的界面元数据."""

    key: str
    """配置字段名, 也是 `Config` 的属性名."""

    path: str
    """点号路径, 支持嵌套模型, 如 `translate_config.baidu_key`."""

    title: str
    """中文标签, 取自 `Field(title=...)`, 缺省回退到字段名."""

    description: str
    """说明文字, 取自 `Field(description=...)`."""

    control: ControlKind
    """控件类型."""

    default: Any
    """模型默认值."""

    options: tuple[Option, ...] = ()
    """下拉或多选项, 仅 `SELECT` / `MULTI_SELECT` 使用."""

    value_type: type | None = None
    """枚举类或基础类型, 便于调用方做类型转换."""

    secret: bool = False
    """是否敏感字段 (密钥 / 令牌), 供三期「显示明文」开关使用, 当前不影响控件行为."""

    group: str = ""
    """分组名, 由调用方显式指定, 用于二期按分组排版."""

    minimum: float | None = None
    """数值下限, 仅数值控件使用."""

    maximum: float | None = None
    """数值上限, 仅数值控件使用."""

    placeholder: str = ""
    """输入框占位文字."""

    separator: str = ","
    """`STR_LIST` 的列表分隔符; 项目内既有用逗号也有用竖线的字段, 不能统一硬编码."""


# 字段名包含这些片段时视为敏感字段. 只用作元数据标记, 不改变现有明文输入行为.
_SECRET_HINTS = ("key", "token", "secret", "password")

# 只有这些类型能自动生成控件, 其余类型在 `describe_unsupported()` 中给出原因.
_UNSUPPORTED_REASONS: dict[str, str] = {
    "timedelta": "时长类型, 需要按分钟换算, 暂由手工控件处理",
    "dict": "键值集合, 需要专用编辑界面",
    "BaseModel": "嵌套模型, 设 recursive=True 展开子字段",
}


def _unwrap_optional(annotation: Any) -> Any:
    """剥掉 `Annotated` 与 `X | None` 外壳, 得到用于判断类型的内层注解."""
    origin = get_origin(annotation)
    if origin is Annotated:
        return _unwrap_optional(get_args(annotation)[0])
    if origin is types.UnionType or origin is typing.Union:
        inner = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(inner) == 1:
            return _unwrap_optional(inner[0])
    return annotation


def _is_enum_type(annotation: Any) -> bool:
    return isinstance(annotation, type) and issubclass(annotation, Enum)


def _is_model_type(annotation: Any) -> bool:
    return isinstance(annotation, type) and issubclass(annotation, BaseModel)


def _enum_labels(enum_cls: type[Enum]) -> list[str]:
    """取枚举的中文标签列表.

    枚举约定用 `names()` 按成员顺序返回中文标签. 一旦 `names()` 的项数与成员数不一致,
    直接 `zip` 会让后续标签整体错位, 因此这里逐位对齐, 缺的部分回退到成员名.
    """
    members = list(enum_cls)
    getter = getattr(enum_cls, "names", None)
    if callable(getter):
        try:
            labels = [str(item) for item in getter()]
        except Exception:
            labels = []
        if labels:
            if len(labels) >= len(members):
                return labels[: len(members)]
            return labels + [member.name for member in members[len(labels) :]]
    return [member.name for member in members]


def _enum_options(enum_cls: type[Enum]) -> tuple[Option, ...]:
    labels = _enum_labels(enum_cls)
    members = list(enum_cls)
    # `_enum_labels` 保证标签数与成员数一致, 这里用 strict 兜住意外不一致
    return tuple(Option(value=member, label=label) for member, label in zip(members, labels, strict=True))


def _literal_options(annotation: Any) -> tuple[Option, ...]:
    return tuple(Option(value=item, label=str(item)) for item in get_args(annotation))


def _is_secret(name: str) -> bool:
    lower = name.lower()
    return any(hint in lower for hint in _SECRET_HINTS)


def _field_default(info: FieldInfo) -> Any:
    """取字段默认值, 会实际调用 `default_factory`."""
    try:
        return info.get_default(call_default_factory=True)
    except Exception:
        return None


def _control_override(info: FieldInfo) -> dict[str, Any]:
    """读取 `Field(json_schema_extra={...})` 里的界面覆盖项."""
    extra = info.json_schema_extra
    return dict(extra) if isinstance(extra, dict) else {}


def _build_spec(name: str, info: FieldInfo, prefix: str, group: str) -> FieldSpec | None:
    """把单个字段的注解翻译成 `FieldSpec`, 不支持的类型返回 None."""
    annotation = _unwrap_optional(info.annotation)
    origin = get_origin(annotation)
    override = _control_override(info)

    base = {
        "key": name,
        "path": f"{prefix}{name}",
        "title": info.title or name,
        "description": info.description or "",
        "default": _field_default(info),
        "secret": _is_secret(name),
        "group": group,
        "placeholder": str(override.get("placeholder", "")),
        "separator": str(override.get("separator", ",")),
    }
    numeric = {
        "minimum": override.get("minimum"),
        "maximum": override.get("maximum"),
    }

    if annotation is bool:
        return FieldSpec(control=ControlKind.BOOL, **base)

    if annotation is int:
        control = ControlKind.INT_SLIDER if override.get("control") == ControlKind.INT_SLIDER else ControlKind.INT
        return FieldSpec(control=control, value_type=int, **base, **numeric)

    if annotation is float:
        return FieldSpec(control=ControlKind.FLOAT, value_type=float, **base, **numeric)

    if annotation is str:
        control = ControlKind.TEXT
        if override.get("control") in (ControlKind.PATH, ControlKind.MULTILINE):
            control = ControlKind(override["control"])
        return FieldSpec(control=control, value_type=str, **base)

    # pydantic 的 HttpUrl/AnyUrl 不是 str 子类, 单独识别, 仍按文本处理
    if isinstance(annotation, type) and issubclass(annotation, AnyUrl):
        return FieldSpec(control=ControlKind.TEXT, value_type=str, **base)

    if origin is Literal:
        options = _literal_options(annotation)
        return FieldSpec(control=ControlKind.SELECT, options=options, value_type=str, **base)

    if _is_enum_type(annotation):
        return FieldSpec(control=ControlKind.SELECT, options=_enum_options(annotation), value_type=annotation, **base)

    if origin is list:
        args = get_args(annotation)
        item = _unwrap_optional(args[0]) if args else None
        if item is str:
            return FieldSpec(control=ControlKind.STR_LIST, value_type=str, **base)
        if _is_enum_type(item):
            return FieldSpec(
                control=ControlKind.MULTI_SELECT,
                options=_enum_options(item),
                value_type=item,
                **base,
            )
        return None

    return None


def iter_field_specs(
    model: type[BaseModel] = Config,
    *,
    prefix: str = "",
    group: str = "",
    recursive: bool = False,
    _depth: int = 0,
) -> typing.Iterator[FieldSpec]:
    """遍历模型字段, 逐个产出 `FieldSpec`.

    Args:
        model: 要遍历的 Pydantic 模型, 默认 `Config`.
        prefix: 嵌套模型展开时的路径前缀.
        group: 写入每个 spec 的分组名.
        recursive: 为 True 时展开嵌套模型 (如 `translate_config`), 此时子字段 path 带前缀,
            默认 False 只返回顶层字段.
        _depth: 内部递归深度保护, 避免异常自引用模型导致无限展开.
    """
    if _depth > 4:
        return
    for name, info in model.model_fields.items():
        annotation = _unwrap_optional(info.annotation)
        if recursive and _is_model_type(annotation):
            yield from iter_field_specs(
                annotation,
                prefix=f"{prefix}{name}.",
                group=group or name,
                recursive=recursive,
                _depth=_depth + 1,
            )
            continue
        spec = _build_spec(name, info, prefix, group)
        if spec is not None:
            yield spec


def describe_unsupported(model: type[BaseModel] = Config) -> dict[str, str]:
    """列出无法自动生成控件的字段及原因, 供测试与诊断使用.

    Returns:
        字段名到原因的映射, 顺序与模型字段顺序一致.
    """
    skipped: dict[str, str] = {}
    for name, info in model.model_fields.items():
        annotation = _unwrap_optional(info.annotation)
        if _build_spec(name, info, "", "") is not None:
            continue
        origin = get_origin(annotation)
        if origin is dict:
            skipped[name] = _UNSUPPORTED_REASONS["dict"]
        elif origin is list:
            skipped[name] = "列表元素类型不支持自动生成控件"
        elif annotation is timedelta:
            skipped[name] = _UNSUPPORTED_REASONS["timedelta"]
        elif _is_model_type(annotation):
            skipped[name] = _UNSUPPORTED_REASONS["BaseModel"]
        else:
            skipped[name] = f"未支持的类型 {annotation!r}"
    return skipped


def get_field_spec(path: str, model: type[BaseModel] = Config) -> FieldSpec:
    """按点号路径取单个字段的元数据.

    Args:
        path: 字段路径, 如 `proxy` 或 `translate_config.baidu_key`.
        model: 起点模型, 默认 `Config`.

    Raises:
        KeyError: 路径不存在或该字段类型不支持自动生成控件.
    """
    head, _, rest = path.partition(".")
    info = model.model_fields.get(head)
    if info is None:
        raise KeyError(f"配置字段不存在: {path}")
    annotation = _unwrap_optional(info.annotation)
    if rest:
        if not _is_model_type(annotation):
            raise KeyError(f"配置字段不是嵌套模型: {path}")
        return _with_path(get_field_spec(rest, annotation), path)
    spec = _build_spec(head, info, "", "")
    if spec is None:
        reason = describe_unsupported(model).get(head, "不支持自动生成控件")
        raise KeyError(f"配置字段 {path} 无法自动生成控件: {reason}")
    return spec


def _with_path(spec: FieldSpec, path: str) -> FieldSpec:
    """复制一份 spec 并替换 path, 用于嵌套字段的完整路径."""
    return replace(spec, path=path)


def get_field_specs(*paths: str, model: type[BaseModel] = Config) -> list[FieldSpec]:
    """按给定顺序批量取多个字段的元数据."""
    return [get_field_spec(path, model) for path in paths]


def check_enum_labels(model: type[BaseModel] = Config) -> list[str]:
    """检查配置里用到的枚举, `names()` 项数是否与成员数一致.

    Returns:
        问题描述列表, 空列表表示全部一致.
    """
    problems: list[str] = []
    seen: set[type[Enum]] = set()

    def check(enum_cls: type[Enum]) -> None:
        if enum_cls in seen:
            return
        seen.add(enum_cls)
        getter = getattr(enum_cls, "names", None)
        if not callable(getter):
            return
        try:
            labels = list(getter())
        except Exception as error:
            problems.append(f"{enum_cls.__name__}.names() 调用失败: {error}")
            return
        members = list(enum_cls)
        if len(labels) != len(members):
            problems.append(f"{enum_cls.__name__}: names() 有 {len(labels)} 项, 但枚举有 {len(members)} 个成员")

    for info in model.model_fields.values():
        annotation = _unwrap_optional(info.annotation)
        if _is_enum_type(annotation):
            check(annotation)
        elif get_origin(annotation) is list:
            args = get_args(annotation)
            item = _unwrap_optional(args[0]) if args else None
            if _is_enum_type(item):
                check(item)
    return problems


@dataclass(frozen=True, slots=True)
class FieldMatch:
    """搜索命中的配置项及其页面归属."""

    spec: FieldSpec
    page: str
    """所属页面名; 为空表示尚未归类."""

    @property
    def label(self) -> str:
        return self.page or "未归类"


def search_fields(keyword: str, *, limit: int = 30) -> list[FieldMatch]:
    """按关键字搜索配置项.

    匹配范围是字段名、中文标签、说明文字与所属页面。排序优先级为
    「标签前缀 > 标签包含 > 字段名包含 > 说明包含 > 页面包含」, 同权重保持 schema 顺序,
    这样输入「代理」时「代理地址」排在「CF Bypass 代理」前面。

    Args:
        keyword: 用户输入; 首尾空白会被忽略, 空串返回空列表.
        limit: 最多返回多少项, 避免下拉列表过长.

    Returns:
        命中项列表, 已按相关度排序.
    """
    term = keyword.strip().lower()
    if not term:
        return []

    ranked: list[tuple[int, int, FieldMatch]] = []
    for index, spec in enumerate(iter_field_specs(recursive=True)):
        if spec.key in HIDDEN_FIELDS:
            continue
        # 嵌套字段 (如 translate_config.baidu_key) 用顶层字段名回落到所属页面
        page = FIELD_PAGES.get(spec.key) or FIELD_PAGES.get(spec.path.split(".")[0], "")
        title = (spec.title or "").lower()
        if title.startswith(term):
            rank = 0
        elif term in title:
            rank = 1
        elif term in spec.key.lower():
            rank = 2
        elif term in (spec.description or "").lower():
            rank = 3
        elif term in page.lower():
            rank = 4
        else:
            continue
        ranked.append((rank, index, FieldMatch(spec=spec, page=page)))

    ranked.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in ranked[:limit]]
