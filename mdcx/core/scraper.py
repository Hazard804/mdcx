import asyncio
import threading
import time
import traceback
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING

import aiofiles.os
from PyQt6.QtWidgets import QMessageBox

from ..base.file import (
    _clean_empty_fodlers,
    check_file,
    copy_trailer_to_theme_videos,
    get_movie_list,
    move_bif,
    move_file_to_failed_folder,
    move_other_file,
    move_torrent,
    newtdisk_creat_symlink,
    pic_some_deal,
    save_success_list,
)
from ..base.image import extrafanart_copy2, extrafanart_extras_copy
from ..config.enums import (
    DownloadableFile,
    EmbyAction,
    FixedScrapingType,
    KeepableFile,
    ReadMode,
    Switch,
    UpscaleTarget,
)
from ..config.extend import get_movie_path_setting, parse_media_paths
from ..config.manager import manager
from ..config.resources import resources
from ..crawler import CrawlerProvider
from ..models.enums import FileMode
from ..models.flags import FileDoneDict, Flags
from ..models.log_buffer import LogBuffer
from ..models.log_hub import LEVEL_DEBUG, set_log_number, set_task_progress
from ..models.log_style import (
    ICON_ERROR,
    ICON_INFO,
    ICON_NOTE,
    ICON_SKIP,
    ICON_SUCCESS,
    ICON_TIME,
    ICON_WARN,
    STAGE_CRAWL,
    STAGE_DONE,
    STAGE_FAIL,
    STAGE_IMAGE,
    STAGE_MOVE,
    STAGE_NFO,
    STAGE_START,
    STAGE_TRANSLATE,
    block_footer,
    block_title,
    brief,
    format_duration,
    render_summary,
    seconds,
)
from ..models.types import CrawlersResult, FileInfo, OtherInfo, ScrapeResult, ShowData
from ..signals import signal
from ..tools.emby_actor_image import update_emby_actor_photo
from ..tools.emby_actor_info import creat_kodi_actors
from ..utils import executor, get_current_time, get_real_time, get_used_time, split_path
from ..utils.dataclass import update
from ..utils.file import copy_file_async, move_file_async
from ..utils.path import is_any_descendant
from .file import creat_folder, deal_old_files, get_file_info_v2, get_output_name, move_movie
from .file_crawler import FileScraper, ScrapeClassification, classify_existing_scrape_result, classify_scrape_task
from .image import add_mark
from .media_resource import MediaResourceContext
from .nfo import get_nfo_data, write_nfo
from .scrape_lifecycle import lifecycle
from .translate import translate_actor, translate_info, translate_title_outline
from .upscale import upscale_images
from .utils import (
    add_definition_tag,
    deal_some_field,
    get_video_size,
    replace_special_word,
    replace_word,
    show_movie_info,
    show_result,
)
from .web import (
    extrafanart_download,
    fanart_download,
    poster_download,
    thumb_download,
    trailer_download,
)

if TYPE_CHECKING:
    from ..crawler import CrawlerProviderProtocol


class StopScrape(Exception): ...


class UnexpectedScrapeCancellation(Exception): ...


