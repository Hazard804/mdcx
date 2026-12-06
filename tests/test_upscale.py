"""图片超分判定规则的单元测试。

只覆盖纯逻辑（水位、幂等、极小图放弃），不依赖 GPU 与真实推理：
推理链路的实测见开发记录，CI 环境没有可用的 Vulkan 设备。
"""

import pytest

from mdcx.config.enums import UpscaleTarget
from mdcx.core.upscale import FLOOR_HEIGHT, HD_EDGE_LIMIT, SCALE, skip_reason


def test_cropped_poster_should_upscale():
    # 项目的封面裁剪产物: 358x538, 高度 538 < 700, 2 倍后 1076 >= 700
    assert skip_reason((358, 538)) == ""


def test_landscape_thumb_should_upscale():
    # 横版缩略图 800x538 高度同样低于水位，勾选缩略图时应放大到 1600x1076
    assert skip_reason((800, 538)) == ""


def test_result_is_idempotent():
    # 超分结果 716x1076 必须被「已达标」挡住，否则会被二次放大
    reason = skip_reason((716, 1076))
    assert "已达" in reason


def test_too_small_is_skipped():
    # 147x221 用 2 倍也只有 442，跨不过水位，放大只是把块效应变成清晰的噪点
    reason = skip_reason((147, 221))
    assert "分辨率过低" in reason


def test_hd_image_untouched():
    assert "已是高清图" in skip_reason((3200, 4800))
    # 刚好到上限的图也按高清处理
    assert "已是高清图" in skip_reason((HD_EDGE_LIMIT, 1000))


def test_boundary_at_floor():
    # 恰好等于水位不处理，略低于水位才处理
    assert skip_reason((500, FLOOR_HEIGHT)) != ""
    assert skip_reason((500, FLOOR_HEIGHT - 1)) == ""


def test_scale_is_positive_and_sane():
    assert SCALE == 2
    # 一次放大必须能跨过水位，否则 [350, 700) 这个区间会全部失效
    assert FLOOR_HEIGHT // SCALE < FLOOR_HEIGHT


@pytest.mark.parametrize(
    "size",
    [
        (358, 538),  # 裁剪封面
        (800, 538),  # 横版缩略图
        (500, 690),  # 水位上方的长条图
    ],
)
def test_upscale_result_will_pass_next_round(size):
    """幂等的核心断言：凡是判定要处理的图，放大后必须被挡住。"""
    assert skip_reason(size) == ""
    width, height = size
    assert skip_reason((width * SCALE, height * SCALE)) != ""


def test_legacy_upscale_options_are_migrated():
    """旧的倍数/阈值/条件字段必须被迁移层清掉，并过滤掉已废弃的 fanart。

    这些选项现在由内部固定（2 倍 / 700px），旧配置直接交给 Pydantic 会静默忽略，
    但保存时又会写回一份无意义的字段，所以必须在迁移层删除。
    """
    from mdcx.config.migrations import migrate_config_data
    from mdcx.config.models import Config

    data = {
        "config_version": 3,
        "upscale_enabled": True,
        "upscale_scale": 4,
        "upscale_trigger": "size",
        "upscale_max_kb": 150,
        "upscale_max_height": 1200,
        "upscale_targets": ["poster", "thumb", "fanart"],
    }
    migrate_config_data(data)
    assert not {k for k in data if k in ("upscale_scale", "upscale_trigger", "upscale_max_kb", "upscale_max_height")}
    assert data["upscale_targets"] == ["poster", "thumb"]

    config = Config.model_validate(data)
    assert config.upscale_targets == [UpscaleTarget.POSTER, UpscaleTarget.THUMB]

    # 只勾了背景图的旧配置没有可用目标，回落到封面图，否则启用后什么都不处理
    only_fanart = {"upscale_targets": ["fanart"]}
    migrate_config_data(only_fanart)
    assert only_fanart["upscale_targets"] == ["poster"]
