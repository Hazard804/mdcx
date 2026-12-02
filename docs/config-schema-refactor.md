# 配置层 Schema 驱动重构方案

本文档用于指导把配置界面从「手写绝对坐标 + 三处手工读写」迁移到「单一声明 + 控件工厂生成」，目标是在不破坏现有 `self.Ui.<控件名>` 引用体系的前提下，把新增配置项的固定成本从「改 6 处」降到「声明 1 处」。

## 一、问题现状

### 1.1 体量

| 位置 | 规模 |
| --- | --- |
| `mdcx/views/MDCx.py` | 11473 行，447 处 `setGeometry`，450 个 QLabel、167 个 QCheckBox、114 个 QLineEdit、107 个 QRadioButton |
| `mdcx/controllers/main_window/main_window.py` | 3479 行，483 处 `self.Ui.` 直接引用 |
| `mdcx/controllers/main_window/load_config.py` | 1125 行，414 处 `self.Ui.` |
| `mdcx/controllers/main_window/save_config.py` | 771 行，338 处 `self.Ui.` |
| `mdcx/config/models.py` | 1036 行，`default_config.json` 展开后 221 个叶子字段 |

配置页由 12 个 tab 组成：刮削目录、刮削模式、刮削网站、下载、命名、翻译、字幕、水印、NFO、演员、网络、高级。

### 1.2 同一个配置项要改 6 处

新增一个配置项的完整路径：

1. `mdcx/config/models.py` —— 加字段与默认值
2. `resources/config/default_config.json` —— 加默认值
3. `mdcx/config/enums.py` —— 若涉及新枚举，还要同时维护成员与 `names()` 列表
4. `mdcx/views/MDCx.py` —— 手写标签、输入框、坐标，必要时重算所属 `scrollAreaWidgetContents` 的总高度并下移后续所有控件
5. `mdcx/controllers/main_window/load_config.py` —— 手工 `setText` / `setChecked` / `setValue`
6. `mdcx/controllers/main_window/save_config.py` —— 手工反向读取

若该控件是运行时创建的，还要在 `tests/test_ui_manual_widgets.py` 的 `RUNTIME_CREATED` 白名单里登记。

### 1.3 实测成本

`feat: avfan 支持配置 cookie`（提交 `e30da5c`）本质只是「加一个填 cookie 的输入框」，实际改动 10 个文件 270 行，其中 `main_window.py` 独占 156 行，几乎全是重复的 Qt 样板代码。

`feat: 为跳过失败文件增加界面开关`（提交 `f87368d`）是加一个复选框，也动了 4 个文件。

最近 60 个提交里，配置相关文件的出现次数：`main_window.py` 10 次、`default_config.json` 9 次、`models.py` 9 次、`test_config_conversion.py` 8 次、`MDCx.py` 7 次、`enums.py` 6 次、`save_config.py` 5 次、`load_config.py` 5 次。加配置是全项目最高频的开发动作，每次都要交这笔固定税。

### 1.4 已经暴露的静默故障

- **内容被裁掉且不报错**：每个 tab 的 `scrollAreaWidgetContents` 高度是写死的（1260 / 1640 / 1770 / 2000 / 2470 / 2630 / 3660 …），且 `setWidgetResizable(False)`。新增控件后若忘记改高度，超出部分直接不可见，没有任何提示。
- **tab 栏溢出**：12 个 tab 在 796px 宽度内已经放不下，右侧出现滚动箭头。
- **底部栏遮挡**：配置页底部保存栏 `label_config` 位于 `y=620`、高 74，而滚动区高 658（`0..658`），两者重叠 38px，压住内容区。
- **枚举标签错位风险**：`Switch` 有 20 个成员，但 `names()` 只有 19 项。当前靠 `zip` 截断「恰好」让废弃项没有标签，一旦新增成员时漏改 `names()`，所有后续标签会整体错位。

### 1.5 已经有人在用补丁扛

