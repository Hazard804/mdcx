"""刮削轮次的运行态与生命周期事件。

监控、循环刮削与手动开始共用同一份运行态: 同一时刻只允许一轮刮削在执行,
避免并发轮次互相踩全局的 ``Flags`` 与信号状态。监听者通过订阅事件得知
轮次开始/结束, 用于目录监控对账等旁路逻辑; 监听者异常不会影响刮削主流程。
"""

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ..models.enums import FileMode

logger = logging.getLogger(__name__)

ScrapeOutcome = Literal["completed", "interrupted", "error"]


@dataclass(frozen=True)
class ScrapeStarted:
    """一轮刮削开始。movie_list 为 None 表示由 Scraper 自行扫描待刮削目录。"""

    file_mode: FileMode
    movie_list: tuple[Path, ...] | None
    source: str


@dataclass(frozen=True)
class ScrapeFinished:
    """一轮刮削结束。

    outcome: completed 正常完成; interrupted 用户手动停止/取消; error 异常退出。
    """

    file_mode: FileMode
    movie_list: tuple[Path, ...] | None
    source: str
    outcome: ScrapeOutcome
    error: str | None = None


ScrapeEvent = ScrapeStarted | ScrapeFinished
ScrapeListener = Callable[[ScrapeEvent], None]


class ScrapeLifecycle:
    def __init__(self) -> None:
        # 状态锁只保护字段读写, 回调期间不持有, 监听者可以在回调里调用 is_running()
        self._state_lock = threading.RLock()
        # 分发锁保证 started 一定先于 finished 到达监听者
        self._emit_lock = threading.RLock()
        self._running = False
        self._file_mode = FileMode.Default
        self._movie_list: tuple[Path, ...] | None = None
        self._source = ""
        self._listeners: list[ScrapeListener] = []

    def is_running(self) -> bool:
        with self._state_lock:
            return self._running

    @property
    def source(self) -> str:
        with self._state_lock:
            return self._source

    def subscribe(self, listener: ScrapeListener) -> None:
        with self._emit_lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def unsubscribe(self, listener: ScrapeListener) -> None:
        with self._emit_lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def _dispatch(self, event: ScrapeEvent) -> None:
        for listener in list(self._listeners):
            try:
                listener(event)
            except Exception:
                logger.exception("刮削生命周期监听者处理事件失败: %s", event)

    def begin(self, file_mode: FileMode, movie_list: list[Path] | None, source: str) -> bool:
        """尝试进入一轮刮削; 已有轮次在运行时返回 False 且不产生任何事件。"""
        normalized = tuple(movie_list) if movie_list is not None else None
        with self._emit_lock:
            with self._state_lock:
                if self._running:
                    return False
                self._running = True
                self._file_mode = file_mode
                self._movie_list = normalized
                self._source = source
            self._dispatch(ScrapeStarted(file_mode, normalized, source))
        return True

    def finish(self, outcome: ScrapeOutcome, error: str | None = None) -> None:
        """结束当前轮次并通知监听者; 没有运行中的轮次时静默忽略。"""
        with self._emit_lock:
            with self._state_lock:
                if not self._running:
                    return
                event = ScrapeFinished(
                    file_mode=self._file_mode,
                    movie_list=self._movie_list,
                    source=self._source,
                    outcome=outcome,
                    error=error,
                )
                self._running = False
                self._movie_list = None
                self._source = ""
            self._dispatch(event)


# 进程级单例: 与全局 Flags / 信号一致, 整个进程同一时刻只有一轮刮削
lifecycle = ScrapeLifecycle()
