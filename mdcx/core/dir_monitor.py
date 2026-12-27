"""待刮削目录监控。

检测待刮削目录中符合条件的媒体文件新增/变化，在静默等待期（默认 60 秒）内无新变化后，
自动触发一轮刮削（等价于手动点击「开始」）。核心约定：

- 监控只决定「何时触发」，不决定「刮什么」：触发即调用 ``start_new_scrape(FileMode.Default)``，
  扫描、过滤、成功/失败、软链与搬运全部复用现有刮削流程；
- 仅处理启用后新增/变化的文件：启用时目录中已有的文件全部记为基线，不触发刮削；
- 同一时刻只允许一轮刮削：刮削进行中到达的新文件只累计待处理并持续刷新等待期，
  本轮结束后再按等待期规则触发下一轮；
- 刮削自身产生的改名/移动通过「已处理指纹迁移」吸收，不误判为新增；
- 用户手动停止当前轮次时吸收当时目录内全部文件，避免监控与用户操作对抗。
"""

import logging
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..config.enums import CleanAction, NoEscape
from ..config.extend import parse_media_paths
from ..config.manager import manager
from ..config.models import Config
from ..models.enums import FileMode
from ..models.flags import Flags
from ..models.log_style import ICON_ERROR, ICON_NOTE, ICON_SKIP, ICON_TIME, ICON_WARN
from .scrape_lifecycle import ScrapeEvent, ScrapeFinished, ScrapeStarted, lifecycle

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 3.0
DEFAULT_WAIT_SECONDS = 60
MIN_WAIT_SECONDS = 5
MAX_WAIT_SECONDS = 3600
FAILURE_COOLDOWN_SECONDS = 300
MAX_CONSECUTIVE_ERRORS = 3
RETIRED_STAMP_TTL_SECONDS = 600.0
SKIP_DIR_MARKERS = ("skip", ".skip", ".ignore")


@dataclass(frozen=True)
class FileStamp:
    """文件指纹: 与 Flags.failed_session 使用同一组字段 (大小, 修改时间纳秒)。"""

    size: int
    mtime_ns: int


@dataclass(frozen=True)
class ScanEntry:
    path: Path
    stamp: FileStamp


Snapshot = dict[str, ScanEntry]


def _normalize_key(path: Path) -> str:
    return os.path.normcase(str(path))


def _clamp_wait(value: object) -> int:
    try:
        wait = int(float(str(value)))
    except (TypeError, ValueError):
        return DEFAULT_WAIT_SECONDS
    return max(MIN_WAIT_SECONDS, min(MAX_WAIT_SECONDS, wait))


def _read_wait_seconds() -> int:
    return _clamp_wait(getattr(manager.config, "monitor_wait_seconds", DEFAULT_WAIT_SECONDS))


def _default_scope_key() -> tuple[str, ...]:
    """监听范围标识: 待刮削目录列表变化时重置基线。"""
    return tuple(str(path) for path in parse_media_paths(manager.config.media_path))


def _clean_rule_matches(path: Path, file_name: str, file_ext: str, config: Config) -> bool:
    """只读复刻 config.extend.need_clean 的判定（轮询阶段绝不删除文件）。"""
    enabled = config.clean_enable
    if CleanAction.I_KNOW not in enabled or CleanAction.I_AGREE not in enabled:
        return False
    if CleanAction.CLEAN_IGNORE_EXT in enabled and file_ext in config.clean_ignore_ext:
        return False
    if CleanAction.CLEAN_IGNORE_CONTAINS in enabled:
        for item in config.clean_ignore_contains:
            if item in file_name:
                return False
    if CleanAction.CLEAN_EXT in enabled and file_ext in config.clean_ext:
        return True
    if CleanAction.CLEAN_NAME in enabled and file_name in config.clean_name:
        return True
    if CleanAction.CLEAN_CONTAINS in enabled:
        for item in config.clean_contains:
            if item in file_name:
                return True
    if CleanAction.CLEAN_SIZE in enabled:
        try:
            return path.stat().st_size <= config.clean_size * 1024
        except OSError:
            return False
    return False


def _iter_ignore_dirs(root: Path, config: Config) -> list[Path]:
    end_folder_name = root.name
    ignore_dirs: list[Path] = []
    for folder in config.folders:
        path = Path(folder.replace("end_folder_name", end_folder_name))
        if not path.is_absolute():
            path = root / path
        ignore_dirs.append(path)
    return ignore_dirs