`main_window.py` 里有三个运行时手写 UI 函数：

- `_setup_fc2ppvdb_cookie_ui`（约 100 行）
- `_setup_avfan_cookie_ui`（约 90 行）
- `_setup_baidu_translate_ui`（约 70 行）

它们做的是同一件事：往已有 `QGridLayout` 追加「标签 + 输入框 + 校验按钮 + 结果标签」，并且各自把「把下方控件整体下移 delta_y」的逻辑复制了一遍。这说明痛点已经存在，只是没有统一方案。

### 1.6 元数据在浪费

`Config` 模型里已有 `title` 与部分 `description`，枚举已有 `names()` 中文标签，但 UI 全部另写一遍文案；`description` 从未展示；控件名是 `label_151`、`label_316` 这类自动编号，无法从名字判断用途。

## 二、目标与非目标

### 目标

- 配置字段的「声明」只有一处：Pydantic 模型（含少量 UI 专有元数据）。
- 从声明派生：Qt 控件、读取、写入、默认值、校验、字段说明。
- 新增配置项不再需要手工计算坐标、手工改滚动区高度、手工登记控件名。
- 为后续「配置搜索 / 字段级校验 / 布局自适应 / JSON Schema 导出」留出稳定基础。

### 非目标

- 不重写整个主窗口布局（固定坐标改布局管理器是二期之后的事）。
- 不改变现有配置文件的存储格式与迁移流程（继续走 `migrations.py`）。
- 不在本期迁移全部 12 个 tab，只迁移「本来就是运行时生成」的三处，验证工厂可用性。
- 不改动 `self.Ui.<控件名>` 的引用方式，避免一次性破坏 800+ 处引用。

## 三、架构设计

分三层，自下而上：

```
mdcx/config/models.py        配置模型（真值来源，已有）
        ↓ 反射
mdcx/config/schema.py        字段元数据 FieldSpec（本期新增）
        ↓ 消费
mdcx/views/config_form.py    Qt 控件工厂（本期新增）
        ↓ 产出
配置页 / 运行时动态区域        控件实例（控件的读写由工厂负责）
```

关键约定：**控件实例与 FieldSpec 一起交给工厂读写**，业务代码不再逐个 `setText` / `isChecked`。

### 3.1 FieldSpec

`mdcx/config/schema.py` 提供：

```python
@dataclass(frozen=True, slots=True)
class FieldSpec:
    key: str                      # 配置字段名，也是 Config 的属性名
    path: str                     # 点号路径，支持嵌套模型，如 translate_config.baidu_key
    title: str                    # 中文标签，来自 Field(title=...)
    description: str              # 说明文字，来自 Field(description=...)
    control: ControlKind          # 控件类型
    default: Any                  # 默认值
    options: tuple[Option, ...]   # 下拉/多选项，单选枚举与 Literal 用
    value_type: type | None       # 枚举类或基础类型
    secret: bool                  # 是否敏感（密钥类，输入框用密码模式）
```

`ControlKind` 覆盖的控件类型：

| ControlKind | 判定条件 | 控件 |
| --- | --- | --- |
| `BOOL` | `bool` | QCheckBox |
| `INT` | `int` | QSpinBox |
| `INT_SLIDER` | `int`，且 spec 显式指定范围 | QSlider + QLCDNumber |
| `FLOAT` | `float` | QDoubleSpinBox |
| `TEXT` | `str` | QLineEdit |
| `MULTILINE` | `str`，且 spec 显式指定 | QPlainTextEdit |
| `PATH` | `str`，且 spec 显式指定 | QLineEdit + 选择按钮 |
| `SELECT` | `Literal[...]` / 单值 Enum | QComboBox |
| `MULTI_SELECT` | `list[Enum]` | 多选 QCheckBox 组 |
| `STR_LIST` | `list[str]` | QLineEdit（逗号分隔，经 `str_to_list`） |

