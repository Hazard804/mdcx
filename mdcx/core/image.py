"""
刮削过程所需图片操作
"""

import os
import time
import traceback
from pathlib import Path
from typing import cast

from PIL import Image

from ..base.image import add_mark_thread
from ..config.enums import DownloadableFile, FixedScrapingType, MarkType
from ..config.manager import manager
from ..models.log_buffer import LogBuffer
from ..models.log_style import brief, image_from_label, seconds
from ..models.types import CrawlersResult, FileInfo, OtherInfo
from ..signals import signal
from ..utils import executor, get_used_time
from ..utils.file import check_pic_async, copy_file_sync, delete_file_sync
from .face_crop import get_face_crop_left
from .mosaic import has_leak_mark, has_ltx_mark, has_umr_mark, has_uncensored_mark, is_censored_mosaic

YOUMA_RIGHT_CROP_TYPES = {FixedScrapingType.YOUMA}
FACE_FALLBACK_CROP_TYPES = {
    FixedScrapingType.WUMA,
    FixedScrapingType.FC2,
    FixedScrapingType.OUMEI,
    FixedScrapingType.GUOCHAN,
    FixedScrapingType.SUREN,
    FixedScrapingType.AUTO,
}


async def add_mark(json_data: OtherInfo, file_info: FileInfo, mosaic: str):
    poster_marked = json_data.poster_marked
    thumb_marked = json_data.thumb_marked
    fanart_marked = json_data.fanart_marked
    download_files = manager.config.download_files
    mark_type = manager.config.mark_type
    has_sub = file_info.has_sub
    definition = file_info.definition
    mark_list = []
    if ("K" in definition or "UHD" in definition) and MarkType.HD in mark_type:
        if "8" in definition:
            mark_list.append("8K")
        else:
            mark_list.append("4K")
    if has_sub and MarkType.SUB in mark_type:
        mark_list.append("字幕")

    if is_censored_mosaic(mosaic):
        if MarkType.YOUMA in mark_type:
            mark_list.append("有码")
    elif has_umr_mark(mosaic):
        if MarkType.UMR in mark_type:
            # LTX 使用专属水印，其余破解方式沿用「破解」
            mark_list.append("LTX" if has_ltx_mark(file_info.destroyed) else "破解")
        elif MarkType.UNCENSORED in mark_type:
            mark_list.append("无码")
    elif has_leak_mark(mosaic):
        if MarkType.LEAK in mark_type:
            mark_list.append("流出")
        elif has_uncensored_mark(mosaic) and MarkType.UNCENSORED in mark_type:
            mark_list.append("无码")
    elif has_uncensored_mark(mosaic) and MarkType.UNCENSORED in mark_type:
        mark_list.append("无码")

    if mark_list:
        download_files = manager.config.download_files
        mark_show_type = ",".join(mark_list)
        poster_path = json_data.poster_path
        thumb_path = json_data.thumb_path
        fanart_path = json_data.fanart_path

        if (
            manager.config.thumb_mark == 1
            and DownloadableFile.THUMB in download_files
            and thumb_path
            and not thumb_marked
        ):
            await add_mark_thread(thumb_path, mark_list)
            LogBuffer.log().write(f"\n ✅ 缩略图 add watermark: {mark_show_type}!")
        if (
            manager.config.poster_mark == 1
            and DownloadableFile.POSTER in download_files
            and poster_path
            and not poster_marked
        ):
            await add_mark_thread(poster_path, mark_list)
            LogBuffer.log().write(f"\n ✅ 封面 add watermark: {mark_show_type}!")
        if (
            manager.config.fanart_mark == 1
            and DownloadableFile.FANART in download_files
            and fanart_path
            and not fanart_marked
        ):
            await add_mark_thread(fanart_path, mark_list)
            LogBuffer.log().write(f"\n ✅ 背景图 add watermark: {mark_show_type}!")


