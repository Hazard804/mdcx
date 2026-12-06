"""低分辨率图片超分：判定、推理、校验与回退。

引擎使用 realcugan-ncnn-vulkan（ncnn + Vulkan，macOS 上经 MoltenVK 走 Metal），
随安装包分发到 ``upscale/`` 目录，首次使用时复制到用户数据目录再执行：

- Windows 的 onefile 会把资源解压到临时目录，直接执行即可，但统一走副本可以复用探测结果；
- macOS 的 .app 里文件即使有执行位也不允许改权限，改动会破坏 bundle 签名，
  因此必须复制到 bundle 外部（``userdata/upscale``）后再 ``chmod``。

超分是破坏性且不可逆的操作（每轮都会重新编码一次），所以幂等由尺寸水位保证：
只有「一次放大就能跨过水位」的图片才会被处理，处理完必然达到水位，下次必然跳过。
"""

import asyncio
import os
import shutil
import subprocess
import sys
import threading
import time
import zlib
from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from PIL import Image

from ..config.enums import UpscaleTarget
from ..config.manager import manager
from ..config.resources import resources
from ..consts import IS_MAC, IS_PYINSTALLER, IS_WINDOWS
from ..models.log_buffer import LogBuffer
from ..models.log_style import ICON_INFO, ICON_SKIP, ICON_SUCCESS, ICON_WARN, brief
from ..utils import get_used_time

ENGINE_NAME = "realcugan-ncnn-vulkan"
# 变化时会让用户数据目录里的引擎副本整体重拷一次
ENGINE_VERSION = "20220728-n0"
MODEL_DIR_NAME = "models-se"
# realcugan 用 -n 选降噪等级, 等级决定加载哪个权重文件: -1=conservative, 0=no-denoise, 1~3=denoise。
# 这里固定 -n 0, 对应 no-denoise 权重: 实测对封面这类重压缩 JPEG 效果最好, 又能保住文字笔画。
MODEL_VARIANT = "no-denoise"
NOISE_LEVEL = "0"

# 单图推理超时。实测 358x538 在独显上 0.7s、纯 CPU 2.3s，留足低配机器的余量。
ENGINE_TIMEOUT = 120.0
# 同时进行的推理进程数。ncnn 每个进程都能吃满 GPU，进程太多反而互相抢占。
WORKER_LIMIT = 2

# 长边超过该值视为「已经是高清图」，无论配置如何都不再放大。
HD_EDGE_LIMIT = 2800
# 超分结果至少要到这个高度，否则放大没有意义，且下一轮还会被重新选中。
FLOOR_HEIGHT = 700


class UpscaleResult(StrEnum):
    UPSCALED = "upscaled"
    SKIPPED = "skipped"
    FAILED = "failed"


TARGET_LABELS = {
    UpscaleTarget.POSTER: "封面图",
    UpscaleTarget.THUMB: "缩略图",
    UpscaleTarget.FANART: "背景图",
}


class _EngineState:
    """引擎定位结果，进程内只解析一次。"""

    def __init__(self) -> None:
        self.engine: Path | None = None
        self.models_dir: Path | None = None
        self.error: str = ""
        # 探测结果缓存: None 表示尚未探测
        self.gpu_ready: bool | None = None
        # 探测失败的原因，用于第二次调用时给出同样的说明而不是一个裸 "-1"
        self.probe_error: str = ""


_engine_state = _EngineState()
_engine_lock = threading.RLock()


def _bundled_base() -> Path:
    """安装包内（或源码目录）的 upscale 根目录。"""
    if IS_PYINSTALLER:
        return Path(getattr(sys, "_MEIPASS", "")) / "upscale"
    return Path(__file__).resolve().parents[2] / "upscale"


def _bundled_engine_dir(base: Path) -> Path:
    """引擎所在目录。打包后引擎直接铺在 upscale 根目录，源码运行时在平台子目录。"""
    if IS_PYINSTALLER:
        return base
    return base / ("mac" if IS_MAC else "win")


