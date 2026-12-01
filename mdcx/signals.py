from typing import Literal

from PyQt6.QtCore import QObject, pyqtSignal

from .models.log_hub import (
    CHANNEL_MAIN,
    CHANNEL_NET,
    CHANNEL_REQUEST,
    LEVEL_ERROR,
    current_log_number,
    log_hub,
)
from .models.types import ShowData
from .utils import singleton


@singleton
class Signals(QObject):
    # region signal
    scrape_info = pyqtSignal(str)
    exec_set_main_info = pyqtSignal(ShowData)  # 主界面更新番号信息
    change_buttons_status = pyqtSignal()
    reset_buttons_status = pyqtSignal()
    set_label_file_path = pyqtSignal(str)
    label_result = pyqtSignal(str)
    logs_failed_settext = pyqtSignal(str)  # 失败面板添加信息日志信号
    view_success_file_settext = pyqtSignal(str)
    exec_set_processbar = pyqtSignal(int)  # 进度条信号量
    exec_exit_app = pyqtSignal()  # 退出信号量
    view_failed_list_settext = pyqtSignal(str)
    exec_show_list_name = pyqtSignal(str, ShowData, str)
    logs_failed_show = pyqtSignal(str)  # 失败面板添加信息日志信号

    # endregion
    def __init__(self):
        super().__init__()
        # 刮削流程的停止标志; 日志写入不再受它影响, 否则停止过程中的关键日志会丢失
        self.stop = False

    def add_log(self, *text):
        """记录一条网络请求明细, 显示在「请求日志」面板。

        请求日志本身只有 URL, 来源番号取自当前刮削任务的上下文
        (见 :func:`mdcx.models.log_hub.set_log_number`); 不在任务内时退回按内容提取。
        """
        if not text:
            return
        log_hub.write(CHANNEL_REQUEST, " ".join(str(item) for item in text), source=current_log_number() or None)

    def show_traceback_log(self, text):
        """异常堆栈专用入口: 整块强制标记为错误级别。

        普通业务日志请用 :meth:`show_log_text`, 级别会按内容推断。
        历史上这里有大量误用 (「🔎 遍历待刮削目录」「🎉 全部完成」等都被标成红色),
        已清理, 并由 tests/test_log_levels.py 守着不再回退。
        """
        print(text)
        log_hub.write(CHANNEL_MAIN, text, level=LEVEL_ERROR, source=current_log_number() or None)

    def show_log_text(self, text):
        """业务日志的统一入口, 显示在「刮削日志」面板。

        保留原签名: 371 个调用点无需改动, 级别与来源番号由 LogHub 按行推断;
        刮削任务内优先用任务的番号上下文, 比从文本里猜更准。
        """
        log_hub.write(CHANNEL_MAIN, text, source=current_log_number() or None)

    def show_scrape_info(self, before_info=""):
        self.scrape_info.emit(before_info)

    def show_net_info(self, text):
        """网络连通性检测日志, 显示在「网络检测」面板。"""
        log_hub.write(CHANNEL_NET, text)

    def set_main_info(self, show_data=None):
        if show_data is None:
            show_data = ShowData.empty()
        self.exec_set_main_info.emit(show_data)

    def show_list_name(self, status: Literal["succ", "fail"], show_data: ShowData, real_number=""):
        self.exec_show_list_name.emit(status, show_data, real_number)


signal_qt = Signals()
signal: Signals = signal_qt


def set_signal(signal_instance: Signals):
    global signal
    signal = signal_instance
