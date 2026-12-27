"""待刮削目录监控的行为契约测试。

用可注入的扫描快照与时钟驱动状态机, 覆盖: 防抖/顺延、稳定后触发、删除取消、
刮削期间新增不在本轮插入、手动停止吸收、失败冷却与暂停、改名吸收、
显式列表轮次只消费列表内文件, 以及合格文件扫描规则。
"""

import os
import time
from pathlib import Path

import pytest

from mdcx.config.enums import CleanAction, NoEscape
from mdcx.config.models import Config
from mdcx.core.dir_monitor import (
    DirectoryMonitor,
    FileStamp,
    ScanEntry,
    Snapshot,
    scan_eligible_files,
)
from mdcx.core.scrape_lifecycle import ScrapeFinished, ScrapeStarted, lifecycle
from mdcx.models.enums import FileMode


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _key(path: Path) -> str:
    return os.path.normcase(str(path))


def _snap(base: Path, files: dict[str, tuple[int, int]]) -> Snapshot:
    """按 {文件名: (大小, 修改时间)} 生成快照。"""
    snapshot: Snapshot = {}
    for name, (size, mtime_ns) in files.items():
        path = base / name
        snapshot[_key(path)] = ScanEntry(path, FileStamp(size, mtime_ns))
    return snapshot


class _ScanBox:
    """当前快照的可替换容器, 测试按阶段切换目录状态。"""

    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot

    def __call__(self) -> Snapshot:
        return self.snapshot


@pytest.fixture(autouse=True)
def _reset_global_lifecycle():
    yield
    while lifecycle.is_running():
        lifecycle.finish("completed")


@pytest.fixture(autouse=True)
def _reset_flags_interrupted():
    from mdcx.models.flags import Flags

    Flags.scrape_interrupted = False
    yield
    Flags.scrape_interrupted = False


def _make_monitor(
    tmp_path: Path,
    clock: FakeClock,
    initial: Snapshot,
    *,
    wait_seconds: int = 60,
    trigger=None,
    scope_key=None,
):
    logs: list[str] = []
    box = _ScanBox(initial)
    created: dict[str, DirectoryMonitor] = {}

    def default_trigger() -> bool:
        created["monitor"].on_scrape_event(ScrapeStarted(FileMode.Default, None, "monitor"))
        return True

    monitor = DirectoryMonitor(
        trigger=trigger or default_trigger,
        log=logs.append,
        scan=box,
        scope_key=scope_key or (lambda: ("root",)),
        clock=clock,
        wait_seconds=lambda: wait_seconds,
        poll_interval=1.0,
    )
    created["monitor"] = monitor
    return monitor, logs, box


def _trigger_count(logs: list[str]) -> int:
    return sum("等待期结束" in line and "已自动开始刮削" in line for line in logs)


def test_baseline_ignores_existing_files_and_triggers_only_after_stable_new_file(tmp_path: Path):
    clock = FakeClock()
    monitor, logs, box = _make_monitor(tmp_path, clock, _snap(tmp_path, {"A.mp4": (100, 1)}))

    monitor.tick()  # 启用基线: 已有 A 不触发
    assert _trigger_count(logs) == 0

    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "B.mp4": (200, 2)})
    monitor.tick()  # t=1000, 发现 B
    assert any("检测到新增文件" in line and "B.mp4" in line for line in logs)

    clock.advance(59)
    monitor.tick()
    assert _trigger_count(logs) == 0

    clock.advance(1)
    monitor.tick()  # t=1060, 静默满 60 秒 → 触发
    assert _trigger_count(logs) == 1