复杂结构（`dict[Website, SiteConfig]`、`dict[CrawlerField, FieldConfig]`、`type_field_configs`）不在自动生成范围，继续保留现有专用对话框（如 `site_priority_dialog.py`）。schema 层遇到这些类型直接跳过，不报错。

### 3.2 枚举标签

- 枚举有 `names()` 且长度与成员数一致 → 直接用。
- 长度不一致 → 逐个成员回退到 `member.name`，并通过日志告警，**不静默截断**。
- 没有 `names()`（如 `Website`、`Language`）→ 回退到 `member.name`，需要中文标签的字段在 spec 里显式传 `options` 覆盖。

### 3.3 控件工厂

`mdcx/views/config_form.py` 提供：

```python
create_widget(spec) -> QWidget          # 按 spec 造控件
write_widget(spec, widget, value)       # 配置值 → 控件
read_widget(spec, widget) -> Any        # 控件 → 配置值
make_label(spec) -> QLabel              # 统一标签（130px 定宽、右对齐）
append_form_row(grid, row, spec) -> QWidget   # 往现有 QGridLayout 追加一行
```

样式常量集中定义（标签最小宽度、右对齐、输入框圆角边框与 Courier 字体、多行框最小 400×80），替换掉三处 `_setup_*` 里手工复制的 QSS 字符串。

`read_widget` 必须容错：非法输入返回默认值而不是抛异常，避免一个坏值让整页保存失败。

## 四、分期计划

### 一期（本文档对应实现）

1. 新增 `mdcx/config/schema.py`：字段反射、控件类型推断、枚举选项解析。
2. 新增 `mdcx/views/config_form.py`：控件工厂与读写。
3. 用工厂重写三处运行时手写 UI，消除重复的下移逻辑。
4. 新增 `tests/test_config_schema.py`：全字段可提取、枚举标签对齐、各类型 write→read 往返一致。
5. 现有页面布局、控件名、`self.Ui.` 引用全部保持不变。

一期完成后，新增同类配置项（如再接入一个需要 cookie 的站点）只需在 `models.py` 加字段 + 在 `_setup_*` 加一行调用。

### 二期（已完成，见第八节）

把配置页从固定坐标改为布局管理：

- 消除写死的 `scrollAreaWidgetContents` 高度，内容自适应。
- 修掉底部保存栏与内容区的 38px 重叠。
- 每个 tab 迁移后必须通过 `tests/test_ui_manual_widgets.py`。

### 三期

产品级改进：

- 配置搜索（221 个字段目前只能靠翻 tab 找）。
- 字段级实时校验与就地提示。
- 悬停展示 `description`。
- 导出 JSON Schema，供 CLI / 未来的 Web UI 复用（`todo.md` 中 rjsf 遗留项）。

## 五、风险与验证

| 风险 | 应对 |
| --- | --- |
| 控件名漂移导致 `self.Ui.xxx` 失效 | 一期不改任何现有控件名；改动后跑 `tests/test_ui_manual_widgets.py` |
| 枚举 `names()` 与成员数不一致 | schema 层显式校验并回退 + 单元测试断言，暴露 `Switch` 现存问题 |
| 读取容错导致脏值静默回退 | `read_widget` 回退时输出 warn 级日志，带上字段名 |
| 固定坐标下移逻辑被改坏 | 抽出公共函数保持行为一致，改动后离屏渲染截图核对 |
| 影响打包 | 只新增文件，不改 `pyproject.toml` 与构建脚本；新增文件均位于 `mdcx/` 包内，会被现有打包流程带上 |

验证手段：

- `python -m pytest tests/test_config_schema.py tests/test_ui_manual_widgets.py tests/test_config_conversion.py`
- 离屏渲染配置页截图，确认三处动态区域没有重叠与截断
- `ruff format mdcx/ tests/` 与 `ruff check mdcx/ tests/`

## 六、一期验收标准