def _walk_root(root: Path, ignore_dirs: list[Path]):
    for current_root, dirs, files in root.walk(top_down=True, follow_symlinks=False):
        dirs[:] = [d for d in dirs if (current_root / d) not in ignore_dirs and "behind the scenes" not in d.lower()]
        yield current_root, dirs, files


def _probe_entry(path: Path, no_skip_small: bool, check_symlink: bool, min_size_mb: float) -> ScanEntry | None:
    try:
        if os.path.islink(path):
            if check_symlink:
                # 与 check_file 一致: 启用「检查符号链接」时校验目标存在并按大小过滤
                stat = path.resolve(strict=True).stat()
                if not no_skip_small and stat.st_size / (1024 * 1024) < min_size_mb:
                    return None
            else:
                # 不检查软链时不按大小过滤, 与 check_file 的提前返回保持一致
                stat = path.stat()
        else:
            stat = path.stat()
            if not no_skip_small and stat.st_size / (1024 * 1024) < min_size_mb:
                return None
    except OSError:
        # 扫描过程中文件被移动/删除/权限异常: 本轮忽略, 下轮再看
        return None
    return ScanEntry(path, FileStamp(stat.st_size, stat.st_mtime_ns))


def scan_eligible_files(config: Config, success_list: set[Path] | None = None) -> Snapshot:
    """只读扫描待刮削目录, 返回符合条件的媒体文件快照。

    合格规则与 ``mdcx.base.file.movie_lists`` + ``check_file`` 对齐: 忽略目录、
    skip 标记目录、隐藏文件、预告片/主题视频、扩展名、清理规则、最小文件大小、
    成功列表与软链语义。唯一区别是清理规则只做判定不执行删除。
    """
    result: Snapshot = {}
    roots = parse_media_paths(config.media_path)
    media_type = {ext.lower() for ext in config.media_type}
    no_escape = set(config.no_escape)
    no_skip_small = NoEscape.NO_SKIP_SMALL_FILE in no_escape
    check_symlink = NoEscape.CHECK_SYMLINK in no_escape
    skip_success = NoEscape.SKIP_SUCCESS_FILE in no_escape
    min_size_mb = float(config.file_size)
    auto_clean = CleanAction.AUTO_CLEAN in config.clean_enable
    success = success_list if success_list is not None else set()
    for root in roots:
        try:
            if not root.is_dir():
                continue
        except OSError:
            continue
        if NoEscape.FOLDER in no_escape or config.main_mode in (3, 4):
            ignore_dirs: list[Path] = []
        else:
            ignore_dirs = _iter_ignore_dirs(root, config)
        try:
            for current_root, dirs, files in _walk_root(root, ignore_dirs):
                if any(marker in files for marker in SKIP_DIR_MARKERS):
                    dirs.clear()
                    continue
                for file_name in files:
                    stem, file_ext = os.path.splitext(file_name)
                    if re.match(r"^\..+", stem):
                        continue
                    if "trailer." in file_name or "trailers." in file_name or "theme_video." in file_name:
                        continue
                    if file_ext.lower() not in media_type:
                        continue
                    path = current_root / file_name
                    if auto_clean and _clean_rule_matches(path, file_name, file_ext, config):
                        continue
                    if skip_success and path in success:
                        continue
                    entry = _probe_entry(path, no_skip_small, check_symlink, min_size_mb)
                    if entry is not None:
                        result[_normalize_key(path)] = entry
        except OSError:
            # 网络盘/权限抖动: 保留已扫描到的结果
            continue
    return result


def _default_scan() -> Snapshot:
    config = manager.config
    return scan_eligible_files(config, set(Flags.success_list))