def _right_crop_box(width: int, height: int) -> tuple[int, int, int, int]:
    ax, ay, bx, by = width / 1.9, 0, width, height
    if width == 800:
        if height == 439:
            ax, ay, bx, by = 420, 0, width, height
        elif 499 <= height <= 503:
            ax, ay, bx, by = 437, 0, width, height
        else:
            ax, ay, bx, by = 421, 0, width, height
    elif width == 840 and height == 472:
        ax, ay, bx, by = 473, 0, 788, height
    return int(ax), int(ay), int(bx), int(by)


def _center_crop_box(width: int, height: int) -> tuple[int, int, int, int]:
    crop_width = int(height / 1.5)
    ax = max(int((width - crop_width) / 2), 0)
    ay = 0
    bx = min(ax + crop_width, width)
    by = height
    return ax, ay, bx, by


def cut_thumb_to_poster(
    json_data: CrawlersResult,
    thumb_path: Path,
    poster_path: Path,
    scraping_type: FixedScrapingType,
    log_fn=None,
):
    start_time = time.time()
    log = log_fn or LogBuffer.log().write
    if os.path.exists(poster_path):
        delete_file_sync(poster_path)

    img = None
    img_new = None
    img_new_png = None
    # 打开图片, 获取图片尺寸
    try:
        img = Image.open(thumb_path)  # 返回一个Image对象
        img = cast("Image.Image", img)

        w, h = img.size
        prop = h / w
        log(f"\n 🖼 封面裁剪: 开始处理（{scraping_type.value}），源图 {w}x{h}")

        # 优先按图片比例决定基础裁剪方式，保持旧版自动裁剪行为。
        if prop >= 1.4:
            copy_file_sync(thumb_path, poster_path)
            log(f"\n ✅ 封面完成 复制缩略图 {seconds(get_used_time(start_time))}")
            json_data.poster_from = "copy thumb"
            img.close()
            return True
        if prop >= 1:
            json_data.poster_from = "thumb center"
            ax, ay, bx, by = _center_crop_box(w, h)
            log("\n 🖼 封面裁剪: 图片接近竖图，使用居中裁剪")

        # 横图有码作品固定走右裁剪；其余已枚举类型优先做人脸识别，失败后回退居中裁剪。
        elif scraping_type in YOUMA_RIGHT_CROP_TYPES:
            json_data.poster_from = "thumb right"
            ax, ay, bx, by = _right_crop_box(w, h)
            log("\n 🖼 封面裁剪: 命中有码右裁策略")
        elif scraping_type in FACE_FALLBACK_CROP_TYPES:
            crop_width = int(h / 1.5)
            face_left = get_face_crop_left(img, crop_width, log_fn=log)
            if face_left is None:
                json_data.poster_from = "thumb center"
                ax, ay, bx, by = _center_crop_box(w, h)
            else:
                json_data.poster_from = "thumb face"
                ax, ay, bx, by = face_left, 0, face_left + crop_width, h
                if bx > w:
                    bx = w
                    ax = max(bx - crop_width, 0)
        else:
            json_data.poster_from = "thumb center"
            ax, ay, bx, by = _center_crop_box(w, h)
            log("\n 🖼 封面裁剪: 未配置专用策略，默认居中裁剪")

        # 裁剪并保存
        img_new = img.convert("RGB")
        img_new = cast("Image.Image", img_new)
        img_new_png = img_new.crop((ax, ay, bx, by))
        img_new_png.save(poster_path, quality=95, subsampling=0)
        if executor.run(check_pic_async(poster_path)):
            log(f"\n ✅ 封面完成 {image_from_label(json_data.poster_from)} {seconds(get_used_time(start_time))}")
            return True
        log(f"\n ❌ 封面裁剪失败 {image_from_label(json_data.poster_from)} {seconds(get_used_time(start_time))}")
    except Exception as e:
        log(f"\n ❌ 封面处理失败 {image_from_label(json_data.poster_from)}\n    {brief(e)}")
        signal.show_traceback_log(traceback.format_exc())
        signal.show_log_text(f"    图片: {thumb_path}")
        return False
    finally:
        if img_new_png:
            img_new_png.close()
        if img_new:
            img_new.close()
        if img:
            img.close()
    return False