- [x] `schema.py` 能枚举 `Config` 全部标量字段，无一抛异常。
- [x] `Switch.names()` 长度不一致会被发现（测试或运行期告警）。
- [x] `config_form.py` 对 10 种 `ControlKind` 均能 `create → write → read` 往返一致。
- [x] 三处 `_setup_*` 改为调用工厂，控件名与行为不变，代码行数显著下降。
- [x] `tests/test_ui_manual_widgets.py`、`tests/test_config_conversion.py`、`tests/test_config_schema.py` 全绿。
- [x] 配置页离屏截图无重叠、无截断。

## 七、一期实施记录

### 交付物

| 文件 | 状态 | 说明 |
| --- | --- | --- |
| `mdcx/config/schema.py` | 新增 | `ControlKind` / `Option` / `FieldSpec`、`iter_field_specs()`、`get_field_spec()`、`describe_unsupported()`、`check_enum_labels()` |
| `mdcx/views/config_form.py` | 新增 | `create_widget()` / `read_widget()` / `write_widget()` / `make_label()` / `append_form_row()` / `append_action_row()` |
| `tests/test_config_schema.py` | 新增 | 22 个用例，覆盖元数据提取、枚举标签、各控件往返、非法值回退 |
| `mdcx/controllers/main_window/main_window.py` | 修改 | 三处 `_setup_*` 接入工厂，净减 87 行；抽出 `_shift_children_below()` 消除两份重复的下移循环 |
| `mdcx/config/enums.py` | 修改 | 补齐 `Switch.names()` 缺失的废弃项标签 |
| `mdcx/config/models.py` | 修改 | 四个 cookie 字段声明 `json_schema_extra={"control": "multiline"}` |

### 覆盖情况

`Config` 顶层 148 个字段中，142 个可自动生成控件，跳过的 6 个均在 `describe_unsupported()` 中给出原因：`field_configs` / `type_field_configs` / `site_configs`（键值集合）、`translate_config`（嵌套模型，`recursive=True` 可展开）、`timed_interval` / `rest_time`（时长类型）。

### 实施中修正的两个既有问题

1. **`Switch.names()` 少一项**：枚举有 20 个成员但只给了 19 个标签，原先靠 `zip` 截断「恰好」让废弃项没有标签。现在补齐，并由 `check_enum_labels()` 在测试里守住。
2. **cookie 字段被推断成单行框**：`javdb` / `fc2ppvdb` / `javbus` / `avfan` 都是 `str`，反射出来是 `TEXT`（QLineEdit），但界面原本用的是 `QPlainTextEdit`。首次接入时 `set_avfan_cookie` 信号连接直接抛 `AttributeError`。改在模型侧声明 `control=multiline`，因为「这个字段要几行」属于字段自身属性，不该在每处调用点重复。

### 与计划的偏差

`_setup_baidu_translate_ui` 只部分接入：标签改用 `make_label(align_to=self.Ui.label_80)`，下移循环改用 `_shift_children_below`，但两个输入框仍通过 `_clone_translate_line_edit()` 复制 `lineEdit_deepl_key` 的尺寸策略与样式。原因是该区域插在既有 `gridLayout_32` 里，输入框的 `minimumSize(300, 30)` 与 `Fixed/Minimum` 尺寸策略会直接影响整列宽度，用工厂的默认策略会改变翻译页的列宽比例。待二期把该 tab 整体迁到布局管理器时一并解决。

### 验证结果

- `pytest tests/`：984 passed，27 skipped。
- 离屏渲染核对几何：网络页 `gridLayout_10` 为 8 行（javdb / javbus / fc2ppvdb / avfan 各占「输入框 + 按钮」两行），内容高度 1780 大于子控件最低底边 1651，无截断；`label_baidu_appid` 的最小/最大尺寸与 alignment 和 `label_80` 完全一致，`lineEdit_baidu_appid` 的样式字符串与 `lineEdit_deepl_key` 逐字符相同。
- `ruff format mdcx/ tests/` 与 `ruff check mdcx/ tests/` 均通过。