def test_growing_file_resets_wait_and_extends_deadline(tmp_path: Path):
    clock = FakeClock()
    monitor, logs, box = _make_monitor(tmp_path, clock, _snap(tmp_path, {"A.mp4": (100, 1)}))

    monitor.tick()
    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "B.mp4": (100, 1)})
    monitor.tick()  # t=1000 发现 B 开始计时
    clock.advance(40)
    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "B.mp4": (500, 2)})
    monitor.tick()  # t=1040 B 仍在写入 → 顺延
    clock.advance(59)
    monitor.tick()  # t=1099 距最后变化 59 秒, 不触发
    assert _trigger_count(logs) == 0

    clock.advance(1)
    monitor.tick()  # t=1100 距最后变化 60 秒 → 触发
    assert _trigger_count(logs) == 1


def test_new_file_extends_wait_for_whole_batch(tmp_path: Path):
    clock = FakeClock()
    monitor, logs, box = _make_monitor(tmp_path, clock, _snap(tmp_path, {"A.mp4": (100, 1)}))

    monitor.tick()
    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "B.mp4": (100, 1)})
    monitor.tick()  # 发现 B
    clock.advance(50)
    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "B.mp4": (100, 1), "C.mp4": (300, 3)})
    monitor.tick()  # 发现 C, 顺延
    assert any("等待时间顺延" in line for line in logs)
    clock.advance(50)  # 距 B 100 秒, 距 C 50 秒
    monitor.tick()
    assert _trigger_count(logs) == 0

    clock.advance(10)  # 距 C 60 秒
    monitor.tick()
    assert _trigger_count(logs) == 1


def test_pending_removed_cancels_wait(tmp_path: Path):
    clock = FakeClock()
    base = _snap(tmp_path, {"A.mp4": (100, 1)})
    monitor, logs, box = _make_monitor(tmp_path, clock, base)

    monitor.tick()
    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "B.mp4": (200, 2)})
    monitor.tick()  # 发现 B
    box.snapshot = base
    monitor.tick()  # B 被移走
    assert any("取消本次等待" in line for line in logs)

    clock.advance(120)
    monitor.tick()
    assert _trigger_count(logs) == 0


def test_new_file_during_scrape_is_not_inserted_into_running_round(tmp_path: Path):
    clock = FakeClock()
    monitor, logs, box = _make_monitor(tmp_path, clock, _snap(tmp_path, {"A.mp4": (100, 1)}))

    monitor.tick()
    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "B.mp4": (200, 2)})
    monitor.tick()
    clock.advance(60)
    monitor.tick()  # 本轮由监控触发, 消费快照内 A/B
    assert _trigger_count(logs) == 1

    assert lifecycle.begin(FileMode.Default, None, "test-round") is True
    try:
        clock.advance(10)
        box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "B.mp4": (200, 2), "C.mp4": (300, 3)})
        monitor.tick()  # t=1070 刮削进行中, C 到达
        assert any("检测到新增文件" in line for line in logs)
        clock.advance(200)
        monitor.tick()  # 等待期已过, 但本轮仍在运行 → 不触发
        assert _trigger_count(logs) == 1
        monitor.on_scrape_event(ScrapeFinished(FileMode.Default, None, "monitor", "completed"))
    finally:
        lifecycle.finish("completed")

    monitor.tick()  # 本轮已结束, C 仍待处理且等待期已满 → 立即补下一轮
    assert _trigger_count(logs) == 2


def test_manual_stop_absorbs_directory_until_next_new_file(tmp_path: Path):
    clock = FakeClock()
    monitor, logs, box = _make_monitor(tmp_path, clock, _snap(tmp_path, {"A.mp4": (100, 1)}))

    monitor.tick()
    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "B.mp4": (200, 2)})
    monitor.tick()
    clock.advance(60)
    monitor.tick()  # 触发并消费 B
    assert _trigger_count(logs) == 1

    clock.advance(10)
    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "B.mp4": (200, 2), "C.mp4": (300, 3)})
    monitor.tick()  # C 在本轮期间到达, 计为待处理

    monitor.on_scrape_event(ScrapeFinished(FileMode.Default, None, "monitor", "interrupted"))
    clock.advance(10)
    monitor.tick()  # 吸收当前目录: A/B/C 都记为已处理
    assert any("检测到本次刮削已手动停止" in line for line in logs)

    clock.advance(120)
    monitor.tick()
    assert _trigger_count(logs) == 1

    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "B.mp4": (200, 2), "C.mp4": (300, 3), "D.mp4": (400, 4)})
    monitor.tick()  # 新文件 D 重新开始等待
    assert any("检测到新增文件" in line and "D.mp4" in line for line in logs)
    clock.advance(60)
    monitor.tick()
    assert _trigger_count(logs) == 2