def _bundled_engine_path(base: Path) -> Path:
    name = f"{ENGINE_NAME}.exe" if IS_WINDOWS else ENGINE_NAME
    return _bundled_engine_dir(base) / name


def _bundled_models_path(base: Path) -> Path:
    return base / "models" / MODEL_DIR_NAME


def _make_executable(path: Path) -> None:
    """补上执行位。macOS 上 zipfile 解压与 PyInstaller 收集都会丢权限位。"""
    if IS_WINDOWS:
        return
    try:
        mode = path.stat().st_mode
        path.chmod(mode | 0o111)
    except OSError:
        pass


def _prepare_engine() -> tuple[Path | None, Path | None, str]:
    """定位可用的引擎与模型，必要时先复制到用户数据目录。

    返回 (引擎路径, 模型目录, 错误信息)。错误信息非空表示当前环境不可用。
    """
    with _engine_lock:
        if _engine_state.engine is not None or _engine_state.error:
            return _engine_state.engine, _engine_state.models_dir, _engine_state.error

        base = _bundled_base()
        bundled_engine = _bundled_engine_path(base)
        if not bundled_engine.is_file():
            _engine_state.error = f"安装包内缺少超分引擎（{bundled_engine.name}）"
            return None, None, _engine_state.error

        target_root = resources.u("upscale")
        target_engine_dir = target_root / "engine"
        target_models_dir = target_root / "models" / MODEL_DIR_NAME
        target_engine = target_engine_dir / bundled_engine.name
        stamp = target_root / "VERSION"

        need_copy = True
        if target_engine.is_file() and stamp.is_file():
            try:
                need_copy = stamp.read_text(encoding="utf-8").strip() != ENGINE_VERSION
            except OSError:
                need_copy = True

        if need_copy:
            try:
                # 副本与包内版本不一致时整体重拷，避免半个引擎留下
                if target_engine_dir.exists():
                    shutil.rmtree(target_engine_dir, ignore_errors=True)
                if target_models_dir.exists():
                    shutil.rmtree(target_models_dir, ignore_errors=True)
                target_engine_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(bundled_engine, target_engine)
                # Windows 引擎依赖同目录的 vcomp140.dll；源码运行时它躺在平台子目录里
                for extra in _bundled_engine_dir(base).glob("*.dll"):
                    shutil.copy2(extra, target_engine_dir / extra.name)
                models_src = _bundled_models_path(base)
                if not models_src.is_dir():
                    _engine_state.error = "安装包内缺少超分模型"
                    return None, None, _engine_state.error
                shutil.copytree(models_src, target_models_dir)
                stamp.write_text(ENGINE_VERSION, encoding="utf-8")
            except OSError as e:
                _engine_state.error = f"超分引擎复制失败（{brief(e)}）"
                return None, None, _engine_state.error

        _make_executable(target_engine)
        if not target_engine.is_file():
            _engine_state.error = "超分引擎不可用"
            return None, None, _engine_state.error

        _engine_state.engine = target_engine
        _engine_state.models_dir = target_models_dir
        return target_engine, target_models_dir, ""


def _run_engine(
    engine: Path,
    models_dir: Path,
    src: Path,
    dst: Path,
    scale: int,
    gpu: str,
    timeout: float = ENGINE_TIMEOUT,
) -> tuple[int, str]:
    """调用引擎推理。返回 (返回码, 末行输出)。

    ``-m`` 必须给绝对路径: realcugan 会把相对路径拼在「可执行文件所在目录」后面,
    与进程 cwd 无关, 传相对路径会去 engine/models-se 下找模型而失败。
    """
    args = [
        str(engine),
        "-i",
        str(src),
        "-o",
        str(dst),
        "-m",
        str(models_dir),
        "-s",
        str(scale),
        "-n",
        NOISE_LEVEL,
        "-g",
        gpu,
        "-t",
        "128",
        "-f",
        "png",
    ]
    try:
        # GUI 进程里直接拉起 console 程序会闪一次黑框，必须显式隐藏
        creationflags = subprocess.CREATE_NO_WINDOW if IS_WINDOWS else 0
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout, creationflags=creationflags)
    except subprocess.TimeoutExpired:
        return -1, f"超时 {timeout:.0f}s"
    except OSError as e:
        return -2, brief(e)
    tail = (proc.stderr or proc.stdout or "").strip().splitlines()
    return proc.returncode, tail[-1] if tail else ""