## 八、二期实施记录

二期的目标不是重写 12 个 tab 的控件，而是**在运行时把三层容器换成布局**。这样 `MDCx.py` 一行都不用改，`load_config` / `save_config` 里 800 多处 `self.Ui.<name>` 引用也完全不受影响。

### 结构现状

12 个 tab 的滚动内容区下只有 2~10 个直接子控件，且**全部是 QGroupBox**（NFO 页多一个散件）。分组内部共 60 个，其中 34 个只包一个 `layoutWidget`（内含 QGridLayout），26 个包着 `layoutWidget` 加若干散件（说明文字、按钮、复选框）。

所以只需要改三层：

```
tab            → QVBoxLayout 包住 QScrollArea
  scrollArea   → widgetResizable(True)
    content    → QVBoxLayout 按原 y 顺序排布分组
      groupBox → 单子控件: QVBoxLayout；多散件: 按 y 分行，同行进 QHBoxLayout
```

### 新增工具

`mdcx/views/config_form.py`：

| 函数 | 作用 |
| --- | --- |
| `relayout_group_box(container)` | 分组内部改布局，返回 `single` / `rows` / `skip`；对没有布局的子容器（如 `QFrame`）递归展开 |
| `relayout_scroll_content(area)` | 内容区改垂直布局、清掉写死的最小高度、打开 `widgetResizable`、按堆叠语义重算高度 |
| `relayout_settings_tabs(tab_widget)` | 每个 tab 内的滚动区铺满 tab |

调用点只有一个：`Init_Ui()` 末尾的 `_relayout_settings_pages()`，此时运行时追加的控件（cookie 行、百度凭据）都已就位。

### 同时删除的死代码

布局接管后，手工挪位逻辑全部失效并已移除：

- `_shift_children_below()`（模块级，一期抽出用于消除两份重复的下移循环）
- `_expand_cookie_group()`（网络页 cookie 分组的坐标扩展）
- `_setup_baidu_translate_ui()` 里的 `delta_y` 与三处 `setGeometry`

`_setup_fc2ppvdb_cookie_ui` / `_setup_avfan_cookie_ui` 现在各只剩一次 `_append_cookie_row()` 调用。

### 实施中遇到的三个坑

1. **`QVBoxLayout.sizeHint()` 在 `hasHeightForWidth` 时取最大值而不是累加**。分组里有自动换行标签时 hfw 会一路向上传播，算出来的内容高度远小于实际需要（刮削网站页实测 964 vs 实际 1874），下半部分控件直接跑到可视区外。`_required_content_height()` 绕开该逻辑按「垂直堆叠」直接累加。
2. **内容区残留 `setMinimumHeight`**。`MDCx.py` 给每个 `scrollAreaWidgetContents` 都写了固定最小高度（860~3660），不清掉的话 `setWidgetResizable(True)` 也无法按布局收缩。
3. **`QPlainTextEdit` 的 `sizeHint` 固定是 192**。交给布局后 cookie 输入框会被拉到 192px 高，一个分组只能放下一两个站点。改为按字段声明的高度收口（工厂侧用 `MULTILINE_MAX_HEIGHT=96`，静态控件按原 `minimumHeight`）。

另一个必须注意的点：`groupBox_35` 与 `layoutWidget2` 被站点优先级面板 `hide()` 了，计算内容高度时必须跳过隐藏控件，否则会多算 1000px 留下大块空白。

### 效果

- 12 个 tab 内容区高度全部由内容决定，不再有写死的数值。
- 底部保存栏与滚动区的 38px 重叠消除（tab 容器高度收窄到 `label_config` 上沿）。
- 12 个 tab 在 796px 宽度内不再溢出（原先右侧出现滚动箭头）。
- 一级布局检查：12 个 tab「内容高度 ≥ 可见子控件底边」全部通过；分组级检查 0 溢出。

