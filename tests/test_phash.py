from pathlib import Path

import pytest
from PIL import Image

from mdcx.utils.phash import compute_video_phash, hamming_distance, image_phash


def _sample_image() -> Image.Image:
    image = Image.new("RGB", (128, 72), (20, 80, 160))
    for x in range(30):
        image.putpixel((x, x % 72), (255, 0, 0))
    return image


def test_image_phash_is_stable_and_hex():
    image = _sample_image()
    first = image_phash(image)
    second = image_phash(image)
    assert first == second
    assert len(first) == 16
    int(first, 16)

    resized = image.resize((320, 180), Image.Resampling.LANCZOS)
    # 同一画面缩放后感知哈希应保持稳定（允许极少位差异）
    assert hamming_distance(first, image_phash(resized)) <= 4


def test_image_phash_differs_for_different_images():
    first = image_phash(_sample_image())
    different = Image.new("RGB", (128, 72), (240, 240, 240))
    for x in range(128):
        different.putpixel((x, x % 72), (0, 0, 0))
    assert hamming_distance(first, image_phash(different)) > 4


def test_hamming_distance_handles_bad_values():
    assert hamming_distance("0000000000000000", "ffffffffffffffff") == 64
    assert hamming_distance("not-a-hash", "0000000000000000") == 64


def test_compute_video_phash_returns_none_for_missing_file(tmp_path: Path):
    assert compute_video_phash(tmp_path / "missing.mp4") is None


def test_compute_video_phash_extracts_frames(tmp_path: Path):
    av = pytest.importorskip("av")
    np = pytest.importorskip("numpy")

    video_path = tmp_path / "sample.mp4"
    try:
        container = av.open(str(video_path), mode="w")
        stream = container.add_stream("mpeg4", rate=10)
        stream.width = 160
        stream.height = 120
        stream.pix_fmt = "yuv420p"
        for index in range(40):
            pixels = np.zeros((120, 160, 3), dtype=np.uint8)
            pixels[:, :, 0] = index * 6
            pixels[:, :, 1] = 255 - index * 6
            frame = av.VideoFrame.from_ndarray(pixels, format="rgb24")
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
        container.close()
    except Exception as exc:  # pragma: no cover - 运行环境缺少编码器时跳过
        pytest.skip(f"无法生成测试视频: {exc}")

    result = compute_video_phash(video_path)
    assert result is not None
    phash, duration = result
    assert len(phash) == 16
    int(phash, 16)
    assert duration == 4