def test_interrupted_single_file_round_does_not_absorb_monitor_pending(tmp_path: Path):
    clock = FakeClock()
    monitor, logs, box = _make_monitor(tmp_path, clock, _snap(tmp_path, {"A.mp4": (100, 1)}))

    monitor.tick()
    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "B.mp4": (200, 2)})
    monitor.tick()  # B 待处理
    monitor.on_scrape_event(ScrapeFinished(FileMode.Single, None, "manual", "interrupted"))
    clock.advance(60)
    monitor.tick()
    assert _trigger_count(logs) == 1


def test_error_round_absorbs_and_cools_down_then_pauses_after_repeated_errors(tmp_path: Path):
    clock = FakeClock()
    monitor, logs, box = _make_monitor(tmp_path, clock, _snap(tmp_path, {"A.mp4": (100, 1)}))

    monitor.tick()
    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "B.mp4": (200, 2)})
    monitor.tick()
    clock.advance(60)
    monitor.tick()  # 触发
    assert _trigger_count(logs) == 1
    monitor.on_scrape_event(ScrapeFinished(FileMode.Default, None, "monitor", "error", "boom"))
    assert any("异常结束" in line and "boom" in line for line in logs)

    clock.advance(10)
    monitor.tick()  # 吸收 B, 不立刻重试
    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "B.mp4": (200, 2), "C.mp4": (300, 3)})
    clock.advance(60)
    monitor.tick()  # 冷却期内 C 到达并开始计时, 但不触发
    assert _trigger_count(logs) == 1

    clock.advance(300)
    monitor.tick()  # 冷却结束且等待期已满足 → 触发
    assert _trigger_count(logs) == 2

    monitor.on_scrape_event(ScrapeFinished(FileMode.Default, None, "monitor", "error", "boom"))
    monitor.on_scrape_event(ScrapeFinished(FileMode.Default, None, "monitor", "error", "boom"))
    assert monitor.paused is True
    assert any("已暂停监控" in line for line in logs)
    clock.advance(10000)
    monitor.tick()
    assert _trigger_count(logs) == 2


def test_scraper_rename_same_fingerprint_is_absorbed(tmp_path: Path):
    clock = FakeClock()
    monitor, logs, box = _make_monitor(tmp_path, clock, _snap(tmp_path, {"A.mp4": (100, 1)}))

    monitor.tick()
    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "B.mp4": (200, 2)})
    monitor.tick()
    clock.advance(60)
    monitor.tick()  # 触发并消费 A/B 指纹
    assert _trigger_count(logs) == 1
    monitor.on_scrape_event(ScrapeFinished(FileMode.Default, None, "monitor", "completed"))

    clock.advance(10)
    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "AB-123.mp4": (200, 2)})
    monitor.tick()  # B 被刮削流程改名为 AB-123.mp4, 指纹不变 → 不算新增
    clock.advance(120)
    monitor.tick()
    assert _trigger_count(logs) == 1


