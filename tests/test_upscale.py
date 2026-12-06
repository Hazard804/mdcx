"""图片超分判定规则的单元测试。

只覆盖纯逻辑（阈值、幂等水位、触发模式），不依赖 GPU 与真实推理：
推理链路的实测见开发记录，CI 环境没有可用的 Vulkan 设备。
"""

import pytest

from mdcx.core.upscale import FLOOR_HEIGHT, HD_EDGE_LIMIT, skip_reason


def test_below_threshold_should_upscale():
    # 项目的封面裁剪产物: 358x538, 高度 538 < 700, 2 倍后 1076 >= 700
    assert skip_reason((358, 538), 135 * 1024, 2, "either", 200, 700) == ""


def test_result_is_idempotent():
    # 超分结果 716x1076 必须被挡住，否则会二次放大
    reason = skip_reason((716, 1076), 418 * 1024, 2, "either", 200, 700)
    assert reason


def test_too_small_is_skipped():
    # 147x221 用 2 倍也只有 442，永远跨不过水位，必须直接放弃
    reason = skip_reason((147, 221), 12 * 1024, 2, "either", 200, 700)
    assert "分辨率过低" in reason


def test_hd_image_untouched():
    assert "已是高清图" in skip_reason((3200, 4800), 2048 * 1024, 4, "either", 800, 2000)


def test_large_threshold_does_not_block_upscale():
    # 高度阈值只决定"哪些图算低分辨率"，不决定"放大到多高"。
    # 用户把阈值设成 1200 时，358x538 仍应放大到 716，而不是因为 716 < 1200 被拒。
    assert skip_reason((358, 538), 135 * 1024, 2, "height", 200, 1200) == ""
    # 放大结果的下一轮必须被「已达标」挡住，否则会一路放大
    assert "已达标" in skip_reason((716, 1076), 418 * 1024, 2, "height", 200, 1200)


@pytest.mark.parametrize(
    "trigger,size,kb,expected",
    [
        ("size", (900, 400), 100 * 1024, ""),  # 体积小 -> 命中
        ("size", (900, 400), 400 * 1024, "不满足触发条件"),  # 体积大 -> 落空
        ("height", (900, 400), 400 * 1024, ""),  # 高度小 -> 命中
        ("height", (900, 1100), 400 * 1024, "不满足触发条件"),
    ],
)
def test_single_condition_modes(trigger, size, kb, expected):
    reason = skip_reason(size, kb, 2, trigger, 200, 700)
    if expected:
        assert expected in reason
    else:
        assert reason == ""


def test_either_and_both_differ():
    # 体积 300KB 超过 200KB（大小条件落空），高度 650 < 700（高度条件命中）
    size = (900, 650)
    kb = 300 * 1024
    assert skip_reason(size, kb, 2, "either", 200, 700) == ""
    assert "不满足触发条件" in skip_reason(size, kb, 2, "both", 200, 700)


def test_floor_constants_sane():
    # 水位必须高于默认阈值，否则默认配置下永远无法超分
    assert FLOOR_HEIGHT >= 700
    assert HD_EDGE_LIMIT >= FLOOR_HEIGHT * 2