### 验证结果

- `pytest tests/`：994 passed，27 skipped（新增 6 个布局迁移测试）。
- `ruff format mdcx/ tests/` 与 `ruff check mdcx/ tests/` 通过。
- 离屏渲染逐 tab 核对：网络页 cookie 输入框回到约 80px 高、四个站点可依次滚动查看；翻译页百度两行与 DeepL 两行左对齐一致；刮削目录页路径框与「选择目录」按钮同行对齐。

### 仍未处理（留给三期）

- `MDCx.py` 里那 447 处 `setGeometry` 与写死的内容高度现在已是死数据，可以逐步清理。
- 多散件分组现在是「按 y 分行」自动推断，个别分组的横向拉伸比例与原手排版略有差异，需要时再逐个微调。
- 主窗口仍是 `setFixedSize`，窗口本身不可缩放；布局已就位，放开尺寸限制是后续可以单独做的事。

## 九、遗留清理与窗口可缩放

二期末尾留了三项：配置页死数据、多散件分组的拉伸比例、主窗口不可缩放。这一节记录它们的处理方式。

### 9.1 清掉配置页的固定尺寸死数据

`MDCx.py` 里 12 个配置 tab 各有一对：

```python
self.scrollArea_N.setWidgetResizable(False)
self.scrollAreaWidgetContents_X.setGeometry(QtCore.QRect(0, 0, 760, 1770))
```

布局接管后这两行只剩「误导后来者以为还要维护高度」的作用。改为 `setWidgetResizable(True)` 并删除内容区的 `setGeometry`，让文件本身表达的意图与运行时一致。

`site_priority_dialog._hide_legacy_field_website_group()` 里那两行 `setMinimumHeight(1330)` + `resize()` 同理删除——隐藏的分组会被高度计算跳过，手工撑高只会留下空白。

### 9.2 多散件分组的三个排版问题

「按 y 分行」的推断在工具页暴露了三个问题，都已收口在 `config_form.py`：

| 问题 | 原因 | 处理 |
| --- | --- | --- |
| 按钮被拉成整行横条 | 交给布局后控件拿到的都是 `Preferred` | `_apply_row_size_policy()`：按钮/下拉框按设计宽度固定，输入框改 `Expanding` |
| 同一行的按钮跑到最左边 | 容差合并时 y 更小的按钮先入行，行内没有排序 | 分行后按 `x` 再排一次 |
| 按钮与输入框被拆成两行 | 设计稿里按钮高 40 居中、输入框高 30，y 差 10 | `ROW_TOLERANCE` 由 8 调到 12 |

### 9.3 紧凑列表行被压扁

下载页「图片下载失败时…」那组复选框，原先靠容器的固定高度把多余空间均分到各行（视觉行高约 28px）。改成布局后容器只拿到 `sizeHint()` 的 16px，每行挤成一条。

`normalize_compact_rows()` 只处理「行内全是 `QCheckBox` / `QRadioButton` / `QLabel`」的水平布局，把行高补到 28；含输入框、按钮的行不受影响。

### 9.4 窗口可缩放

`Init_Ui` 里的 `setFixedSize()`（mac 平台保留）改为 `setMinimumSize(1089, 700)`，然后在 `Init_Ui` 末尾调用 `_apply_adaptive_layout()`：

```
centralwidget   QHBoxLayout：[侧边栏固定 210] + [stackedWidget 伸展]
  widget_setting  QVBoxLayout：[导航按钮 341] + 弹簧 + [版本信息贴底]
  page_setting    QVBoxLayout：[tabWidget 伸展] + [底部保存栏 74]
  page_log        QVBoxLayout：[按钮行] + log_view_main(3) + log_view_request(2)
  page_net        QVBoxLayout：[按钮行] + log_view_net
  page_tool       QVBoxLayout：[scrollArea_10] + 复用 relayout_*
  page_about      QVBoxLayout：[textBrowser_about]
  page_main       保持绝对坐标，只让路径行与右侧结果列表跟随
```