class Scraper:
    def __init__(self, crawler_provider: "CrawlerProviderProtocol"):
        self.crawler_provider = crawler_provider

    async def _run_tasks_with_limit(self, movie_list: list[Path], task_count: int, thread_number: int) -> None:
        task_iter = iter(enumerate(movie_list, 1))
        running_tasks: set[asyncio.Task[None]] = set()

        def _submit_next_task() -> bool:
            try:
                index, each_file = next(task_iter)
            except StopIteration:
                return False
            task_name = f"scrape-{index}/{task_count}:{each_file.name}"
            running_tasks.add(
                asyncio.create_task(self.process_one_file((each_file, index, task_count)), name=task_name)
            )
            return True

        for _ in range(min(thread_number, task_count)):
            _submit_next_task()

        try:
            while running_tasks:
                done, pending = await asyncio.wait(running_tasks, return_when=asyncio.FIRST_COMPLETED)
                running_tasks = set(pending)

                stop_requested = False
                fatal_error: Exception | None = None
                done_count = 0
                for done_task in done:
                    done_count += 1
                    try:
                        done_task.result()
                    except StopScrape:
                        if signal.stop or Flags.stop_requested:
                            stop_requested = True
                        elif fatal_error is None:
                            fatal_error = UnexpectedScrapeCancellation(
                                f"刮削任务异常停止：{done_task.get_name()}，但未检测到手动停止标识"
                            )
                    except asyncio.CancelledError:
                        if signal.stop or Flags.stop_requested:
                            stop_requested = True
                        elif fatal_error is None:
                            fatal_error = UnexpectedScrapeCancellation(
                                f"刮削任务被异常取消：{done_task.get_name()}，但未检测到手动停止标识"
                            )
                    except Exception as e:
                        if fatal_error is None:
                            fatal_error = e

                if stop_requested or fatal_error is not None:
                    for pending_task in running_tasks:
                        pending_task.cancel()
                    if running_tasks:
                        await asyncio.gather(*running_tasks, return_exceptions=True)
                    if fatal_error is not None:
                        raise fatal_error
                    return

                for _ in range(done_count):
                    _submit_next_task()
        except asyncio.CancelledError:
            for pending_task in running_tasks:
                pending_task.cancel()
            if running_tasks:
                await asyncio.gather(*running_tasks, return_exceptions=True)
            raise

    async def run(self, file_mode: FileMode, movie_list: list[Path] | None) -> None:
        # 结束事件必须由协程自身的 finally 发出: executor cancel 时 concurrent Future 会先变为
        # cancelled, 但协程可能仍在收尾, 过早释放运行态会允许下一轮并发启动。
        outcome = "completed"
        error: str | None = None
        try:
            await self._run(file_mode, movie_list)
            if Flags.scrape_interrupted:
                outcome = "interrupted"
        except asyncio.CancelledError:
            outcome = "interrupted"
            raise
        except Exception as e:
            outcome = "error"
            error = f"{type(e).__name__}: {e}"
            raise
        finally:
            try:
                await self.crawler_provider.close()
            finally:
                lifecycle.finish(outcome, error)  # type: ignore[arg-type]

    def _skip_session_failed(self, movie_list: list[Path]) -> list[Path]:
        """
        过滤掉本次运行中已经失败且文件未变化的项目.

        失败记录只保存在内存中(见 Flags.failed_session), 重启程序即清空;
        同一文件被替换(大小或修改时间变化)后会重新进入刮削队列.
        """
        if not manager.config.skip_failed_files or not Flags.failed_session:
            return movie_list

        kept = [path for path in movie_list if not Flags.is_failed_in_session(path)]
        skipped_count = len(movie_list) - len(kept)
        if skipped_count:
            signal.show_log_text(f" {ICON_SKIP} 跳过 {skipped_count} 个本次运行中已失败的文件（重启程序后重置）")
        return kept

    async def _run(self, file_mode: FileMode, movie_list: list[Path] | None) -> None:
        Flags.reset()
        if movie_list is None:
            movie_list = []
        Flags.scrape_start_time = time.time()  # 开始刮削时间
        Flags.file_mode = file_mode  # 刮削模式（工具单文件或主界面/日志点开始正常刮削）

        signal.show_scrape_info("🔎 正在刮削中...")

        signal.set_main_info()  # 清空主界面显示信息
        thread_number = manager.config.thread_number  # 线程数量
        thread_time = manager.config.thread_time  # 线程延时
        signal.label_result.emit(f" 刮削中：{0} 成功：{Flags.succ_count} 失败：{Flags.fail_count}")
        signal.logs_failed_settext.emit("\n\n\n")

        # 日志页面显示开始时间
        Flags.start_time = time.time()
        if file_mode == FileMode.Single:
            signal.show_log_text(f"{ICON_NOTE} 当前为单文件刮削模式")
        elif file_mode == FileMode.Again:
            signal.show_log_text(f"{ICON_NOTE} 开始重新刮削，共 {len(movie_list)} 个文件")
            n = 0
            for each_f, each_i in Flags.new_again_dic.items():
                n += 1
                if each_i[0]:
                    signal.show_log_text(f" {n}. {each_f}\n    番号: {each_i[0]}")
                else:
                    signal.show_log_text(f" {n}. {each_f}\n    链接: {each_i[1]}")

        # 获取设置的媒体目录、失败目录、成功目录
        path_settings = get_movie_path_setting()
        movie_path = path_settings.movie_path
        movie_paths = path_settings.movie_paths

        # 获取待刮削文件列表的相关信息
        if not movie_list:
            signal.show_log_text(f"{ICON_TIME} 开始时间: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime())}")
            movie_list = []
            scan_movie_paths = movie_paths if file_mode == FileMode.Default else [movie_path]
            for media_path in scan_movie_paths:
                current_paths = get_movie_path_setting(movie_path_override=media_path)
                scan_path = current_paths.movie_path
                scan_ignore_dirs = current_paths.ignore_dirs
                if manager.config.scrape_softlink_path:
                    await newtdisk_creat_symlink(
                        Switch.COPY_NETDISK_NFO in manager.config.switch_on,
                        current_paths.movie_path,
                        current_paths.softlink_path,
                    )
                    scan_path = current_paths.softlink_path
                movie_list.extend(await get_movie_list(file_mode, scan_path, scan_ignore_dirs))
            movie_list = self._skip_session_failed(movie_list)
        else:
            signal.show_log_text(f"{ICON_TIME} 开始时间: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime())}")
        Flags.remain_list = movie_list.copy()
        Flags.can_save_remain = True

        task_count = len(movie_list)
        Flags.total_count = task_count

        if task_count:
            Flags.count_claw += 1
            if manager.config.main_mode == 4:
                signal.show_log_text(f"{ICON_INFO} 读取模式，并发 {thread_number}，无延时")
            else:
                if task_count < thread_number:
                    thread_number = task_count
                signal.show_log_text(f"{ICON_INFO} 异步并发 {thread_number}，线程延时 {thread_time} 秒")
            if Switch.REST_SCRAPE in manager.config.switch_on and manager.config.main_mode != 4:
                signal.show_log_text(
                    f"{ICON_NOTE} 间歇刮削已启用：每 {manager.config.rest_count} 个文件休息 {Flags.rest_time_convert} 秒"
                )

            if task_count > thread_number * 1000:
                signal.show_log_text(
                    f" {ICON_WARN} 待刮削任务较多（{task_count}），已启用渐进式任务调度以降低内存峰值。"
                )

            Flags.next_start_time = time.time()

            # 异步并发（按并发数渐进投喂任务，避免大列表一次性创建海量协程）
            await self._run_tasks_with_limit(movie_list, task_count, thread_number)
            if Flags.scrape_done < task_count and not (signal.stop or Flags.stop_requested):
                message = f"刮削异常提前结束：已完成 {Flags.scrape_done}/{task_count}，剩余 {task_count - Flags.scrape_done} 个任务未执行"
                signal.show_log_text(f" {ICON_ERROR} {message}")
                raise UnexpectedScrapeCancellation(message)
            signal.label_result.emit(f" 刮削中：0 成功：{Flags.succ_count} 失败：{Flags.fail_count}")
            await save_success_list()  # 保存成功列表
            if signal.stop or Flags.stop_requested:
                # 标记手动中断, 供轮次结束回调区分正常完成与用户停止
                Flags.scrape_interrupted = True
                return

        for media_path in movie_paths:
            current_paths = (
                path_settings if media_path == movie_path else get_movie_path_setting(movie_path_override=media_path)
            )
            clean_path = current_paths.softlink_path if manager.config.scrape_softlink_path else media_path
            await _clean_empty_fodlers(clean_path, file_mode)
        end_time = time.time()
        used_seconds = max(0.0, end_time - Flags.start_time)
        signal.exec_set_processbar.emit(0)
        signal.set_label_file_path.emit(
            f"🎉 恭喜！全部刮削完成！共 {task_count} 个文件！用时 {format_duration(used_seconds)}"
        )
        # 汇总块统一由 render_summary 渲染: 完成与手动停止共用同一套字段, 不再各写一份
        signal.show_log_text(
            render_summary(
                "刮削完成",
                total=task_count,
                success=Flags.succ_count,
                failed=Flags.fail_count,
                start_ts=Flags.start_time,
                end_ts=end_time,
                failures=Flags.failed_list,
            )
        )
        signal.show_scrape_info(f"🎉 刮削完成 {task_count}/{task_count}")

        # auto run after scrape
        if EmbyAction.ACTOR_PHOTO_AUTO in manager.config.emby_on:
            await update_emby_actor_photo()
        if manager.config.actor_photo_kodi_auto:
            await creat_kodi_actors(True)

        signal.reset_buttons_status.emit()
        if len(Flags.again_dic):
            Flags.new_again_dic = Flags.again_dic.copy()
            new_movie_list = list(Flags.new_again_dic.keys())
            Flags.again_dic.clear()
            signal.change_buttons_status.emit()
            await self._run(FileMode.Again, new_movie_list)
            return
        # 目录监控开启时不自动退出: 监控需要软件保持驻留, 否则第一轮结束即退出
        if Switch.AUTO_EXIT in manager.config.switch_on and Switch.DIR_MONITOR not in manager.config.switch_on:
            signal.show_log_text(f"{ICON_NOTE} 已启用「刮削后自动退出软件」，5 秒后退出")
            for i in range(5, 0, -1):
                signal.show_log_text(f" {ICON_TIME} {i} 秒后自动退出…")
                await asyncio.sleep(1)
            await self.crawler_provider.close()
            signal.exec_exit_app.emit()

    async def process_one_file(self, task: tuple[Path, int, int]) -> None:
        # 获取顺序
        file_path, count, count_all = task
        Flags.counting_order += 1
        count = Flags.counting_order

        # 名字缩写
        show_name = file_path.name
        if len(show_name) > 40:
            show_name = show_name[:40] + "..."

        # 处理间歇任务
        while (
            manager.config.main_mode != 4
            and Switch.REST_SCRAPE in manager.config.switch_on
            and count - Flags.rest_now_begin_count > manager.config.rest_count
        ):
            self._check_stop(show_name)
            await asyncio.sleep(1)

        # 非第一个加延时
        Flags.scrape_starting += 1
        task_seq = Flags.scrape_starting
        count = task_seq
        # 里程碑日志的 [序号/总数] 前缀取自这里, 深层调用点也能拿到
        set_task_progress(task_seq, count_all)
        thread_time = manager.config.thread_time
        if count == 1 or thread_time == 0 or manager.config.main_mode == 4:
            Flags.next_start_time = time.time()
            thread_time = 0
        else:
            Flags.next_start_time += thread_time

        # 计算本线程开始剩余时间, 休眠并定时检查是否手动停止
        remain_time = int(Flags.next_start_time - time.time())
        if remain_time > 0:
            signal.show_log_text(
                f" ⏱ {get_current_time()}（{remain_time}）秒后开始刮削：{count}/{count_all} {show_name}"
            )
            for i in range(remain_time):
                self._check_stop(show_name)
                await asyncio.sleep(1)

        Flags.scrape_started += 1

        start_time = time.time()
        file_mode = Flags.file_mode

        # 获取文件基础信息
        file_info = await get_file_info_v2(file_path)
        number = file_info.number
        origin_number = number
        # 标记番号上下文: 本任务后续的业务日志与网络请求日志都会带上这个来源
        set_log_number(number)
        # 番号到手后才输出「开始」里程碑: 前缀里要有番号, 用户才能追踪到具体任务
        signal.show_milestone(ICON_INFO, STAGE_START)
        folder_old_path = file_info.folder_path
        file_show_name = file_info.file_show_name
        file_show_path = file_info.file_show_path

        # 显示刮削信息
        progress_value = Flags.scrape_started / count_all * 100
        progress_percentage = f"{progress_value:.2f}%"
        signal.exec_set_processbar.emit(int(progress_value))
        signal.set_label_file_path.emit(
            f"正在刮削： {Flags.scrape_started}/{count_all} {progress_percentage} \n {file_show_path}"
        )
        signal.label_result.emit(
            f" 刮削中：{Flags.scrape_started - Flags.succ_count - Flags.fail_count} 成功：{Flags.succ_count} 失败：{Flags.fail_count}"
        )
        # 详情块块头: 写番号而不是 50 个箭头, 块被其他任务的实时行隔开时仍能认出归属
        LogBuffer.log().write("\n" + block_title(number, task_seq, count_all))
        LogBuffer.log().write("\n 📁 文件: " + str(file_info.file_path))
        LogBuffer.log().write("\n 🔢 番号: " + number)

        # 如果指定了单一网站，进行提示
        website_single = manager.config.website_single
        if manager.config.scrape_like == "single" and file_mode != FileMode.Single and manager.config.main_mode != 4:
            LogBuffer.log().write(f"\n ℹ️ 已指定单一站点「{website_single}」，部分影片可能没有结果")

        # 获取刮削数据
        json_data = None
        other = None
        try:
            json_data, other = await self._process_one_file(file_info, file_mode)
            if json_data and other:
                if manager.config.main_mode == 4:
                    number = json_data.number  # 读取模式且存在nfo时，可能会导致movie_number改变，需要更新
                    set_log_number(number)
                Flags.json_data_dic.update({number: ScrapeResult(file_info, json_data, other)})
                for status_number in (origin_number, number):
                    if status_number in Flags.json_get_status and Flags.json_get_status[status_number] is None:
                        Flags.json_get_status[status_number] = True
            elif origin_number in Flags.json_get_status and Flags.json_get_status[origin_number] is None:
                Flags.json_get_status[origin_number] = False
        except Exception as e:
            if origin_number in Flags.json_get_status and Flags.json_get_status[origin_number] is None:
                Flags.json_get_status[origin_number] = False
            self._check_stop(show_name)
            signal.show_traceback_log(traceback.format_exc())
            LogBuffer.error().write("刮削文件出错: " + str(e))
            LogBuffer.log().write("\n" + traceback.format_exc())

        # 显示刮削数据
        try:
            show_data = ShowData.empty()
            show_data.file_info = file_info
            if json_data and other:
                show_data.data = json_data
                show_data.other = other
                Flags.succ_count += 1
                show_data.show_name = (
                    str(Flags.count_claw)
                    + "-"
                    + str(Flags.succ_count)
                    + "."
                    + file_show_name.replace(number, file_info.number)
                    + ("-" if file_info.definition else "")
                    + file_info.definition
                )
                signal.show_list_name("succ", show_data, number)
            else:
                Flags.fail_count += 1
                show_data.show_name = (
                    str(Flags.count_claw)
                    + "-"
                    + str(Flags.fail_count)
                    + "."
                    + file_show_name.replace(number, file_info.number)
                    + ("-" if file_info.definition else "")
                    + file_info.definition
                )
                # 先取出错误信息: 移动失败文件时会把它里面的路径改写为 failed 目录
                error_info = LogBuffer.error().get()
                failed_folder = get_movie_path_setting(file_path).failed_folder
                fail_file_path = await move_file_to_failed_folder(failed_folder, file_path, folder_old_path)
                # 文件已移动到 failed 目录, 同步回写路径, 否则列表项会一直指向已不存在的旧路径,
                # 导致后续播放/重新刮削/删除都提示「没有目标文件」
                if fail_file_path != file_path:
                    file_info.file_path = fail_file_path
                    file_info.folder_path = fail_file_path.parent
                    LogBuffer.log().write(f"\n ⚠️ 失败文件路径已同步: {fail_file_path}")
                # 移动成功时 LogBuffer 中的错误信息已替换为 failed 目录下的新路径, 优先展示它
                display_error = LogBuffer.error().get() or error_info

                signal.show_list_name("fail", show_data, number)
                if display_error:
                    LogBuffer.log().write(f"\n    失败原因: {display_error}")
                    if "WinError 5" in display_error:
                        LogBuffer.log().write(
                            "\n ℹ️ 该问题为权限问题：请尝试以管理员身份运行，同时关闭其他正在运行的Python脚本！"
                        )
                Flags.failed_list.append((fail_file_path, display_error))
                Flags.record_failed_file(fail_file_path)
                await self._failed_file_info_show(str(Flags.fail_count), fail_file_path, display_error)
                signal.view_failed_list_settext.emit(f"失败 {Flags.fail_count}")
        except Exception as e:
            self._check_stop(show_name)
            signal.show_traceback_log(traceback.format_exc())
            signal.show_log_text(f" {ICON_ERROR} 处理刮削数据失败: {brief(e)}")

        # 显示刮削结果
        try:
            Flags.scrape_done += 1
            count = Flags.scrape_done
            progress_value = count / count_all * 100
            progress_percentage = f"{progress_value:.2f}%"
            used_time = get_used_time(start_time)
            fail_reason = LogBuffer.error().get()

            # 详情块: 块头带番号, 整块一次写入 (LogHub.write 在锁内追加, 不会被别的任务插进中间)。
            # 降为 DEBUG 只影响「没有图标」的行, 块内的 ❌ 失败行仍然是 ERROR。
            detail_head = block_title(number, task_seq, count_all)
            detail_tail = block_footer(number)
            if manager.config.show_web_log:
                body = detail_head + LogBuffer.log().get()
            elif fail_reason:
                body = f"{detail_head}\n    失败原因: {fail_reason}"
            else:
                body = detail_head
            signal.show_log_text(f"{body}\n{detail_tail}", default_level=LEVEL_DEBUG)

            # 完成/失败里程碑: 每个任务一行, 与「开始」呼应, 并发时靠这行看整体推进
            if fail_reason:
                signal.show_milestone(ICON_ERROR, STAGE_FAIL, f"{seconds(used_time)} · {brief(fail_reason)}")
            else:
                signal.show_milestone(ICON_SUCCESS, STAGE_DONE, seconds(used_time))

            remain_count = Flags.scrape_started - count
            if Flags.scrape_started == count_all:
                signal.show_log_text(f" {ICON_INFO} 仍在刮削的线程: {remain_count}")
            signal.label_result.emit(f" 刮削中：{remain_count} 成功：{Flags.succ_count} 失败：{Flags.fail_count}")
            signal.show_scrape_info(f"🔎 已刮削 {count}/{count_all}")
        except Exception as e:
            self._check_stop(show_name)
            signal.show_traceback_log(traceback.format_exc())
            signal.show_log_text(f" {ICON_ERROR} 显示刮削结果失败: {brief(e)}")

        # 更新剩余任务
        try:
            try:
                Flags.remain_list.remove(file_path)
                Flags.can_save_remain = True
            except Exception as e1:
                signal.show_log_text(
                    f" {ICON_ERROR} 从剩余任务移除失败: {file_path}\n {brief(e1)}\n {traceback.format_exc()}"
                )
        except Exception as e:
            self._check_stop(show_name)
            signal.show_traceback_log(traceback.format_exc())
            signal.show_log_text(f" {ICON_ERROR} 更新剩余任务失败: {brief(e)}")

        # 处理间歇刮削
        try:
            if manager.config.main_mode != 4 and Switch.REST_SCRAPE in manager.config.switch_on:
                time_note = f" {ICON_TIME} 已累计刮削 {count}/{count_all}，本轮已连续 {count - Flags.rest_now_begin_count}/{manager.config.rest_count}"
                signal.show_log_text(time_note)
                if count - Flags.rest_now_begin_count >= manager.config.rest_count:
                    if Flags.scrape_starting > count:
                        time_note = (
                            f" {ICON_TIME} 还有 {Flags.scrape_starting - count} 个任务在跑，等它们结束再进入休息"
                        )
                        signal.show_log_text(time_note)
                        await Flags.sleep_end.wait()  # 等待休眠结束
                    elif Flags.sleep_end.is_set() and count < count_all:
                        Flags.sleep_end.clear()  # 开始休眠
                        Flags.rest_next_begin_time = time.time()  # 下一轮倒计时开始时间
                        time_note = f" {ICON_TIME} 休息 {Flags.rest_time_convert} 秒，{get_real_time(Flags.rest_next_begin_time + Flags.rest_time_convert)} 继续，剩余 {count_all - count} 个任务"
                        signal.show_log_text(time_note)
                        while (
                            Switch.REST_SCRAPE in manager.config.switch_on
                            and time.time() - Flags.rest_next_begin_time < Flags.rest_time_convert
                        ):
                            if Flags.scrape_starting > count:  # 如果突然调大了文件数量，这时跳出休眠
                                break
                            await asyncio.sleep(1)
                        Flags.rest_now_begin_count = count
                        Flags.sleep_end.set()  # 休眠结束，下一轮开始
                        Flags.next_start_time = time.time() - manager.config.thread_time
                    else:
                        await Flags.sleep_end.wait()
        except Exception as e:
            self._check_stop(show_name)
            signal.show_traceback_log(traceback.format_exc())
            signal.show_log_text(f" {ICON_ERROR} 处理间歇刮削失败: {brief(e)}")

        LogBuffer.clear_thread()
        set_log_number("")
        # 清掉任务上下文: 同一个 Task 若被复用, 下一条全局日志不该带上上一个任务的序号
        set_task_progress(0, 0)

    async def _process_one_file(
        self, file_info: FileInfo, file_mode: FileMode
    ) -> tuple[CrawlersResult | None, OtherInfo | None]:
        media_context = MediaResourceContext()
        try:
            return await self._process_one_file_with_context(file_info, file_mode, media_context)
        finally:
            media_context.close()

    async def _process_one_file_with_context(
        self,
        file_info: FileInfo,
        file_mode: FileMode,
        media_context: MediaResourceContext,
    ) -> tuple[CrawlersResult | None, OtherInfo | None]:
        # 处理单个文件刮削
        # 初始化所需变量
        start_time = time.time()
        read_mode = manager.config.read_mode
        file_escape_size = float(manager.config.file_size)
        file_path = file_info.file_path

        # 获取文件信息
        movie_number = file_info.number
        folder_old_path = file_info.folder_path
        file_name = file_info.file_name
        file_ex = file_info.file_ex
        sub_list = file_info.sub_list

        # 获取设置的媒体目录、失败目录、成功目录
        paths = get_movie_path_setting(file_path)
        success_folder = paths.success_folder
        movie_path = paths.movie_path

        # 检查文件大小
        result = await check_file(file_path, file_escape_size)
        if not result:
            # res.outline = split_path(file_path)[1]
            # res.tag = file_path
            return None, None

        is_nfo_existed = False
        res = CrawlersResult.empty()  # todo 保证所有路径上均有 res 值
        file_classification = None
        # 标记本次是否真的发起了刮削，用于判断剧照是否可以跨来源回退
        crawled_now = False
        # 读取模式
        file_can_download = True
        if manager.config.main_mode == 4:
            nfo_data, info = await get_nfo_data(file_path, movie_number)
            if nfo_data:  # 有nfo
                is_nfo_existed = True
                res = nfo_data
                movie_number = nfo_data.number
                file_classification = classify_existing_scrape_result(file_info.crawl_task(), res, manager.config)
                if "has_nfo_update" not in read_mode:  # 不更新并返回
                    show_result(res, start_time)
                    show_movie_info(file_info, nfo_data)
                    LogBuffer.log().write(f"\n  影片 {file_path}")
                    await save_success_list(file_path, file_path)  # 保存成功列表
                    return nfo_data, info

                # 读取模式要不要下载图片等文件
                if "read_download_again" not in read_mode:
                    file_can_download = False
            else:
                if "no_nfo_scrape" not in read_mode:  # 无 nfo 且未勾选 「无nfo时，刮削并执行更新模式」
                    return None, None

        # 判断是否write_nfo
        update_nfo = True
        # 不写nfo的情况：
        if manager.config.main_mode == 2 and Switch.SORT_DEL in manager.config.switch_on:
            # 2模式勾选“删除本地已下载的nfo文件”（暂无效，会直接return）
            update_nfo = False
        elif manager.config.main_mode in [1, 2, 3] or (
            manager.config.main_mode == 4 and not is_nfo_existed and ReadMode.NO_NFO_SCRAPE in read_mode
        ):
            # 1、2、3模式，或4模式启用了“本地之前刮削失败和没有nfo的文件重新刮削”（变量命名有点问题，存在"no_nfo_scrape"意思其实是要刮削）
            # 且
            if DownloadableFile.NFO not in manager.config.download_files:
                # [下载]处不勾选下载nfo时
                update_nfo = False
            if KeepableFile.NFO in manager.config.keep_files and is_nfo_existed:
                # [下载]处勾选保留nfo且nfo存在时
                update_nfo = False
        elif manager.config.main_mode == 4:
            # 4（读取）模式默认不写nfo
            update_nfo = False
            # 除非
            if is_nfo_existed and ReadMode.HAS_NFO_UPDATE in read_mode and ReadMode.READ_UPDATE_NFO in read_mode:
                # 启用"允许(使用本地 nfo)更新 nfo 文件"时
                update_nfo = True

        # 刮削json_data
        # 获取已刮削的json_data
        if file_classification is None:
            file_classification = classify_scrape_task(file_info.crawl_task(), manager.config)
        enable_shared_json = "." not in movie_number and file_classification.scraping_type != FixedScrapingType.GUOCHAN
        if enable_shared_json:
            if movie_number not in Flags.json_get_status:
                # 第一次遇到该番号，标记为“正在刮削”
                Flags.json_get_set.add(movie_number)
                Flags.json_get_status[movie_number] = None
                LogBuffer.log().write(f"\n ⚠️ [Same Number] 首次刮削，开始共享番号数据：{movie_number}")
            else:
                # 同番号任务等待首个任务完成；若首个任务失败，直接结束等待，避免线程卡死
                LogBuffer.log().write(f"\n ⚠️ [Same Number] 等待同番号任务完成：{movie_number}")
                while Flags.json_get_status.get(movie_number) is None:
                    await asyncio.sleep(1)
                if Flags.json_get_status.get(movie_number) is False:
                    LogBuffer.error().write(f"同番号任务失败，取消等待：{movie_number}")
                    return None, None

        pre_data = Flags.json_data_dic.get(movie_number)
        # 已存在该番号数据时直接使用该数据
        if pre_data and enable_shared_json:
            pre_res = pre_data.data
            res = update(pre_res, file_info)

            tags = pre_res.tag.split(",")
            tags = [
                tag
                for tag in tags
                if tag
                not in (  # 移除与具体文件相关的 tag; 分辨率相关 tag 在 add_definition_tag 中会移除; codec tag 无法穷举, 移除常见类型
                    # todo 所有文件相关的 tag 推迟到 write_nfo 时从 file_info 生成, json_data_dic 只存储通用的 tag
                    # "中文字幕",
                    # "无码流出",
                    # "無碼流出",
                    # "无码破解",
                    # "無碼破解",
                    # "无码",
                    # "無碼",
                    # "有码",
                    # "有碼",
                    "国产",
                    "國產",
                    "里番",
                    "裏番",
                    "动漫",
                    "動漫",
                    "H264",
                    "HEVC",
                    "MPEG4",
                    "VP8",
                    "VP9",
                )
            ]
            tags.append(file_info.mosaic)
            if file_info.has_sub:
                tags.append("中文字幕")
            res.tag = ",".join(tags)

        elif not is_nfo_existed:
            # ========================= call crawlers =========================
            # res = await crawl(file_info.crawl_task(), file_mode)

            crawl_task = file_info.crawl_task()
            crawl_task.media_context = media_context
            scraper = FileScraper(manager.config, self.crawler_provider)
            res = await scraper.run(crawl_task, file_mode)
            if res is None:
                return None, None
            crawled_now = True
            # 处理 FileInfo 和 CrawlersResult 的共同字段, 即 number/mosaic/letters
            # todo 理想情况, crawl 后应该以 res 为准, 后续不应再访问 file_info 的相关字段
            # todo 注意, 实际上目前各 crawler 返回的 mosaic 和 number 字段并未被使用
            # 1. number 在 crawl 中被更新, 当前只可能取 file_info.number/short_number/appoint_number
            # 2. letters 在 crawl 过程不会变化, 直接取 file_info 的值
            res.letters = file_info.letters
            # 3. res.mosaic 在 crawl 中被更新, 实际上完全是由 file_info 的某些字段决定的, 和初始化 file_info.mosaic 的逻辑存在重复
            file_info.mosaic = res.mosaic

        # 显示json_data结果或日志
        LogBuffer.log().write("\n\n 🌐 抓取")
        show_result(res, start_time)
        signal.show_milestone(ICON_SUCCESS, STAGE_CRAWL, seconds(get_used_time(start_time)))

        # 映射或翻译
        # 当不存在已刮削数据，或者读取模式允许更新nfo时才进行映射翻译
        if not pre_data and update_nfo:
            LogBuffer.log().write("\n\n 🈶 翻译")
            deal_some_field(res)  # 处理字段
            replace_special_word(res)  # 替换特殊字符
            await translate_title_outline(res, file_info.cd_part, movie_number)  # 翻译json_data（标题/介绍）
            deal_some_field(res)  # 再处理一遍字段，翻译后可能出现要去除的内容
            await translate_actor(res)  # 映射输出演员名/信息
            translate_info(res, file_info.has_sub, file_info.destroyed)  # 映射输出标签等信息
            replace_word(res)
            signal.show_milestone(ICON_SUCCESS, STAGE_TRANSLATE)

        # 更新视频分辨率
        definition, codec = await get_video_size(file_path, file_info.number)
        file_info.definition, file_info.codec = definition, codec
        add_definition_tag(res, definition, codec)

        # 显示json_data内容
        LogBuffer.log().write("\n\n 📋 字段值")
        show_movie_info(file_info, res)

        # 生成输出文件夹和输出文件的路径
        (
            folder_new_path,
            file_new_path,
            nfo_new_path,
            poster_new_path_with_filename,
            thumb_new_path_with_filename,
            fanart_new_path_with_filename,
            naming_rule,
            poster_final_path,
            thumb_final_path,
            fanart_final_path,
        ) = get_output_name(file_info, res, success_folder, file_ex)

        # 判断输出文件的路径是否重复
        if manager.config.soft_link == 0:
            done_file_new_path_list = Flags.file_new_path_dic.get(file_new_path)
            if not done_file_new_path_list:  # 如果字典中不存在同名的情况，存入列表，继续刮削
                Flags.file_new_path_dic[file_new_path] = [file_path]
            else:
                done_file_new_path_list.append(file_path)  # 已存在时，添加到列表，停止刮削
                done_file_new_path_list.sort(reverse=True)
                LogBuffer.error().write(
                    "存在重复文件（指刮削后的文件路径相同！），请检查:\n    🍁 "
                    + "\n    🍁 ".join(str(path) for path in done_file_new_path_list)
                )
                res.outline = split_path(str(file_path))[1]
                res.tag = str(file_path)
                return None, None

        # 判断输出文件夹和文件是否已存在，如无则创建输出文件夹
        other = OtherInfo.empty()
        if not await creat_folder(
            other,
            res,
            folder_new_path,
            file_path,
            file_new_path,
            thumb_new_path_with_filename,
            poster_new_path_with_filename,
        ):
            return None, None

        # 初始化图片已下载地址的字典
        if not Flags.file_done_dic.get(res.number):
            Flags.file_done_dic[res.number] = FileDoneDict(
                poster=None,
                thumb=None,
                fanart=None,
                trailer=None,
                local_poster=None,
                local_thumb=None,
                local_fanart=None,
                local_trailer=None,
            )

        # 视频模式（原来叫整理模式）
        # 视频模式（仅根据刮削数据把电影命名为番号并分类到对应目录名称的文件夹下）
        if manager.config.main_mode == 2:
            # 移动文件
            if await move_movie(other, file_info, file_path, file_new_path):
                if Switch.SORT_DEL in manager.config.switch_on:
                    await deal_old_files(
                        res.number,
                        other,
                        folder_old_path,
                        folder_new_path,
                        file_path,
                        # file_new_path,
                        thumb_new_path_with_filename,
                        poster_new_path_with_filename,
                        fanart_new_path_with_filename,
                        nfo_new_path,
                        # file_ex,
                        poster_final_path,
                        thumb_final_path,
                        fanart_final_path,
                    )  # 清理旧的thumb、poster、fanart、nfo
                await save_success_list(file_path, file_new_path)  # 保存成功列表
                return res, other
            else:
                # 返回MDCx1_1main, 继续处理下一个文件
                return None, None

        # 清理旧的thumb、poster、fanart、extrafanart、nfo
        pic_final_catched, single_folder_catched = await deal_old_files(
            res.number,
            other,
            folder_old_path,
            folder_new_path,
            file_path,
            # file_new_path,
            thumb_new_path_with_filename,
            poster_new_path_with_filename,
            fanart_new_path_with_filename,
            nfo_new_path,
            # file_ex,
            poster_final_path,
            thumb_final_path,
            fanart_final_path,
        )

        # 如果 final_pic_path 没处理过，这时才需要下载和加水印
        if pic_final_catched and file_can_download:
            LogBuffer.log().write("\n\n 🖼 图片")
            # 下载thumb
            if not await thumb_download(
                res, other, file_info.cd_part, folder_new_path, thumb_final_path, media_context
            ):
                return None, None

            # 下载艺术图
            await fanart_download(res.number, other, file_info.cd_part, fanart_final_path)

            # 下载poster
            if not await poster_download(
                res, other, file_info.cd_part, folder_new_path, poster_final_path, media_context
            ):
                return None, None

            # 清理冗余图片
            await pic_some_deal(res.number, thumb_final_path, fanart_final_path)

            # 低分辨率图片超分: 必须放在加水印之前, 否则水印图标会被一起放大变糊
            # fanart 恒为 thumb 的副本, 不在超分目标里, 避免同一张图被处理两次
            await upscale_images(
                [
                    (other.poster_path, UpscaleTarget.POSTER),
                    (other.thumb_path, UpscaleTarget.THUMB),
                ],
                LogBuffer.log().write,
            )

            # 加水印
            await add_mark(other, file_info, res.mosaic)

            # 下载剧照和剧照副本
            if single_folder_catched:
                fallback_groups = None
                # 只有本次确实按字段优先刮削时才允许跨来源回退，避免速度优先/指定网站模式跨站取图
                if crawled_now and manager.config.scrape_like == "info":
                    fallback_groups = self._extrafanart_fallback_groups(file_info, file_classification, res)
                await extrafanart_download(
                    res.extrafanart,
                    res.extrafanart_from,
                    folder_new_path,
                    candidate_groups=res.extrafanart_list,
                    fallback_groups=fallback_groups,
                )
                await extrafanart_copy2(folder_new_path)
                await extrafanart_extras_copy(folder_new_path)

        # 图片阶段结束: 放在 trailer 之前, 让用户能区分「图下完了」和「视频处理中」
        if pic_final_catched and file_can_download:
            signal.show_milestone(ICON_SUCCESS, STAGE_IMAGE)

        if file_can_download:
            # trailer 有带文件名、不带文件名两种命名方式，不能依赖图片处理权。
            await trailer_download(res, folder_new_path, folder_old_path, naming_rule)
            if single_folder_catched:
                await copy_trailer_to_theme_videos(folder_new_path, naming_rule)

        # 生成nfo文件
        LogBuffer.log().write("\n\n 📄 NFO")
        await write_nfo(file_info, res, nfo_new_path, folder_new_path, update_nfo)
        if update_nfo:
            signal.show_milestone(ICON_SUCCESS, STAGE_NFO)

        # 移动字幕、种子、bif、trailer、其他文件
        LogBuffer.log().write("\n\n 📦 整理")
        if file_info.has_sub:
            await move_sub(folder_old_path, folder_new_path, file_name, sub_list, naming_rule)
        await move_torrent(folder_old_path, folder_new_path, file_name, movie_number, naming_rule)
        await move_bif(folder_old_path, folder_new_path, file_name, naming_rule)
        # self.move_trailer_video(folder_old_path, folder_new_path, file_name, naming_rule)
        await move_other_file(res.number, folder_old_path, folder_new_path, file_name, naming_rule)

        # 移动文件
        if not await move_movie(other, file_info, file_path, file_new_path):
            return None, None
        signal.show_milestone(ICON_SUCCESS, STAGE_MOVE)
        await save_success_list(file_path, file_new_path)  # 保存成功列表

        # 创建软链接及复制文件
        if manager.config.auto_link:
            if manager.config.success_file_move:
                # 此时 folder_new_path 在 success_folder 目录下
                target_dir = Path(manager.config.localdisk_path) / folder_new_path.relative_to(
                    success_folder, walk_up=True
                )
            else:
                # 此时 folder_new_path == folder_old_path 且在 movie_path 目录下
                target_dir = Path(manager.config.localdisk_path) / folder_old_path.relative_to(movie_path, walk_up=True)
            copy = Switch.COPY_NETDISK_NFO in manager.config.switch_on
            await newtdisk_creat_symlink(copy, folder_new_path, target_dir)

        # json添加封面缩略图路径
        other.poster_path = poster_final_path
        other.thumb_path = thumb_final_path
        other.fanart_path = fanart_final_path
        if not await aiofiles.os.path.exists(thumb_final_path) and await aiofiles.os.path.exists(fanart_final_path):
            other.thumb_path = fanart_final_path

        return res, other

    def _extrafanart_fallback_groups(
        self,
        file_info: FileInfo,
        classification: ScrapeClassification | None,
        res: CrawlersResult,
    ) -> AsyncIterator[tuple[str, list[str]]] | None:
        """
        构造剧照回退来源生成器：只补爬已设置但本次尚未请求过的站点。

        生成器在被迭代时才发起请求，因此剧照下载成功时不会产生任何额外请求。
        """
        if classification is None:
            return None
        consulted_sources = {source for source, _ in res.extrafanart_list}
        if res.extrafanart_from:
            consulted_sources.add(res.extrafanart_from)
        scraper = FileScraper(manager.config, self.crawler_provider)
        return scraper.iter_extra_fanart_candidates(file_info.crawl_task(), classification, consulted_sources)

    def _check_stop(self, show_name: str) -> None:
        if signal.stop or Flags.stop_requested:
            Flags.now_kill += 1
            signal.show_log_text(
                f" {ICON_INFO} {get_current_time()} 已停止刮削: {Flags.now_kill}/{Flags.total_kills} {show_name}"
            )
            signal.set_label_file_path.emit(
                f"⛔️ 正在停止刮削...\n   正在停止已在运行的任务线程（{Flags.now_kill}/{Flags.total_kills}）..."
            )
            raise StopScrape("手动停止刮削")

    async def _failed_file_info_show(self, count: str, p: Path, error_info: str) -> None:
        info_str = f"{'🔴 ' + count + '.':<3} {p} \n    所在目录: {p.parent} \n    失败原因: {error_info} \n"
        if await aiofiles.os.path.islink(p):
            info_str = f"{'🔴 ' + count + '.':<3} {p} \n    指向文件: {p.resolve()} \n    失败原因: {error_info} \n"
        signal.logs_failed_show.emit(info_str)