def test_explicit_movie_list_round_consumes_only_listed_files(tmp_path: Path):
    clock = FakeClock()
    monitor, logs, box = _make_monitor(tmp_path, clock, _snap(tmp_path, {"A.mp4": (100, 1)}))

    monitor.tick()
    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "B.mp4": (200, 2), "C.mp4": (300, 3)})
    monitor.tick()  # B/C 待处理
    b_path = tmp_path / "B.mp4"
    monitor.on_scrape_event(ScrapeStarted(FileMode.Default, (b_path,), "manual"))
    monitor.on_scrape_event(ScrapeFinished(FileMode.Default, (b_path,), "manual", "completed"))

    clock.advance(60)
    monitor.tick()  # 只有 B 被消费, C 仍在待处理 → 触发
    assert any("待处理 1 个" in line for line in logs)
    assert _trigger_count(logs) == 1


def test_trigger_rejected_when_busy_is_retried(tmp_path: Path):
    clock = FakeClock()
    calls: list[float] = []
    monitor_ref: list[DirectoryMonitor] = []

    def rejecting_once() -> bool:
        calls.append(clock.now)
        if len(calls) == 1:
            return False
        monitor_ref[0].on_scrape_event(ScrapeStarted(FileMode.Default, None, "monitor"))
        return True

    monitor, logs, box = _make_monitor(tmp_path, clock, _snap(tmp_path, {"A.mp4": (100, 1)}), trigger=rejecting_once)
    monitor_ref.append(monitor)

    monitor.tick()
    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "B.mp4": (200, 2)})
    monitor.tick()
    clock.advance(60)
    monitor.tick()
    assert len(calls) == 1
    assert any("启动被拒绝" in line for line in logs)
    assert _trigger_count(logs) == 0

    clock.advance(3)
    monitor.tick()
    assert len(calls) == 2
    assert _trigger_count(logs) == 1


def test_scope_change_rebuilds_baseline_without_trigger(tmp_path: Path):
    clock = FakeClock()
    scope = {"value": ("root-1",)}
    monitor, logs, box = _make_monitor(
        tmp_path,
        clock,
        _snap(tmp_path, {"A.mp4": (100, 1)}),
        scope_key=lambda: scope["value"],
    )

    monitor.tick()
    scope["value"] = ("root-2",)
    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "X.mp4": (400, 4)})
    monitor.tick()  # 监听目录变化: 新目录内已有文件视为基线
    assert any("重新建立基线" in line for line in logs)
    clock.advance(120)
    monitor.tick()
    assert _trigger_count(logs) == 0

    box.snapshot = _snap(tmp_path, {"A.mp4": (100, 1), "X.mp4": (400, 4), "Y.mp4": (500, 5)})
    monitor.tick()  # 之后新增的 Y 才触发
    assert any("Y.mp4" in line for line in logs)
    clock.advance(60)
    monitor.tick()
    assert _trigger_count(logs) == 1


def test_thread_baseline_and_stop_without_leaking(tmp_path: Path):
    """真实线程冒烟: 启动吸收已有文件, 新增文件进入等待, stop 可干净退出。"""
    config = Config(
        media_path=str(tmp_path),
        media_type=[".mp4"],
        file_size=0.0,
        folders=[],
        clean_enable=[],
        no_escape=[],
    )
    existing = tmp_path / "OLD-001.mp4"
    existing.write_bytes(b"old")
    logs: list[str] = []
    monitor = DirectoryMonitor(
        trigger=lambda: False,
        log=logs.append,
        scan=lambda: scan_eligible_files(config, set()),
        scope_key=lambda: (str(tmp_path),),
        poll_interval=0.05,
    )
    monitor.start()
    try:
        assert monitor.is_running()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not any("已启用" in line for line in logs):
            time.sleep(0.02)
        new_file = tmp_path / "NEW-002.mp4"
        new_file.write_bytes(b"new")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not any("检测到新增文件" in line for line in logs):
            time.sleep(0.02)
        assert any("NEW-002.mp4" in line for line in logs)
        assert not any("OLD-001.mp4" in line for line in logs)
    finally:
        monitor.stop()
    assert monitor.is_running() is False


# region 扫描规则


