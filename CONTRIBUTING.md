# 开发

## 环境准备

### 依赖

* [uv](https://docs.astral.sh/uv/getting-started/installation/)

### clone

```bash
git clone https://github.com/HG6chan/mdcx.git
cd mdcx
uv sync --all-extras --dev
uv run pre-commit install
uv pip install -e .
```

## Run

启动 qt 版本

```bash
uv run main.py
```

## Test

Python 侧使用 pytest

```bash
uv run pytest
```

## 如何添加新配置项

1. 在 `mdcx/config/models.py` `Config` 类中添加配置字段及默认值
2. 通过 `from mdcx.models.config.manager import manager` 导入配置, 并通过 `manager.config.<key>` 访问配置项
3. 按下一节所述在设置界面中添加对应的控件, 修改 `mdcx/controllers/main_window/` 目录下 `load_config.py` 及 `save_config.py`, 以实现 UI 绑定

## 如何修改图形界面

主窗口和裁剪窗口的维护方式不同, 不要混用:

**主窗口 (`mdcx/views/MDCx.py`)**

* 该文件最初由 pyuic6 生成, 此后长期手工维护, 现在是主窗口 UI 的唯一来源, **直接编辑即可**
* 配套的 `MDCx.ui` 已移除: 它与实际运行界面存在布局漂移 (用 Designer 打开看到的和用户看到的不一样)。**禁止**对主窗口执行 `pyuic6`: 重新生成会让手工新增的控件 (如 `checkBox_skip_failed_files`) 丢失, 并让 `label_601`、`layoutWidget1` 这类由 pyuic6 自动编号的控件名漂移, 控制器里的 `self.Ui.<name>` 引用随即失效
* 界面为固定坐标布局 (`setGeometry`), 新增控件或增高控件后, 必须同步调整下方所有控件的 `y` 值, 否则会重叠遮挡
* **禁止**对该文件执行 `ruff format`: 它会重排数千行, 产生无法审阅的 diff。`ruff.toml` 已排除 `**/views/*.py`, 但显式传文件路径会绕过该排除, 因此格式化请用目录级命令 (`ruff format mdcx/`), 不要写 `ruff format mdcx/views/MDCx.py`

**裁剪窗口 (`mdcx/views/posterCutTool.ui`)**

* `.ui` 与 `posterCutTool.py` 保持同步, 可用 Qt Designer 或 Qt Creator 编辑
* 修改后运行 `./scripts/pyuic.sh` 重新生成 `posterCutTool.py`

**其他**

* 如需设置控件事件等, 需修改 `mdcx.controllers.main_window.init.Init_Singal`
* 所有事件处理函数均在 `mdcx/controllers/main_window/main_window.py` 及 `mdcx/controllers/main_window/handlers.py`
* `tests/test_ui_manual_widgets.py` 会校验主窗口的手工控件仍然存在, 误用 pyuic6 重新生成会导致该测试失败

## 代码结构说明

```bash
mdcx
├── mdcx # 源代码目录
│   ├── config # 配置管理
│   ├── controllers # Qt UI 控制器
│   │   └── main_window
│   ├── crawlers # 各网站爬虫
│   ├── models # 业务逻辑
│   │   ├── base
│   │   ├── core
│   │   └── tools
│   ├── utils
│   └── views # Qt UI 定义
├── scripts # 开发/构建脚本
│   ├── build.sh # 构建 Qt 版本
│   ├── changelog.sh # 生成变更日志模板
│   └── pyuic.sh # 从 Qt UI 生成 Python 代码
└── tests # 测试
```