def start_new_scrape(file_mode: FileMode, movie_list: list[Path] | None = None, *, source: str = "manual") -> bool:
    """启动一轮刮削。

    返回是否成功进入执行; 已有一轮在运行（手动/定时/监控/启动自动刮削）时拒绝并返回 False,
    防止并发轮次互相覆盖全局 Flags 与信号状态。
    """
    if not lifecycle.begin(file_mode, movie_list, source):
        return False
    Flags.stop_requested = False
    Flags.scrape_interrupted = False
    signal.stop = False
    signal.change_buttons_status.emit()
    signal.exec_set_processbar.emit(0)
    try:
        Flags.start_time = time.time()
        with manager.acquire_computed() as computed:
            crawler_provider = CrawlerProvider(
                manager.config, computed.async_client, config_getter=lambda: manager.config
            )
        scraper = Scraper(crawler_provider)
        # 入口事件用于兜底: 协程在真正开始执行前就被取消时, Scraper.run 的 finally 不会执行
        entry_started = threading.Event()

        async def _run_scraper() -> None:
            entry_started.set()
            await scraper.run(file_mode, movie_list)

        future = executor.submit(_run_scraper())

        def _on_start_future_done(fut) -> None:
            # 协程从未启动就被取消(启动瞬间点停止): run() 的 finally 不会执行, 这里兜底释放运行态
            if fut.cancelled() and not entry_started.is_set():
                lifecycle.finish("interrupted")

        future.add_done_callback(_on_start_future_done)
        return True
    except Exception as e:
        signal.show_traceback_log(traceback.format_exc())
        # 启动失败必须恢复按钮与运行态, 否则后续所有刮削都会被互斥门拒绝
        lifecycle.finish("error", f"{type(e).__name__}: {e}")
        signal.reset_buttons_status.emit()
        return False