**主界面为什么不做整体布局**：封面区里的海报由刮削结果按图片实际尺寸 `resize()`（`label_poster.resize(poster_pix[3], poster_pix[4])`），交给布局会被布局覆盖，所以只把富余的宽高让给右侧结果列表，信息区位置不变。

### 9.5 实施中遇到的坑

1. **`QPushButton` 在这套 QSS 下的 `sizeHint` 只有 20px 左右**。底部保存栏交给布局后，「保存」被压成一个字。按设计稿宽度设 `setMinimumWidth()` 兜住。
2. **隐藏页面不会执行布局**。`stackedWidget` 里没显示的页面，其子控件几何仍是设计值，`_place_floating_widgets()` 拿到的是旧尺寸；改为 `currentChanged` + `QTimer.singleShot(0)`，等布局落定再摆。
3. **`QGroupBox` 挂着设计稿的 `setMaximumSize(739, …)`**。布局化后分组宽度卡在 739，右侧留一大条空白；`relayout_scroll_content()` 里把最大宽度放开。
4. **`LogView` 的 `sizePolicy` 是 `Preferred`**，不改成 `Expanding` 就停在 `sizeHint` 高度，日志页底部一直空着。
5. **无边框窗口没有系统边框**。默认配置就是 `window_title=hide`，`setFixedSize` 去掉后窗口会彻底拉不动；在 `nativeEvent` 里接管 Windows 的 `WM_NCHITTEST`，直接回 hit-test 结果让系统处理边缘缩放，非 Windows 走 `startSystemResize()` 兜底。

### 9.5.1 一个会让程序「闪一下就退出」的坑

`nativeEvent` 的第一版写成：

```python
if ...:
    ...
return super().nativeEvent(eventType, message)   # ← 进程直接消失
```

现象是：黑框里打印完运行时常量就没了，没有 traceback、没有 Qt 警告，`exit code` 是 `0xC000041D`（`STATUS_FATAL_USER_CALLBACK_EXCEPTION`，即异常从窗口过程里逃出去）。用 `faulthandler` 只能看到主线程停在 `self.show()`，再往里就没有 Python 帧了。

定位过程最后是靠「记录 nativeEvent 收到的消息序列」收口的：第一条消息是 `WM_WINDOWPOSCHANGING(0x0046)`，进到 `super().nativeEvent()` 就崩。**PyQt6 里在重写的 `nativeEvent` 内回调基类实现会触发访问违例**；`QWidget` 的默认实现本来就只表示「不处理」，直接 `return False, 0` 语义完全等价。

同时补了两个约束：`message` 只有在 `windows_generic_MSG` / `windows_dispatcher_MSG` 事件类型下才是 `MSG` 指针，其他类型指向的是别的结构体，必须先判类型再 `from_address`。三条都写进了 `tests/test_window_layout.py`。

### 9.6 窗口尺寸记忆

尺寸写到配置目录的 `ui_state.json`（`manager.data_folder`），不污染 `config.json`：这不是一项需要用户理解的配置，放在配置文件里反而要跟着走迁移流程。`showEvent` 只在首次显示时恢复，从托盘恢复保持当前大小。

### 9.7 验证

- `pytest tests/`：1003 passed，27 skipped（新增 `tests/test_window_layout.py` 9 个用例）。
- 离屏渲染 1089×700 / 1280×800 / 1600×1000 三档，6 个页面 × 12 个配置 tab 逐张核对：滚动区「内容高度 ≥ 可见子控件底边」全部通过，分组级 0 溢出。
- `ruff check mdcx/ tests/` 与 `ruff format` 通过。

## 十、三期：配置项搜索

12 个标签页、150 多个字段，找一个设置项只能靠翻页用肉眼扫。这一节记录搜索功能的实现。