def _scan_config(tmp_path: Path, **overrides) -> Config:
    defaults = {
        "media_path": str(tmp_path),
        "media_type": [".mp4", ".mkv"],
        "file_size": 1.0,
        "folders": ["JAV_output"],
        "clean_enable": [],
        "no_escape": [],
        "main_mode": 1,
    }
    defaults.update(overrides)
    return Config(**defaults)


def _write(path: Path, size: int = 2 * 1024 * 1024) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        f.truncate(size)
    return path


def test_scan_eligible_filters_ext_size_hidden_trailer_ignore_dirs_and_skip_markers(tmp_path: Path):
    good = _write(tmp_path / "ABP-123.mp4")
    other = _write(tmp_path / "MKV-001.mkv")
    _write(tmp_path / "tiny.mp4", size=10)
    _write(tmp_path / "cover.jpg")
    _write(tmp_path / ".hidden.mp4")
    _write(tmp_path / "ABP-123-trailer.mp4")
    _write(tmp_path / "ABP-123-theme_video.mp4")
    _write(tmp_path / "JAV_output" / "OUT-001.mp4")
    _write(tmp_path / "skipped_dir" / "ABP-200.mp4")
    (tmp_path / "skipped_dir" / "skip").write_text("", encoding="utf-8")
    _write(tmp_path / "behind the scenes" / "BTS-001.mp4")

    result = scan_eligible_files(_scan_config(tmp_path))
    assert set(result) == {_key(good), _key(other)}


def test_scan_eligible_respects_success_list_and_no_skip_small_file(tmp_path: Path):
    good = _write(tmp_path / "ABP-123.mp4")
    small = _write(tmp_path / "tiny.mp4", 10)
    config = _scan_config(tmp_path, no_escape=[NoEscape.SKIP_SUCCESS_FILE, NoEscape.NO_SKIP_SMALL_FILE])

    result = scan_eligible_files(config, success_list={good})
    assert set(result) == {_key(small)}


def test_scan_eligible_applies_clean_rules_without_deleting(tmp_path: Path):
    kept = _write(tmp_path / "ABP-123.mp4")
    junk = _write(tmp_path / "junk.mp4", 10)
    config = _scan_config(
        tmp_path,
        file_size=0.0,
        clean_enable=[
            CleanAction.I_KNOW,
            CleanAction.I_AGREE,
            CleanAction.CLEAN_NAME,
            CleanAction.AUTO_CLEAN,
        ],
        clean_name=["junk.mp4"],
    )

    result = scan_eligible_files(config)
    assert set(result) == {_key(kept)}
    # 轮询阶段只判定不删除
    assert junk.exists()


def test_scan_eligible_scans_ignored_dirs_in_read_or_update_mode(tmp_path: Path):
    output = _write(tmp_path / "JAV_output" / "OUT-001.mp4")
    _write(tmp_path / "normal.mp4")
    for mode in (3, 4):
        result = scan_eligible_files(_scan_config(tmp_path, main_mode=mode))
        assert _key(output) in result
    default_result = scan_eligible_files(_scan_config(tmp_path, main_mode=1))
    assert _key(output) not in default_result


def test_scan_eligible_skips_directories_with_skip_marker_recursively(tmp_path: Path):
    _write(tmp_path / "parent" / "child" / "ABP-300.mp4")
    (tmp_path / "parent" / ".skip").write_text("", encoding="utf-8")
    result = scan_eligible_files(_scan_config(tmp_path))
    assert result == {}


# endregion


# region 生命周期与结束原因


def test_lifecycle_rejects_concurrent_begin_and_emits_order():
    from mdcx.core.scrape_lifecycle import ScrapeLifecycle

    inst = ScrapeLifecycle()
    seen: list[str] = []
    inst.subscribe(lambda event: seen.append(type(event).__name__))

    assert inst.begin(FileMode.Default, None, "a") is True
    assert inst.begin(FileMode.Default, None, "b") is False
    assert inst.is_running() is True
    inst.finish("completed")
    assert inst.is_running() is False
    inst.finish("completed")  # 重复结束静默忽略
    assert seen == ["ScrapeStarted", "ScrapeFinished"]


