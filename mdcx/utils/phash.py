"""欧美刮削兜底用的视频感知哈希（与 ThePornDB / namer 的 PHASH 方案对齐）.

算法要点（来自 ThePornDB/namer，MIT）：
- 取视频时长 5%~95% 区间均匀分布的 25 帧（5×5 网格），每帧等比缩放到宽 160；
- 按行优先拼成一张大图，再缩放到 64×64 灰度做二维 DCT；
- 取左上 8×8 低频系数与中位数比较，得到 64bit 指纹（16 位十六进制）；
- 时长取整秒，用于 ThePornDB 哈希结果的二次校验。

依赖全部是项目已有的 PyAV / Pillow / NumPy，不额外引入第三方库。
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from PIL import Image

if TYPE_CHECKING:
    import av

GRID_COLUMNS = 5
GRID_ROWS = 5
FRAME_COUNT = GRID_COLUMNS * GRID_ROWS
FRAME_WIDTH = 160
PHASH_SIZE = 8
PHASH_IMAGE_SIZE = 64

_COS_CACHE: dict[int, np.ndarray] = {}


def _cos_matrix(size: int) -> np.ndarray:
    """DCT-II 余弦矩阵（按行展开），整体尺度不影响与中位数的大小比较."""
    cached = _COS_CACHE.get(size)
    if cached is not None:
        return cached
    k = np.arange(size)[:, None]
    n = np.arange(size)[None, :]
    matrix = np.cos(np.pi * (2 * n + 1) * k / (2 * size))
    _COS_CACHE[size] = matrix
    return matrix


def _dct2(pixels: np.ndarray) -> np.ndarray:
    matrix = _cos_matrix(pixels.shape[0])
    return matrix @ pixels @ matrix.T


def image_phash(image: Image.Image) -> str:
    """按 namer / imagehash 的参数计算单张图片的 64bit pHash（十六进制）."""
    # 与 imagehash.phash(hash_size=8, high_freq_factor=8, resample=BILINEAR) 对齐：
    # 先 resize 到 hash_size*high_freq_factor，再转灰度。
    grayscale = (
        image.convert("RGB").resize((PHASH_IMAGE_SIZE, PHASH_IMAGE_SIZE), Image.Resampling.BILINEAR).convert("L")
    )
    pixels = np.asarray(grayscale, dtype=np.float64)
    dct = _dct2(pixels)
    low_freq = dct[:PHASH_SIZE, :PHASH_SIZE]
    median = float(np.median(low_freq))
    bits = (low_freq > median).flatten()
    value = 0
    for bit in bits:
        value = (value << 1) | int(bool(bit))
    return f"{value:016x}"


def hamming_distance(left: str, right: str) -> int:
    """计算两个十六进制哈希的汉明距离；格式异常返回一个大值."""
    try:
        return (int(left, 16) ^ int(right, 16)).bit_count()
    except (TypeError, ValueError):
        return 64


def _video_duration(container: av.container.InputContainer, stream: av.video.stream.VideoStream) -> float:
    if container.duration:
        return float(container.duration) / 1_000_000
    if stream.duration and stream.time_base:
        return float(stream.duration * stream.time_base)
    return 0.0


def _grab_frame(container: av.container.InputContainer, stream: av.video.stream.VideoStream, timestamp: float):
    """精确取时间点 timestamp（秒）处的一帧，行为对齐 ffmpeg -ss <t> -i <file>."""
    time_base = stream.time_base
    if not time_base:
        return None
    try:
        container.seek(max(0, int(timestamp / time_base)), stream=stream, backward=True)
    except Exception:
        return None
    last_frame = None
    try:
        for frame in container.decode(stream):
            frame_time = frame.time
            if frame_time is None:
                if frame.pts is not None:
                    frame_time = float(frame.pts * time_base)
                else:
                    continue
            last_frame = frame
            if frame_time + 1e-3 >= timestamp:
                return frame
    except Exception:
        return None
    # 极少数文件在末尾 seek 不到后续帧时，退回最后解出的帧
    return last_frame


def _frame_to_image(frame) -> Image.Image | None:
    try:
        width = frame.width
        height = frame.height
        if not width or not height:
            return None
        image = frame.to_image()
        target_height = max(2, int(round(height * FRAME_WIDTH / width / 2)) * 2)
        return image.convert("RGB").resize((FRAME_WIDTH, target_height), Image.Resampling.BICUBIC)
    except Exception:
        return None


def compute_video_phash(file_path: str | Path) -> tuple[str, int] | None:
    """计算视频文件的 (phash_hex, duration_seconds)；不可用时返回 None."""
    path = Path(str(file_path))
    if not path.is_file():
        return None
    try:
        import av
    except ImportError:  # pragma: no cover - 打包环境没有 PyAV 时直接放弃
        return None

    try:
        with av.open(str(path)) as container:
            stream = next((s for s in container.streams.video if s.type == "video"), None)
            if stream is None:
                return None
            duration = _video_duration(container, stream)
            if duration <= 0:
                return None
            # 对齐 namer：时长先四舍五入到 0.01 秒；过短视频（每段不足 0.03s）放弃
            duration = int(duration * 100 + 0.5) / 100
            if duration / FRAME_COUNT < 0.03:
                return None
            offset = 0.05 * duration
            step = (0.9 * duration) / FRAME_COUNT

            frames: list[Image.Image] = []
            for index in range(FRAME_COUNT):
                frame = _grab_frame(container, stream, offset + index * step)
                if frame is None:
                    return None
                image = _frame_to_image(frame)
                if image is None:
                    return None
                frames.append(image)

            cell_width = max(image.width for image in frames)
            cell_height = max(image.height for image in frames)
            sheet = Image.new("RGB", (cell_width * GRID_COLUMNS, cell_height * GRID_ROWS))
            for index, image in enumerate(frames):
                row, col = divmod(index, GRID_COLUMNS)
                sheet.paste(image, (col * cell_width, row * cell_height))
            return image_phash(sheet), int(duration)
    except Exception:
        return None