class DirectoryMonitor:
    """待刮削目录监控服务（独立守护线程，不占用刮削执行器）。"""

    def __init__(
        self,
        trigger: Callable[[], bool],
        log: Callable[[str], None] | None = None,
        *,
        scan: Callable[[], Snapshot] | None = None,
        scope_key: Callable[[], tuple] | None = None,
        clock: Callable[[], float] = time.time,
        wait_seconds: Callable[[], int] | None = None,
        poll_interval: float = POLL_INTERVAL_SECONDS,
    ) -> None:
        self._trigger = trigger
        self._log_fn = log
        self._scan_fn = scan or _default_scan
        self._scope_key_fn = scope_key or _default_scope_key
        self._clock = clock
        self._wait_seconds_fn = wait_seconds or _read_wait_seconds
        self._poll_interval = poll_interval

        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()

        self._consumed: dict[str, FileStamp] = {}
        self._retired: dict[FileStamp, float] = {}
        self._snapshot: Snapshot = {}
        self._pending_prev: dict[str, FileStamp] = {}
        self._last_change_ts: float | None = None
        self._scope_key: tuple = ()
        self._scope_initialized = False
        self._baseline_pending = True
        self._absorb_all = False
        self._absorb_reason = ""
        self._trigger_requested = False
        self._defer_logged = False
        self._paused = False
        self._consecutive_errors = 0
        self._cooldown_until = 0.0

    # region 生命周期

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if self.is_running():
                return
            self._reset_state()
            self._stop_event.clear()
            self._wake_event.clear()
            # 先订阅生命周期再启动线程, 避免 stop() 与首次 start() 交错时遗漏退订
            lifecycle.subscribe(self.on_scrape_event)
            thread = threading.Thread(target=self._loop, name="MDCxDirMonitor", daemon=True)
            try:
                thread.start()
            except Exception:
                lifecycle.unsubscribe(self.on_scrape_event)
                raise
            self._thread = thread
        wait_seconds = self._get_wait_seconds()
        self._emit_log(
            f"{ICON_NOTE} 目录监控已启用：待刮削目录出现新增文件后，等待 {wait_seconds} 秒无新变化将自动开始刮削"
            "（仅处理启用后新增的文件）"
        )

    def stop(self) -> None:
        lifecycle.unsubscribe(self.on_scrape_event)
        with self._lock:
            thread = self._thread
            self._thread = None
        if thread is None:
            return
        self._stop_event.set()
        self._wake_event.set()
        if thread is not threading.current_thread():
            thread.join(timeout=5.0)

    def _reset_state(self) -> None:
        self._consumed.clear()
        self._retired.clear()
        self._snapshot = {}
        self._pending_prev = {}
        self._last_change_ts = None
        self._scope_key = ()
        self._scope_initialized = False
        self._baseline_pending = True
        self._absorb_all = False
        self._absorb_reason = ""
        self._trigger_requested = False
        self._defer_logged = False
        self._paused = False
        self._consecutive_errors = 0
        self._cooldown_until = 0.0

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            delay = self._safe_tick()
            if self._stop_event.is_set():
                break
            self._wake_event.wait(timeout=max(0.02, delay))
            self._wake_event.clear()

    def _safe_tick(self) -> float:
        try:
            return self.tick()
        except Exception as exc:  # pragma: no cover - 防御: 单次异常不能杀死监控线程
            logger.exception("目录监控轮询异常")
            self._emit_log(f"{ICON_ERROR} 目录监控轮询异常: {type(exc).__name__}: {exc}")
            return self._poll_interval

    # endregion

    # region 刮削轮次事件

    def on_scrape_event(self, event: ScrapeEvent) -> None:
        """订阅刮削生命周期: 轮次开始消费快照, 结束按结果对账。"""
        with self._lock:
            self._trigger_requested = False
            if isinstance(event, ScrapeStarted):
                # 只有默认目录刮削才消费监控快照; 单文件刮削/重新刮削不改变目录基线
                if event.file_mode == FileMode.Default:
                    if event.movie_list is None:
                        self._consume_snapshot()
                    else:
                        self._consume_paths(event.movie_list)
                self._defer_logged = False
                return
            if not isinstance(event, ScrapeFinished):
                return
            self._defer_logged = False
            if event.file_mode != FileMode.Default:
                return
            if event.outcome == "interrupted":
                # 用户手动停止: 吸收当时目录内的全部文件, 本轮未处理完的也不再自动重试
                self._absorb_all = True
                self._absorb_reason = "interrupted"
                self._pending_prev = {}
                self._last_change_ts = None
                self._wake_event.set()
            elif event.outcome == "error":
                self._consecutive_errors += 1
                cooldown = max(self._get_wait_seconds(), FAILURE_COOLDOWN_SECONDS)
                self._cooldown_until = self._clock() + cooldown
                self._absorb_all = True
                self._absorb_reason = "error"
                self._pending_prev = {}
                self._last_change_ts = None
                if self._consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    self._paused = True
                    self._emit_log(
                        f"{ICON_ERROR} 目录监控：自动刮削连续 {self._consecutive_errors} 次异常结束，"
                        "已暂停监控；保存配置或重启软件后恢复"
                    )
                else:
                    self._emit_log(
                        f"{ICON_ERROR} 目录监控：自动刮削轮次异常结束，{int(cooldown)} 秒后再评估"
                        f"（{event.error or '未知错误'}）"
                    )
                self._wake_event.set()
            else:
                self._consecutive_errors = 0
                self._wake_event.set()

    # endregion

    # region 快照与对账

    def _consume_snapshot(self) -> None:
        for key, entry in self._snapshot.items():
            self._consumed[key] = entry.stamp
            self._retired.pop(entry.stamp, None)

    def _consume_paths(self, paths: list[Path] | tuple[Path, ...]) -> None:
        for raw_path in paths:
            path = Path(raw_path)
            key = _normalize_key(path)
            entry = self._snapshot.get(key)
            stamp = entry.stamp if entry is not None else None
            if stamp is None:
                try:
                    stat = path.stat()
                except OSError:
                    continue
                stamp = FileStamp(stat.st_size, stat.st_mtime_ns)
            self._consumed[key] = stamp
            self._retired.pop(stamp, None)

    def _absorb_snapshot(self, snapshot: Snapshot) -> None:
        for key, entry in snapshot.items():
            self._consumed[key] = entry.stamp
            self._retired.pop(entry.stamp, None)

    def _clear_pending_state(self) -> None:
        self._pending_prev = {}
        self._last_change_ts = None
        self._trigger_requested = False
        self._defer_logged = False
        self._retired.clear()

    def _compute_pending(self, snapshot: Snapshot, now: float) -> dict[str, FileStamp]:
        consumed = self._consumed
        retired = self._retired
        # 已处理记录对应的路径已从目录消失: 迁移到 retired 指纹表, 吸收刮削自身的改名/移动
        for key in list(consumed):
            if key not in snapshot:
                retired[consumed.pop(key)] = now + RETIRED_STAMP_TTL_SECONDS
        for stamp, expires in list(retired.items()):
            if expires <= now:
                del retired[stamp]
        pending: dict[str, FileStamp] = {}
        for key, entry in snapshot.items():
            current = consumed.get(key)
            if current == entry.stamp:
                continue
            if key not in consumed and entry.stamp in retired:
                consumed[key] = entry.stamp
                del retired[entry.stamp]
                continue
            pending[key] = entry.stamp
        return pending

    @staticmethod
    def _format_sample(snapshot: Snapshot, pending: dict[str, FileStamp]) -> str:
        names = [snapshot[key].path.name for key in sorted(pending)]
        if len(names) == 1:
            return names[0]
        return f"{names[0]} 等 {len(names)} 个"

    # endregion

    # region 轮询主逻辑

    def _get_wait_seconds(self) -> int:
        try:
            return _clamp_wait(self._wait_seconds_fn())
        except Exception:
            return DEFAULT_WAIT_SECONDS

    def _run_scan(self) -> Snapshot:
        return self._scan_fn()

    def _compute_delay(self, now: float, wait_seconds: int, has_pending: bool) -> float:
        if not has_pending or self._last_change_ts is None:
            return self._poll_interval
        remaining = wait_seconds - (now - self._last_change_ts)
        return min(self._poll_interval, max(0.05, remaining))

    def tick(self) -> float:
        """执行一次扫描与状态迁移, 返回距下次扫描的建议间隔（秒）。"""
        with self._lock:
            if self._paused:
                return self._poll_interval
            wait_seconds = self._get_wait_seconds()
            cooldown_remaining = max(0.0, self._cooldown_until - self._clock())
        try:
            snapshot = self._run_scan()
            scope_key = tuple(self._scope_key_fn())
        except Exception as exc:
            logger.exception("目录监控扫描失败")
            self._emit_log(f"{ICON_ERROR} 目录监控扫描失败: {type(exc).__name__}: {exc}")
            return self._poll_interval

        logs: list[str] = []
        trigger_needed = False
        trigger_pending_count = 0
        with self._lock:
            if self._paused:
                return self._poll_interval
            now = self._clock()
            if scope_key != self._scope_key:
                if self._scope_initialized:
                    logs.append(
                        f"{ICON_NOTE} 目录监控：待刮削目录已变化，已按当前目录重新建立基线（仅处理之后的新增文件）"
                    )
                self._scope_key = scope_key
                self._scope_initialized = True
                self._baseline_pending = False
                self._absorb_snapshot(snapshot)
                self._snapshot = snapshot
                self._clear_pending_state()
                self._flush_logs(logs)
                return self._poll_interval
            if self._baseline_pending:
                # 启用时的基线: 目录中已有文件全部视为已处理, 仅在其后新增/变化才触发
                self._absorb_snapshot(snapshot)
                self._snapshot = snapshot
                self._baseline_pending = False
                self._clear_pending_state()
                self._flush_logs(logs)
                return self._poll_interval
            if self._absorb_all:
                # 手动停止/异常结束后的吸收: 把当前目录内所有文件记为已处理
                self._absorb_all = False
                reason = self._absorb_reason
                self._absorb_reason = ""
                self._absorb_snapshot(snapshot)
                self._snapshot = snapshot
                self._clear_pending_state()
                if reason == "interrupted":
                    logs.append(
                        f"{ICON_SKIP} 目录监控：检测到本次刮削已手动停止，目录中现有文件不再自动重试；"
                        "后续出现新增文件时重新计时"
                    )
                self._flush_logs(logs)
                return self._poll_interval

            self._snapshot = snapshot
            pending = self._compute_pending(snapshot, now)
            prev = self._pending_prev

            if pending:
                new_keys = [key for key in pending if key not in prev]
                modified = [key for key in pending if key in prev and prev[key] != pending[key]]
                if not prev:
                    self._last_change_ts = now
                    logs.append(
                        f"{ICON_NOTE} 目录监控：检测到新增文件，{wait_seconds} 秒内无新变化将自动开始刮削"
                        f"（待处理 {len(pending)} 个：{self._format_sample(snapshot, pending)}）"
                    )
                elif new_keys or modified:
                    self._last_change_ts = now
                    self._defer_logged = False
                    if new_keys:
                        logs.append(
                            f"{ICON_TIME} 目录监控：检测到新的文件，等待时间顺延至 {wait_seconds} 秒"
                            f"（待处理 {len(pending)} 个）"
                        )
                if self._last_change_ts is None:
                    self._last_change_ts = now
                elapsed = now - self._last_change_ts
                if elapsed >= wait_seconds and not lifecycle.is_running() and cooldown_remaining <= 0:
                    if not self._trigger_requested:
                        self._trigger_requested = True
                        trigger_needed = True
                        trigger_pending_count = len(pending)
                delay = self._compute_delay(now, wait_seconds, True)
                if cooldown_remaining > 0:
                    delay = min(delay, max(0.05, cooldown_remaining))
            else:
                if prev:
                    if not lifecycle.is_running():
                        logs.append(f"{ICON_SKIP} 目录监控：待处理文件已移除或已处理，取消本次等待")
                    self._defer_logged = False
                self._last_change_ts = None
                delay = self._poll_interval
                if cooldown_remaining > 0:
                    delay = min(delay, max(0.05, cooldown_remaining))
            self._pending_prev = pending
            self._flush_logs(logs)

        if trigger_needed:
            self._do_trigger(trigger_pending_count)
        return delay

    def _do_trigger(self, pending_count: int) -> None:
        accepted = False
        try:
            accepted = bool(self._trigger())
        except Exception as exc:
            logger.exception("目录监控触发刮削失败")
            self._emit_log(f"{ICON_ERROR} 目录监控触发刮削失败: {type(exc).__name__}: {exc}")
        logs: list[str] = []
        with self._lock:
            self._trigger_requested = False
            if accepted:
                # 启动成功的 ScrapeStarted 事件已同步消费快照, 这里重算剩余待处理
                self._pending_prev = self._compute_pending(self._snapshot, self._clock())
                if not self._pending_prev:
                    self._last_change_ts = None
                self._defer_logged = False
                logs.append(f"{ICON_TIME} 目录监控：等待期结束，已自动开始刮削（待处理 {pending_count} 个）")
            elif not self._defer_logged:
                self._defer_logged = True
                if lifecycle.is_running():
                    logs.append(f"{ICON_NOTE} 目录监控：等待期已结束，但当前正在刮削，将在本轮结束后再触发")
                else:
                    logs.append(f"{ICON_WARN} 目录监控：等待期已结束，但自动刮削启动被拒绝，稍后重试")
            self._flush_logs(logs)

    # endregion

    def _emit_log(self, text: str) -> None:
        if self._log_fn is None:
            return
        try:
            self._log_fn(text)
        except Exception:  # pragma: no cover - 日志失败不影响监控
            logger.exception("目录监控日志输出失败")

    def _flush_logs(self, logs: list[str]) -> None:
        for text in logs:
            self._emit_log(text)