### 10.1 交互

`Ctrl+F` 唤出浮层：输入关键字实时过滤，`↑↓` 选择、`Enter` 跳转、`Esc` 关闭。选中后切到字段所在页面、滚动到控件、闪一次蓝色边框（1.6 秒）。

浮层的配色取自当前 `QPalette`，明暗主题都跟随，不需要各写一套 QSS。

### 10.2 两张索引表

`mdcx/config/pages.py` 里维护两份数据：

| 表 | 内容 | 用途 |
| --- | --- | --- |
| `FIELD_PAGES` | 字段 → 页面名 | 搜索结果里显示「在哪一页」，没有它字段就无从定位 |
| `FIELD_WIDGETS` | 字段 → 主控件名 | 跳转时直接找到控件，不依赖命名巧合 |

两张表都是**一次性从 `load_config.py` / `save_config.py` 的赋值关系生成**的：用 AST 找 `self.Ui.<控件>.<setter>(manager.config.<字段>)`，得到控件与字段的双向关系；「字段 → 页面」再叠加运行时「控件 → 标签页」的遍历结果。少数没有静态绑定的字段（cookie 多行框、工具页输入框）手工归类。

这不是又一处「新增字段就要手改」的负担：`tests/test_config_search.py` 会断言每个字段都有页面，`tests/test_window_layout.py` 会断言表里的控件名都还存在。漏了会直接失败并打印字段名。

### 10.3 三级定位

`_locate_config_field()` 按可靠性从高到低命中：

1. **绑定表**：`FIELD_WIDGETS[字段]` 给出的控件名，在 `tabWidget` / `page_tool` / `page_main` 里查，再用 `_tab_of_widget()` / `_page_of_widget()` 反推它属于哪个容器；
2. **命名约定**：`lineEdit_<字段>` / `checkBox_<字段>` 等前缀逐一尝试；
3. **标签文字**：在目标标签页里按 `title` 匹配 `QLabel`（归一化掉冒号和空格）。

实测 155 个可搜索字段中 **155 个都能定位到具体控件**，包括工具页的「本地目录」与主界面的「显示海报」。

之所以需要第 1 级：控件名并不总等于字段名（`media_path` → `lineEdit_movie_path`），文案也不总等于标题（`use_proxy` 显示「使用代理」，标题是「代理类型」），靠第 2、3 级只能覆盖一半。

### 10.4 结果排序

`search_fields()` 按「标签前缀 > 标签包含 > 字段名包含 > 说明包含 > 页面包含」打分，同分保持 schema 顺序。输入「代理」时「代理类型」「代理地址」排在「Cloudflare Bypass代理地址」之前。

字段说明（`Field(description=...)`）在这里第二次派上用场：`cookie` 这种关键字在标题里没有，靠给 `javdb` / `javbus` / `fc2ppvdb` / `avfan` 补上说明后，搜 "cookie" 才能一次列出四个站点。

### 10.5 验证

- `tests/test_config_search.py` 10 个用例：字段全覆盖、页面名合法、标签页顺序、空关键字、排序、英文名命中、cookie 命中、嵌套字段回落、limit、隐藏字段。
- `tests/test_window_layout.py` 增加「绑定表控件存在」用例，`tests/` 合计 1014 passed。
- 离屏实测三种跳转：配置页字段（水印大小 → 水印 tab）、工具页字段（本地磁盘路径 → 工具页）、主界面字段（显示海报 → 主界面），均正确定位并高亮。
- 暗色主题下浮层对比度正常（背景/文字/选中态均取自 palette）。

### 10.6 后续可做

- 字段说明仍只有 7 个字段写了 `description`，补全后搜索结果会更可读，控件 tooltip 也会更有用。
- 搜索目前只定位不修改；「在结果里直接改值」需要控件工厂全面接管配置页渲染，属于更彻底的改造。