def get_remain_list() -> bool:
    """This function is intended to be sync."""
    remain_list_path = resources.u("remain.txt")
    if not remain_list_path.is_file():
        return False
    with open(remain_list_path, encoding="utf-8", errors="ignore") as f:
        remains = [p for path in f if (line := path.strip()) and (p := Path(line)).suffix]
    Flags.remain_list = remains
    if not len(Flags.remain_list) or Switch.REMAIN_TASK not in manager.config.switch_on:
        return False
    box = QMessageBox(QMessageBox.Icon.Information, "继续刮削", "上次刮削未完成，是否继续刮削剩余任务？")
    box.setStandardButtons(
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No | QMessageBox.StandardButton.Cancel
    )
    box.button(QMessageBox.StandardButton.Yes).setText("继续刮削剩余任务")
    box.button(QMessageBox.StandardButton.No).setText("从头刮削")
    box.button(QMessageBox.StandardButton.Cancel).setText("取消")
    box.setDefaultButton(QMessageBox.StandardButton.No)
    reply = box.exec()
    if reply == QMessageBox.StandardButton.Yes:
        signal.show_log_text(f"{ICON_NOTE} 用户选择继续刮削剩余任务")
    elif reply == QMessageBox.StandardButton.No:
        signal.show_log_text(f"{ICON_NOTE} 用户选择从头刮削")
        return False  # 从头刮削
    else:
        signal.show_log_text(f"{ICON_NOTE} 已取消本次刮削启动")
        return True  # 不刮削（包括点取消、ESC、右上角关闭）

    movie_paths = parse_media_paths()

    p = Flags.remain_list[0]
    if not is_any_descendant(p, *movie_paths):
        box = QMessageBox(
            QMessageBox.Icon.Warning,
            "提醒",
            f"很重要！！请注意：\n当前待刮削目录：{';'.join(str(path) for path in movie_paths)}\n剩余任务文件路径：{p.resolve()}\n"
            "文件不在当前待刮削目录中, 可能是使用其他配置扫描的！\n"
            "请确认成功输出目录和失败目录是否正确！如果配置不正确，继续刮削可能会导致文件被移动到新配置的输出位置！\n是否继续刮削？",
        )
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.button(QMessageBox.StandardButton.Yes).setText("继续")
        box.button(QMessageBox.StandardButton.No).setText("取消")
        box.setDefaultButton(QMessageBox.StandardButton.No)
        reply = box.exec()
        if reply == QMessageBox.StandardButton.No:
            return True
    signal.show_log_text(f"{ICON_NOTE} 继续刮削未完成任务，剩余 {len(Flags.remain_list)} 个文件")
    start_new_scrape(FileMode.Default, Flags.remain_list)
    return True