def _model_weight(models_dir: Path, scale: int) -> Path:
    return models_dir / f"up{scale}x-{MODEL_VARIANT}.bin"


def probe_engine() -> tuple[bool, str]:
    """跑一张 64x64 纯色图确认 GPU 可用。

    ncnn-vulkan 在无 Vulkan/Metal 设备时不会给出可读错误，只会返回非 0，
    所以必须真正跑一次推理才能判断，不能只看文件是否存在。
    """
    with _engine_lock:
        if _engine_state.gpu_ready is not None:
            if _engine_state.gpu_ready:
                return True, "0"
            return False, _engine_state.probe_error or "无可用图形设备，已回退 CPU"

        engine, models_dir, error = _prepare_engine()
        if engine is None or models_dir is None:
            return False, error
        missing = _model_weight(models_dir, 2)
        if not missing.is_file():
            return False, f"缺少超分模型 {missing.name}"

        probe_dir = resources.u("upscale/tmp")
        probe_dir.mkdir(parents=True, exist_ok=True)
        src = probe_dir / "_probe.png"
        dst = probe_dir / "_probe_out.png"
        code = -3
        try:
            Image.new("RGB", (64, 64), (120, 80, 60)).save(src)
            code, note = _run_engine(engine, models_dir, src, dst, 2, "0", timeout=30)
            ok = code == 0 and dst.is_file()
        except Exception as e:
            note = brief(e)
            ok = False
        finally:
            src.unlink(missing_ok=True)
            dst.unlink(missing_ok=True)

        _engine_state.gpu_ready = ok
        _engine_state.probe_error = "" if ok else f"超分引擎不可用（返回 {code}）{note}".strip()
        if ok:
            return True, "0"
        return False, _engine_state.probe_error


def _config_gate() -> str:
    """把配置换算成判定参数，返回错误说明（空表示配置可用）。"""
    if not manager.config.upscale_enabled:
        return "未启用图片超分"
    scale = int(manager.config.upscale_scale)
    if scale not in (2, 3, 4):
        return f"超分倍数 {scale} 不支持"
    if not manager.config.upscale_targets:
        return "未选择超分目标"
    return ""


def skip_reason(
    size: tuple[int, int],
    file_size: int,
    scale: int,
    trigger: str,
    max_kb: int,
    max_height: int,
) -> str:
    """返回跳过原因，空字符串表示应当超分。

    判定顺序：高清上限 -> 用户条件 -> 已达标 -> 倍数过低。

    幂等由两条共同保证：结果高度必然 >= 水位，所以第二轮会被「已达标」挡住，
    或者在结果已经高于阈值时根本不再满足触发条件。只靠"低于阈值就放大"会
    147->294->588->1176 每轮重编码一次。
    """
    width, height = size
    if max(width, height) >= HD_EDGE_LIMIT:
        return f"{width}x{height} 已是高清图"

    by_size = file_size < max_kb * 1024
    by_height = height < max_height
    if trigger == "size":
        matched = by_size
    elif trigger == "height":
        matched = by_height
    elif trigger == "both":
        matched = by_size and by_height
    else:
        matched = by_size or by_height
    if not matched:
        details = [f"{file_size // 1024}KB{'<' if by_size else '>='}{max_kb}KB"]
        details.append(f"高{height}{'<' if by_height else '>='}{max_height}")
        return f"{width}x{height} 不满足触发条件（{'，'.join(details)}）"

    floor = FLOOR_HEIGHT
    if height >= floor:
        return f"{width}x{height} 已达标（{height} >= {floor}）"
    if height * scale < floor:
        return f"{width}x{height} 分辨率过低，{scale} 倍后 {height * scale} 仍不足 {floor}"
    return ""


