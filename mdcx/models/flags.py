import os
from asyncio import Event
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypedDict

from .enums import FileMode
from .types import ScrapeResult

# 本次运行中失败文件的记录上限，避免长时间运行不断累积
MAX_FAILED_SESSION = 5000


class FileDoneDict(TypedDict):
    poster: Path | None
    thumb: Path | None
    fanart: Path | None
    trailer: Path | None
    local_poster: Path | None
    local_thumb: Path | None
    local_fanart: Path | None
    local_trailer: Path | None


@dataclass
class _Flags:
    # 指定刮削 #todo 改为传参
    appoint_url: str = ""
    website_name: str = ""

    # 刮削相关
    rest_time_convert: int = 0
    rest_time_convert_: int = 0
    total_kills: int = 0
    now_kill: int = 0
    success_save_time: float = 0.0
    next_start_time: float = 0.0
    count_claw: int = 0  # 批量刮削次数
    can_save_remain: bool = False  # 保存剩余任务
    remain_list: list[Path] = field(default_factory=list)
    new_again_dic: dict[Path, tuple[str, str, str]] = field(default_factory=dict)
    again_dic: dict[Path, tuple[str, str, str]] = field(default_factory=dict)  # 待重新刮削的字典
    start_time: float = 0.0
    file_mode: FileMode = FileMode.Default  # 默认刮削待刮削目录
    counting_order: int = 0  # 刮削顺序
    total_count: int = 0  # 总数
    rest_now_begin_count: int = 0  # 本轮刮削开始统计的线程序号（实际-1）
    sleep_end: Event = field(default_factory=Event)  # 本轮休眠标识
    rest_next_begin_time: float = 0.0  # 下一轮开始时间
    scrape_starting: int = 0  # 已进入过刮削流程的数量
    scrape_started: int = 0  # 已进入过刮削流程并开始的数量
    scrape_done: int = 0  # 已完成刮削数量
    succ_count: int = 0  # 成功数量
    fail_count: int = 0  # 失败数量
    # 所有文件最终输出路径的字典（如已存在，则视为重复文件，直接跳过）
    file_new_path_dic: dict[Path, list[Path]] = field(default_factory=dict)
    # 当前文件的图片最终输出路径的字典（如已存在，则最终图片文件视为已处理过）
    pic_catch_set: set[Path] = field(default_factory=set)
    # 当前番号的图片已下载完成的标识（如已存在，视为图片已下载完成）
    file_done_dic: dict[str, FileDoneDict] = field(default_factory=dict)
    # 当前文件夹剧照已处理的标识（如已存在，视为剧照已处理过）
    extrafanart_deal_set: set[Path] = field(default_factory=set)
    # 当前文件trailer已处理的标识（如已存在，视为剧照已处理过）
    trailer_deal_set: set[Path] = field(default_factory=set)
    # 当前文件夹剧照已下载的标识（如已存在，视为剧照已处理过）
    theme_videos_deal_set: set[Path] = field(default_factory=set)
    # 当前文件nfo已处理的标识（如已存在，视为剧照已处理过）
    nfo_deal_set: set[Path] = field(default_factory=set)
    # 去获取json的番号列表
    json_get_set: set[str] = field(default_factory=set)
    # 番号的json刮削状态（None: 进行中，True: 成功，False: 失败）
    json_get_status: dict[str, bool | None] = field(default_factory=dict)
    # 获取成功的json
    json_data_dic: dict[str, ScrapeResult] = field(default_factory=dict)
    img_path: str = ""
    # 失败文件及其错误原因
    failed_list: list[tuple[Path, str]] = field(default_factory=list)
    # 本次运行中刮削失败的文件：key 为归一化路径, value 为 (文件大小, 修改时间纳秒).
    # 只在内存中保留, 重启程序即清空; 文件被替换后会自动重新刮削.
    # 不放入 reset(), 以便同一进程内的多轮/定时刮削能够跳过重复失败的文件.
    failed_session: dict[str, tuple[int, int]] = field(default_factory=dict)
    scrape_start_time: float = 0.0
    success_list: set[Path] = field(default_factory=set)
    stop_other: bool = True  # 非刮削线程停止标识
    stop_requested: bool = False  # 手动停止刮削请求标识
    # 本轮刮削是否因手动停止而提前结束: 由 Scraper 在识别到停止标志时置位,
    # 供轮次结束回调区分「正常完成」与「用户中断」(stop_requested 在收尾时序里可能被重置)
    scrape_interrupted: bool = False

    # show
    scrape_like_text: str = ""
    main_mode_text: str = ""

    single_file_path: Path = field(default_factory=Path)  # 工具-单文件刮削的文件路径

    # for missing
    actor_numbers_dic: dict[str, list[str]] = field(default_factory=dict)  # 每个演员所有番号的字典
    local_number_set: set[str] = field(default_factory=set)  # 本地所有番号的集合
    local_number_cnword_set: set[str] = field(default_factory=set)  # 本地所有有字幕的番号的集合

    def reset(self) -> None:
        self.failed_list = []
        self.counting_order = 0
        self.total_count = 0
        self.rest_now_begin_count = 0
        self.sleep_end.set()  # 初始状态为未休眠
        self.scrape_starting = 0
        self.scrape_started = 0
        self.scrape_done = 0
        self.succ_count = 0
        self.fail_count = 0
        self.file_new_path_dic = {}
        self.pic_catch_set = set()
        self.file_done_dic = {}
        self.extrafanart_deal_set = set()
        self.trailer_deal_set = set()
        self.theme_videos_deal_set = set()
        self.nfo_deal_set = set()
        self.json_get_set = set()
        self.json_get_status = {}
        self.json_data_dic = {}
        self.img_path = ""
        self.stop_requested = False
        self.scrape_interrupted = False

    def record_failed_file(self, path: Path) -> None:
        """记录本次运行中刮削失败的文件，同一路径只保留一条并更新文件指纹。"""
        try:
            stat = path.stat()
        except OSError:
            # 文件已被移走或删除时无法判断后续是否变化，不记录
            return

        key = os.path.normcase(str(path))
        # 先移除再插入，保证最近失败的文件排在末尾，淘汰时优先清理最早的记录
        self.failed_session.pop(key, None)
        self.failed_session[key] = (stat.st_size, stat.st_mtime_ns)
        while len(self.failed_session) > MAX_FAILED_SESSION:
            self.failed_session.pop(next(iter(self.failed_session)), None)

    def is_failed_in_session(self, path: Path) -> bool:
        """文件是否在本次运行中失败过；大小或修改时间变化（文件被替换）时不跳过。"""
        record = self.failed_session.get(os.path.normcase(str(path)))
        if record is None:
            return False
        try:
            stat = path.stat()
        except OSError:
            return False
        return record == (stat.st_size, stat.st_mtime_ns)

    def forget_failed_files(self, paths: list[Path]) -> None:
        """从跳过记录中移除指定文件，用于手动重新刮削。"""
        for path in paths:
            self.failed_session.pop(os.path.normcase(str(path)), None)


Flags = _Flags()