def again_search() -> None:
    Flags.new_again_dic = Flags.again_dic.copy()
    new_movie_list = list(Flags.new_again_dic.keys())
    Flags.again_dic.clear()
    start_new_scrape(FileMode.Again, new_movie_list)


async def move_sub(
    folder_old_path: Path,
    folder_new_path: Path,
    file_name: str,
    sub_list: list[str],
    naming_rule: str,
) -> None:
    copy_flag = False

    # 更新模式 或 读取模式
    if manager.config.main_mode > 2:
        if manager.config.update_mode == "c" and not manager.config.success_file_rename:
            return

    # 软硬链接开时，复制字幕（EMBY 显示字幕）
    elif manager.config.soft_link > 0:
        copy_flag = True

    # 成功移动关、成功重命名关时，返回
    elif not manager.config.success_file_move and not manager.config.success_file_rename:
        return

    for sub in sub_list:
        sub_old_path = str(folder_old_path / (file_name + sub))
        sub_new_path = str(folder_new_path / (naming_rule + sub))
        sub_new_path_chs = str(folder_new_path / (naming_rule + ".chs" + sub))
        if manager.config.subtitle_add_chs and ".chs" not in sub:
            sub_new_path = sub_new_path_chs
        if await aiofiles.os.path.exists(sub_old_path) and not await aiofiles.os.path.exists(sub_new_path):
            if copy_flag:
                if not await copy_file_async(sub_old_path, sub_new_path):
                    LogBuffer.log().write("\n ❌ 字幕复制失败")
                    return
            elif not await move_file_async(sub_old_path, sub_new_path):
                LogBuffer.log().write("\n ❌ 字幕移动失败")
                return
        LogBuffer.log().write("\n ✅ 字幕已处理")