def upscale_one(path: Path, scale: int, gpu: str) -> tuple[UpscaleResult, str]:
    """处理单张图片：判定 → 推理 → 校验 → 原子替换 → 失败回退。"""
    try:
        with Image.open(path) as img:
            src_size = img.size
            img.verify()
    except Exception as e:
        return UpscaleResult.FAILED, f"图片损坏（{brief(e)}）"

    try:
        file_size = path.stat().st_size
    except OSError:
        file_size = 0

    reason = skip_reason(
        src_size,
        file_size,
        scale,
        str(manager.config.upscale_trigger),
        int(manager.config.upscale_max_kb),
        int(manager.config.upscale_max_height),
    )
    if reason:
        return UpscaleResult.SKIPPED, reason

    engine, models_dir, error = _prepare_engine()
    if engine is None or models_dir is None:
        return UpscaleResult.FAILED, error
    if not _model_weight(models_dir, scale).is_file():
        return UpscaleResult.FAILED, f"缺少 {scale} 倍超分模型"

    tmp_dir = resources.u("upscale/tmp")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    # 中间文件必须唯一: 每部影片都有 poster.jpg, 共享 tmp 目录下同名会互相覆盖
    tmp_png = tmp_dir / f"{path.stem}-{uuid4().hex[:8]}.[SR].png"
    tmp_jpg = path.with_suffix(".[SR].jpg")

    start_time = time.time()
    code, note = _run_engine(engine, models_dir, path, tmp_png, scale, gpu)
    cost = get_used_time(start_time)
    if code != 0 or not tmp_png.is_file():
        tmp_png.unlink(missing_ok=True)
        return UpscaleResult.FAILED, f"引擎返回 {code} {note}".strip()

    try:
        with Image.open(tmp_png) as img:
            out_size = img.size
            expect_w, expect_h = src_size[0] * scale, src_size[1] * scale
            # ncnn 的 tile 边界可能带来 1~2 px 差异
            if abs(out_size[0] - expect_w) > 2 or abs(out_size[1] - expect_h) > 2:
                return UpscaleResult.FAILED, f"输出尺寸异常 {out_size[0]}x{out_size[1]}"
            # 与 core/image.py 保持同一套保存参数，避免体积失控
            img.convert("RGB").save(tmp_jpg, quality=95, subsampling=0)
    except Exception as e:
        # 转码中途失败会留下半个 jpg，下次刮削会被当成有效图片扫到
        tmp_jpg.unlink(missing_ok=True)
        return UpscaleResult.FAILED, f"转码失败（{brief(e)}）"
    finally:
        tmp_png.unlink(missing_ok=True)

    if not tmp_jpg.is_file() or tmp_jpg.stat().st_size < 1024:
        tmp_jpg.unlink(missing_ok=True)
        return UpscaleResult.FAILED, "输出为空"

    try:
        os.replace(tmp_jpg, path)
    except OSError as e:
        tmp_jpg.unlink(missing_ok=True)
        return UpscaleResult.FAILED, f"替换原图失败（{brief(e)}）"
    return UpscaleResult.UPSCALED, f"{src_size[0]}x{src_size[1]} → {out_size[0]}x{out_size[1]} ({cost:.2f}s)"


