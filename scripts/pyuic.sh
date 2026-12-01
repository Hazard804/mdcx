#!/usr/bin/env bash
# 重新生成由 Qt Designer 维护的界面代码。
#
# 注意: 主窗口 mdcx/views/MDCx.py 不在本脚本范围内。
# 该文件虽是 pyuic6 生成后落地, 但此后长期手工维护, 已是主窗口 UI 的唯一来源:
# 允许按固定坐标新增/调整控件, 直接改 .py 即可。配套的 MDCx.ui 因与运行界面存在
# 布局漂移而移除, 且 pyuic6 的控件自动编号规则会让 label/layoutWidget 之类的名字
# 漂移, 导致控制器里 self.Ui.<name> 的引用静默失效, 因此禁止对主窗口执行 pyuic6.
set -euo pipefail

cd "$(dirname "$0")/.."

# 优先使用 PATH 中的 pyuic6, 其次项目虚拟环境, 最后退回 PyQt6 模块入口.
if command -v pyuic6 >/dev/null 2>&1; then
    PYUIC=(pyuic6)
elif [ -x ".venv/Scripts/pyuic6.exe" ]; then
    PYUIC=(".venv/Scripts/pyuic6.exe")
elif [ -x ".venv/bin/pyuic6" ]; then
    PYUIC=(".venv/bin/pyuic6")
else
    PYUIC=(python -m PyQt6.uic.pyuic)
fi

# 裁剪窗口: .ui 与 .py 保持同步, 可以随时重新生成.
"${PYUIC[@]}" mdcx/views/posterCutTool.ui -o mdcx/views/posterCutTool.py
