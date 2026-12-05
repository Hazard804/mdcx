import os
import sys
import traceback
from pathlib import Path

import zhconv
from lxml import etree
from PyQt6.QtGui import QFontDatabase

from ..consts import IS_PYINSTALLER, MAIN_PATH
from ..manual import ManualConfig
from ..signals import signal
from ..utils import singleton
from ..utils.file import copy_file_sync
from .manager import manager


@singleton
class Resources:
    def __init__(self):
        # 获取内置资源路径和用户数据路径
        self._resources_base = MAIN_PATH / "resources"
        if IS_PYINSTALLER:
            # 获取 pyinstaller 打包程序运行时解压资源的临时目录
            try:
                self._resources_base = Path(sys._MEIPASS) / "resources"  # type: ignore
            except Exception:
                signal.show_traceback_log(traceback.format_exc())
        self._userdata_base = manager.data_folder / "userdata"
        self._userdata_base.mkdir(parents=True, exist_ok=True)  # 确保用户数据目录存在

        # 获取资源路径
        self.actor_map_backup_path = self.r("mapping_table/mapping_actor.xml")  # 内置演员映射表的文件路径
        self.info_map_backup_path = self.r("mapping_table/mapping_info.xml")  # 内置信息映射表的文件路径

        self.icon_ico = self.qtr("Img/MDCx.ico")  # 任务栏图标
        self.right_menu = self.qtr("Img/menu.svg")  # 主界面菜单按钮
        self.play_icon = self.qtr("Img/play.svg")  # 主界面播放按钮
        self.open_folder_icon = self.qtr("Img/folder.svg")  # 主界面打开文件夹按钮
        self.open_nfo_icon = self.qtr("Img/nfo.svg")  # 主界面打开nfo按钮
        self.input_number_icon = self.qtr("Img/number.svg")  # 主界面输入番号按钮
        self.input_website_icon = self.qtr("Img/website.svg")  # 主界面输入网址按钮
        self.del_file_icon = self.qtr("Img/delfile.svg")  # 主界面删除文件按钮
        self.del_folder_icon = self.qtr("Img/delfolder.svg")  # 主界面删除文件夹按钮
        self.start_icon = self.qtr("Img/start.svg")  # 主界面开始按钮
        self.stop_icon = self.qtr("Img/stop.svg")  # 主界面开始按钮
        self.show_logs_icon = self.qtr("Img/show.svg")  # 日志界面显示日志按钮
        self.hide_logs_icon = self.qtr("Img/hide.svg")  # 日志界面隐藏日志按钮
        self.hide_boss_icon = self.qtr("Img/hide_boss.svg")  # 隐藏界面按钮
        self.save_failed_list_icon = self.qtr("Img/save.svg")  # 保存失败列表按钮
        self.clear_tree_icon = self.qtr("Img/clear.svg")  # 主界面清空结果列表按钮
        self.home_icon = self.qtr("Img/home.svg")
        self.log_icon = self.qtr("Img/log.svg")
        self.tool_icon = self.qtr("Img/tool.svg")
        self.setting_icon = self.qtr("Img/setting.svg")
        self.net_icon = self.qtr("Img/net.svg")
        self.help_icon = self.qtr("Img/help.svg")

        self.mark_4k = self.r("Img/4k.png")
        self.mark_8k = self.r("Img/8k.png")
        self.mark_sub = self.r("Img/sub.png")
        self.mark_youma = self.r("Img/youma.png")
        self.mark_umr = self.r("Img/umr.png")
        self.mark_ltx = self.r("Img/ltx.png")
        self.mark_leak = self.r("Img/leak.png")
        self.mark_wuma = self.r("Img/wuma.png")
        self.icon_4k_path = self.u("watermark/4k.png")
        self.icon_8k_path = self.u("watermark/8k.png")
        self.icon_sub_path = self.u("watermark/sub.png")
        self.icon_youma_path = self.u("watermark/youma.png")
        self.icon_umr_path = self.u("watermark/umr.png")
        self.icon_ltx_path = self.u("watermark/ltx.png")
        self.icon_leak_path = self.u("watermark/leak.png")
        self.icon_wuma_path = self.u("watermark/wuma.png")

        self.actor_mapping_data = None  # 演员映射表数据
        self.info_mapping_data = None  # 信息映射表数据
        self._actor_lookup: dict[str, object] | None = None  # 归一化演员名 -> 映射表节点

        self._get_or_generate_local_data()
        self._get_mark_icon()
        zhconv.loaddict(str(self.r("zhconv/zhcdict.json")))  # 加载繁简转换字典

    def r(self, relative_path: str | Path):
        return self._resources_base / relative_path

    def qtr(self, relative_path: str | Path):
        # Qt 内部所有路径都使用正斜杠
        return self.r(relative_path).as_posix()

    def u(self, relative_path: str | Path):
        return self._userdata_base / relative_path

    def get_actor_data(self, actor):
        # 初始化数据
        actor_data = {
            "zh_cn": actor,
            "zh_tw": actor,
            "jp": actor,
            "keyword": [actor],
            "href": "",
            "has_name": False,
        }

        # 查询映射表
        lookup = self._actor_lookup
        if lookup:
            actor_ob = lookup.get(self._normalize_actor_name(actor))
            if actor_ob is not None:
                actor_data["zh_cn"] = actor_ob.get("zh_cn")
                actor_data["zh_tw"] = actor_ob.get("zh_tw")
                actor_data["jp"] = actor_ob.get("jp")
                actor_data["keyword"] = actor_ob.get("keyword").strip(",").split(",")
                actor_data["href"] = actor_ob.get("href")
                actor_data["has_name"] = True
        return actor_data

    def get_info_data(self, info):
        # 初始化数据
        info_data = {
            "zh_cn": info,
            "zh_tw": info,
            "jp": info,
            "keyword": [info],
            "has_name": False,
        }

        # 查询映射表
        xml_info = self.info_mapping_data
        if xml_info is not None and len(xml_info):
            info_key = info.upper()
            for each in ManualConfig.FULL_HALF_CHAR:
                info_key = info_key.replace(each[0], each[1])
            info_name = f",{info_key},"
            info_ob = xml_info.xpath(
                "//a[contains(translate(@keyword, "
                '"abcdefghijklmnopqrstuvwxyzａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ・", '
                '"ABCDEFGHIJKLMNOPQRSTUVWXYZABCDEFGHIJKLMNOPQRSTUVWXYZABCDEFGHIJKLMNOPQRSTUVWXYZ·"), $name) '
                "or translate(@zh_cn, "
                '"abcdefghijklmnopqrstuvwxyzａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ・", '
                '"ABCDEFGHIJKLMNOPQRSTUVWXYZABCDEFGHIJKLMNOPQRSTUVWXYZABCDEFGHIJKLMNOPQRSTUVWXYZ·") = $key '
                "or translate(@zh_tw, "
                '"abcdefghijklmnopqrstuvwxyzａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ・", '
                '"ABCDEFGHIJKLMNOPQRSTUVWXYZABCDEFGHIJKLMNOPQRSTUVWXYZABCDEFGHIJKLMNOPQRSTUVWXYZ·") = $key '
                "or translate(@jp, "
                '"abcdefghijklmnopqrstuvwxyzａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ・", '
                '"ABCDEFGHIJKLMNOPQRSTUVWXYZABCDEFGHIJKLMNOPQRSTUVWXYZABCDEFGHIJKLMNOPQRSTUVWXYZ·") = $key]',
                name=info_name,
                key=info_key,
            )
            if info_ob:
                info_ob = info_ob[0]
                info_data["zh_cn"] = info_ob.get("zh_cn").replace("删除", "")
                info_data["zh_tw"] = info_ob.get("zh_tw").replace("删除", "")
                info_data["jp"] = info_ob.get("jp").replace("删除", "")
                info_data["keyword"] = info_ob.get("keyword").strip(",").split(",")
                info_data["has_name"] = True
        return info_data

    def get_fonts(self):
        font_folder_path = self.qtr("fonts")
        for f in os.listdir(font_folder_path):
            QFontDatabase.addApplicationFont(os.path.join(font_folder_path, f))  # 字体路径

    def _get_or_generate_local_data(self):
        """如果用户数据目录下已有数据则直接读取, 否则根据内置数据生成"""
        # 载入 mapping_actor.xml mapping_info.xml 数据
        actor_map_local_path = self.u("mapping_actor.xml")
        info_map_local_path = self.u("mapping_info.xml")
        if not os.path.exists(actor_map_local_path):
            if not copy_file_sync(self.actor_map_backup_path, actor_map_local_path):
                actor_map_local_path = self.actor_map_backup_path
        if not os.path.exists(info_map_local_path):
            if not copy_file_sync(self.info_map_backup_path, info_map_local_path):
                info_map_local_path = self.info_map_backup_path
        try:
            parser = etree.HTMLParser(encoding="utf-8")
            with open(actor_map_local_path, encoding="utf-8") as f:
                content = f.read()
            self.actor_mapping_data = etree.HTML(content.encode("utf-8"), parser=parser)
            with open(info_map_local_path, encoding="utf-8") as f:
                content = f.read()
            self.info_mapping_data = etree.HTML(content.encode("utf-8"), parser=parser)
        except Exception as e:
            signal.show_log_text(
                f" {actor_map_local_path} 读取失败！请检查该文件是否存在问题！如需重置请删除该文件！错误信息：\n{str(e)}"
            )
            signal.show_traceback_log(traceback.format_exc())
            self.actor_mapping_data = None
            self._actor_lookup = None
        else:
            self._build_actor_lookup()

    @staticmethod
    def _normalize_actor_name(name: str) -> str:
        """与映射表 keyword 属性保持一致的归一化: 大写 + 全角转半角(含 ・->·)."""
        key = str(name).upper()
        for full, half in ManualConfig.FULL_HALF_CHAR:
            key = key.replace(full, half)
        return key

    def _build_actor_lookup(self) -> None:
        """把演员映射表预建成「归一化名字 -> 节点」字典。

        历史上的查询走 XPath contains(translate(...)), 每次都要扫全表
        (9606 条 / 1.4MB XML, 实测单次约 22 毫秒)。补全演员头像时每个演员都会查一次,
        几千个演员累计能烧掉一分钟以上的纯 CPU; 预建索引后单次查询降到微秒级。
        """
        lookup: dict[str, object] = {}
        xml_actor = self.actor_mapping_data
        if xml_actor is not None:
            for node in xml_actor.iter("a"):
                keyword = node.get("keyword") or ""
                for token in keyword.split(","):
                    token = token.strip()
                    if token:
                        # 同一个名字可能挂在多个条目下, 保持文档顺序取第一个
                        lookup.setdefault(self._normalize_actor_name(token), node)
        self._actor_lookup = lookup or None

    def _get_mark_icon(self):
        mark_folder = self.u("watermark")
        if not os.path.isdir(mark_folder):
            os.makedirs(mark_folder)
        if not os.path.isfile(self.icon_4k_path):
            copy_file_sync(self.mark_4k, self.icon_4k_path)
        if not os.path.isfile(self.icon_8k_path):
            copy_file_sync(self.mark_8k, self.icon_8k_path)
        if not os.path.isfile(self.icon_sub_path):
            copy_file_sync(self.mark_sub, self.icon_sub_path)
        if not os.path.isfile(self.icon_youma_path):
            copy_file_sync(self.mark_youma, self.icon_youma_path)
        if not os.path.isfile(self.icon_umr_path):
            copy_file_sync(self.mark_umr, self.icon_umr_path)
        if not os.path.isfile(self.icon_ltx_path):
            copy_file_sync(self.mark_ltx, self.icon_ltx_path)
        if not os.path.isfile(self.icon_leak_path):
            copy_file_sync(self.mark_leak, self.icon_leak_path)
        if not os.path.isfile(self.icon_wuma_path):
            copy_file_sync(self.mark_wuma, self.icon_wuma_path)


resources = Resources()