def _fingerprint(path: Path) -> tuple[int, int] | None:
    """文件大小 + 首 64KB 的 CRC，用来判断两张图是不是同一份内容。

    fanart 默认就是 thumb 的副本（core/web.py 的 fanart_download 文档字符串写着「复制thumb为fanart」），
    不按内容归组就会对同一张图推理两次：白花一倍时间，而且两份结果会因重新编码略有差异。
    """
    try:
        stat = path.stat()
        with path.open("rb") as f:
            head = f.read(64 * 1024)
        return stat.st_size, zlib.crc32(head)
    except OSError:
        return None


async def upscale_images(paths: list[tuple[Path | None, UpscaleTarget]], log_fn=None) -> dict[str, int]:
    """批量超分入口。paths 为「路径 -> 图片类型」列表，只处理勾选的类型。"""
    log = log_fn or LogBuffer.log().write
    gate = _config_gate()
    if gate:
        return {}

    targets = set(manager.config.upscale_targets)
    seen: set[Path] = set()
    candidates: list[tuple[Path, UpscaleTarget]] = []
    for path, kind in paths:
        if not path or kind not in targets or not path.is_file():
            continue
        try:
            key = path.resolve()
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        candidates.append((path, kind))
    if not candidates:
        return {}

    ok, engine_id = await asyncio.to_thread(probe_engine)
    if not ok:
        log(f"\n {ICON_WARN} 图片超分跳过：{engine_id}")
        return {}

    scale = int(manager.config.upscale_scale)
    sem = asyncio.Semaphore(WORKER_LIMIT)
    stats: dict[str, int] = {}

    # 同内容的多份文件（thumb 与其副本 fanart）只推理一次，其余直接复制结果
    groups: dict[tuple[int, int], list[tuple[Path, UpscaleTarget]]] = {}
    loose: list[list[tuple[Path, UpscaleTarget]]] = []
    for item in candidates:
        fp = _fingerprint(item[0])
        if fp is None:
            loose.append([item])
        else:
            groups.setdefault(fp, []).append(item)
    batches = [*groups.values(), *loose]

    async def one(batch: list[tuple[Path, UpscaleTarget]]) -> None:
        path, kind = batch[0]
        async with sem:
            result, note = await asyncio.to_thread(upscale_one, path, scale, engine_id)
            reused: list[tuple[Path, UpscaleTarget]] = []
            if result is UpscaleResult.UPSCALED:
                for twin_path, twin_kind in batch[1:]:
                    try:
                        shutil.copy2(path, twin_path)
                    except OSError:
                        continue
                    reused.append((twin_path, twin_kind))

        stats[result.value] = stats.get(result.value, 0) + 1
        label = TARGET_LABELS.get(kind, "图片")
        if result is UpscaleResult.UPSCALED:
            log(f"\n {ICON_SUCCESS} {label}超分: {note}")
        elif result is UpscaleResult.FAILED:
            log(f"\n {ICON_WARN} {label}超分失败，保留原图: {note}")
        else:
            log(f"\n {ICON_SKIP} {label}超分跳过: {note}")
        for twin_path, twin_kind in reused:
            stats[UpscaleResult.UPSCALED.value] += 1
            twin_label = TARGET_LABELS.get(twin_kind, "图片")
            log(f"\n {ICON_SUCCESS} {twin_label}超分: 与{label}同一张图，直接复用结果")

    await asyncio.gather(*(one(batch) for batch in batches))

    upscaled = stats.get(UpscaleResult.UPSCALED.value, 0)
    skipped = stats.get(UpscaleResult.SKIPPED.value, 0)
    failed = stats.get(UpscaleResult.FAILED.value, 0)
    if upscaled:
        log(f"\n {ICON_INFO} 图片超分完成: 处理 {upscaled} 张，跳过 {skipped} 张，失败 {failed} 张")
    return stats


def reset_engine_cache() -> None:
    """测试使用：清空进程内的引擎与探测缓存。"""
    with _engine_lock:
        _engine_state.engine = None
        _engine_state.models_dir = None
        _engine_state.error = ""
        _engine_state.gpu_ready = None
        _engine_state.probe_error = ""