def test_lifecycle_listener_exception_does_not_break_others():
    from mdcx.core.scrape_lifecycle import ScrapeLifecycle

    inst = ScrapeLifecycle()
    seen: list[str] = []

    def bad(_event):
        raise RuntimeError("listener boom")

    inst.subscribe(bad)
    inst.subscribe(lambda event: seen.append(type(event).__name__))
    inst.begin(FileMode.Default, None, "a")
    inst.finish("completed")
    assert seen == ["ScrapeStarted", "ScrapeFinished"]


class _FakeProvider:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def _capture_finish(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str | None]]:
    from mdcx.core import scraper as scraper_module

    events: list[tuple[str, str | None]] = []
    monkeypatch.setattr(scraper_module.lifecycle, "finish", lambda outcome, error=None: events.append((outcome, error)))
    return events


@pytest.mark.asyncio
async def test_scraper_run_emits_completed_and_closes_provider(monkeypatch: pytest.MonkeyPatch):
    from mdcx.core import scraper as scraper_module

    events = _capture_finish(monkeypatch)

    async def fake_run(self, file_mode, movie_list):
        return None

    monkeypatch.setattr(scraper_module.Scraper, "_run", fake_run)
    provider = _FakeProvider()
    await scraper_module.Scraper(crawler_provider=provider).run(FileMode.Default, None)

    assert provider.closed is True
    assert events == [("completed", None)]


@pytest.mark.asyncio
async def test_scraper_run_emits_error_and_reraises(monkeypatch: pytest.MonkeyPatch):
    from mdcx.core import scraper as scraper_module

    events = _capture_finish(monkeypatch)

    async def fake_run(self, file_mode, movie_list):
        raise RuntimeError("boom")

    monkeypatch.setattr(scraper_module.Scraper, "_run", fake_run)
    provider = _FakeProvider()
    with pytest.raises(RuntimeError, match="boom"):
        await scraper_module.Scraper(crawler_provider=provider).run(FileMode.Default, None)

    assert provider.closed is True
    assert events[0][0] == "error"
    assert "boom" in (events[0][1] or "")


@pytest.mark.asyncio
async def test_scraper_run_emits_interrupted_on_cancellation(monkeypatch: pytest.MonkeyPatch):
    import asyncio

    from mdcx.core import scraper as scraper_module

    events = _capture_finish(monkeypatch)

    async def fake_run(self, file_mode, movie_list):
        raise asyncio.CancelledError

    monkeypatch.setattr(scraper_module.Scraper, "_run", fake_run)
    with pytest.raises(asyncio.CancelledError):
        await scraper_module.Scraper(crawler_provider=_FakeProvider()).run(FileMode.Default, None)

    assert events == [("interrupted", None)]


@pytest.mark.asyncio
async def test_scraper_run_emits_interrupted_after_manual_stop(monkeypatch: pytest.MonkeyPatch):
    from mdcx.core import scraper as scraper_module
    from mdcx.models.flags import Flags

    events = _capture_finish(monkeypatch)

    async def fake_run(self, file_mode, movie_list):
        Flags.scrape_interrupted = True
        return None

    monkeypatch.setattr(scraper_module.Scraper, "_run", fake_run)
    await scraper_module.Scraper(crawler_provider=_FakeProvider()).run(FileMode.Default, None)

    assert events == [("interrupted", None)]


def test_start_new_scrape_refuses_when_round_running():
    """互斥门: 已有轮次运行时 start_new_scrape 直接返回 False, 不会启动第二个 Scraper。"""
    from mdcx.core.scraper import start_new_scrape

    assert lifecycle.begin(FileMode.Default, None, "test") is True
    try:
        assert start_new_scrape(FileMode.Default, source="monitor") is False
    finally:
        lifecycle.finish("completed")


# endregion
