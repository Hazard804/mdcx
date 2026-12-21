import re
import time
import traceback
from io import StringIO
from pathlib import Path

import aiofiles
import aiofiles.os
from lxml import etree

from ..config.enums import DownloadableFile, KeepableFile, Language, NfoInclude, OutlineShow, ReadMode, Website
from ..config.manager import manager
from ..config.resource_policy import resource_policy
from ..gen.field_enums import CrawlerResultFields
from ..manual import ManualConfig
from ..models.log_buffer import LogBuffer
from ..models.log_style import seconds
from ..models.types import CrawlersResult, FileInfo, OtherInfo
from ..number import get_number_letters
from ..signals import signal
from ..utils import get_used_time
from ..utils.file import delete_file_async
from ..utils.language import is_japanese
from .mosaic import normalize_mosaic
from .naming import NameRenderOptions, NamingTarget, render_name
from .tag_priority import prioritize_nfo_tags


def get_external_id_tag_name(site: Website | str) -> str:
    site_name = re.sub(r"^\d+", "", str(site))
    return f"{site_name or 'site'}id"


def _western_number_base(number: str) -> str:
    """取欧美唯一番号的基础部分（如 EvilAngel.26.11.09.ChloeAmour -> EvilAngel.26.11.09）."""
    match = re.match(r"^(?P<base>.+?\.\d{2}\.\d{2}\.\d{2})(?:\.[^.]+)?$", (number or "").strip())
    return match.group("base") if match else ""


def _strip_number_prefix(text: str, number: str) -> str:
    """
    剥离标题开头的番号前缀, 将 NFO 的 title(模板产物) 还原为纯标题.

    写入 NFO 时 title 由 update_titletemplate 渲染, 默认模板为 `[番号]标题`,
    用户也可能配置成 `【番号】标题` 或 `番号 标题`. 读取时若只替换 `番号+空格`,
    带括号的前缀就剥不掉, 写回时会再叠一层, 导致反复整理时番号不断累积.

    这里按「独立 token」匹配并循环剥离, 既能处理各种包裹形式, 也能把历史上
    已经叠加多层的标题一次性收敛.
    """
    value = (text or "").strip()
    prefix = (number or "").strip()
    if not value or not prefix:
        return value

    escaped = re.escape(prefix)
    pattern = re.compile(
        rf"^\s*(?:[\[【(（]\s*{escaped}\s*[\]】)）][\s\-_]*|{escaped}(?:[\s\-_]+|$))\s*",
        re.IGNORECASE,
    )

    # 历史数据可能已经叠加了多层前缀, 逐层剥离直到不再命中
    previous = None
    while value and value != previous:
        previous = value
        value = pattern.sub("", value, count=1)
    return value.strip()


async def write_nfo(file_info: FileInfo, data: CrawlersResult, nfo_file: Path, output_dir: Path, update=False) -> bool:
    start_time = time.time()
    download_files = manager.config.download_files
    keep_files = manager.config.keep_files
    nfo_policy = resource_policy(
        DownloadableFile.NFO,
        KeepableFile.NFO,
        download_files=download_files,
        keep_files=keep_files,
    )
    outline_show = manager.config.outline_format

    if not update:
        # 不写nfo
        # 不下载，不保留时
        if not nfo_policy.should_download:
            if not nfo_policy.should_keep and await aiofiles.os.path.exists(nfo_file):
                await delete_file_async(nfo_file)
            return True

        LogBuffer.log().write(f"\n ✅ NFO 完成 沿用本地  {seconds(get_used_time(start_time))}")
        return True

    if manager.config.main_mode == 3 or manager.config.main_mode == 4:
        nfo_title_template = manager.config.update_titletemplate
    else:
        nfo_title_template = manager.config.naming_media

    # 先将已转义实体还原为实际字符，避免写入时出现二次转义
    rep_word = {
        "&amp;": "&",
        "&lt;": "<",
        "&gt;": ">",
        "&apos;": "'",
        "&quot;": '"',
        "&lsquo;": "「",
        "&rsquo;": "」",
        "&hellip;": "…",
    }

    escape_word = {
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        "'": "&apos;",
        '"': "&quot;",
    }

    def normalize_xml_text(raw: str) -> str:
        for key, value in rep_word.items():
            raw = raw.replace(key, value)
        return raw

    def escape_xml_text(raw: str) -> str:
        raw = normalize_xml_text(raw)
        for key, value in escape_word.items():
            raw = raw.replace(key, value)
        return raw

    def build_cdata(raw: str) -> str:
        normalized = normalize_xml_text(raw)
        return "<![CDATA[" + normalized.replace("]]>", "]]]]><![CDATA[>") + "]]>"

    def normalize_linebreaks(raw: str) -> str:
        raw = (
            raw.replace("\r\n", "\n")
            .replace("\r", "\n")
            .replace("\\r\\n", "\n")
            .replace("\\n", "\n")
            .replace("\\r", "\n")
        )
        raw = re.sub(r"(?i)&lt;\s*br\s*/?\s*&gt;", "\n", raw)
        return re.sub(r"(?i)<\s*br\s*/?\s*>", "\n", raw)

    originalplot = normalize_linebreaks(normalize_xml_text(data.originalplot))
    originaltitle = normalize_xml_text(data.originaltitle)
    outline = normalize_linebreaks(normalize_xml_text(data.outline))
    publisher = normalize_xml_text(data.publisher)
    series = normalize_xml_text(data.series)
    studio = normalize_xml_text(data.studio)
    title = normalize_xml_text(data.title)
    release = normalize_xml_text(data.release)

    def write_text_element(code: StringIO, tag_name: str, value: str, indent: str = "  ") -> None:
        print(f"{indent}<{tag_name}>{escape_xml_text(value)}</{tag_name}>", file=code)

    show_4k = False
    show_cnword = False
    show_moword = False
    # 获取在媒体文件中显示的规则，不需要过滤Windows异常字符
    nfo_title = render_name(
        nfo_title_template,
        file_info,
        data,
        NameRenderOptions(
            target=NamingTarget.NFO_TITLE,
            show_definition_suffix=show_4k,
            show_cnword_suffix=show_cnword,
            show_moword_suffix=show_moword,
        ),
    ).text

    # 获取字段
    nfo_include_new = manager.config.nfo_include_new
    cd_part = file_info.cd_part
    cover = data.thumb
    directors = data.directors
    number = data.number
    # 标题类文本使用基础番号（欧美同站同日多作品时仍显示原有的「系列.日期」样式），
    # <num> 仍写唯一番号保证读取/整理时能稳定还原
    display_number = getattr(data, "base_number", "") or number
    poster = data.poster
    runtime = data.runtime
    trailer = data.trailer
    year = data.year
    series_tag = manager.config.nfo_tag_series.replace("series", series) if series else ""
    tags = prioritize_nfo_tags(data.tags, series_tag=series_tag, series_template=manager.config.nfo_tag_series)

    try:
        if not await aiofiles.os.path.exists(output_dir):
            await aiofiles.os.makedirs(output_dir)
        await delete_file_async(nfo_file)  # 避免115出现重复文件

        code = StringIO()
        print('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>', file=code)
        print("<movie>", file=code)

        # 输出剧情简介
        if outline:
            if originalplot and originalplot != outline:
                if OutlineShow.SHOW_ZH_JP in outline_show:
                    outline += f"\n\n{originalplot}"
                elif OutlineShow.SHOW_JP_ZH in outline_show:
                    outline = f"{originalplot}\n\n{outline}"
                outline_from = (
                    data.outline_from.capitalize()
                    .replace("Youdao", "有道")
                    .replace("Baidu", "百度")
                    .replace("Llm", "LLM")
                )
                if OutlineShow.SHOW_FROM in outline_show and outline_from:
                    outline += f"\n\n由 {outline_from} 提供翻译"
            if NfoInclude.OUTLINE_NO_CDATA in nfo_include_new:
                temp_outline = outline.replace("\n", "")
                if NfoInclude.PLOT_ in nfo_include_new:
                    write_text_element(code, "plot", temp_outline)
                if NfoInclude.OUTLINE in nfo_include_new:
                    write_text_element(code, "outline", temp_outline)
            else:
                if NfoInclude.PLOT_ in nfo_include_new:
                    print(f"  <plot>{build_cdata(outline)}</plot>", file=code)
                if NfoInclude.OUTLINE in nfo_include_new:
                    print(f"  <outline>{build_cdata(outline)}</outline>", file=code)

        # 输出日文剧情简介
        if originalplot and NfoInclude.ORIGINALPLOT in nfo_include_new:
            if NfoInclude.OUTLINE_NO_CDATA in nfo_include_new:
                temp_originalplot = originalplot.replace("\n", "")
                write_text_element(code, "originalplot", temp_originalplot)
            else:
                print(f"  <originalplot>{build_cdata(originalplot)}</originalplot>", file=code)

        # 输出发行日期
        if release:
            nfo_tagline = manager.config.nfo_tagline.replace("release", release)
            if nfo_tagline:
                write_text_element(code, "tagline", nfo_tagline)
            if NfoInclude.PREMIERED in nfo_include_new:
                write_text_element(code, "premiered", release)
            if NfoInclude.RELEASEDATE in nfo_include_new:
                write_text_element(code, "releasedate", release)
            if NfoInclude.RELEASE_ in nfo_include_new:
                write_text_element(code, "release", release)

        # 输出番号
        write_text_element(code, "num", number)

        # 输出标题
        # 读取模式会把已有 NFO 的 title 原样带回来, 已带 CD 后缀时不再重复追加
        cd_suffix = cd_part[1:].upper() if cd_part else ""
        if cd_suffix and NfoInclude.TITLE_CD in nfo_include_new and not nfo_title.upper().endswith(" " + cd_suffix):
            nfo_title += " " + cd_suffix
        write_text_element(code, "title", nfo_title)

        # 输出原标题
        if NfoInclude.ORIGINALTITLE in nfo_include_new:
            if display_number != title:
                write_text_element(code, "originaltitle", display_number + " " + originaltitle)
            else:
                write_text_element(code, "originaltitle", originaltitle)

        # 输出类标题
        if NfoInclude.SORTTITLE in nfo_include_new:
            if cd_part:
                originaltitle += " " + cd_part[1:].upper()
            if display_number != title:
                write_text_element(code, "sorttitle", display_number + " " + originaltitle)
            else:
                write_text_element(code, "sorttitle", display_number)

        # 输出国家和分级
        country = data.country

        # 输出家长分级
        if NfoInclude.MPAA in nfo_include_new:
            if country == "JP":
                print("  <mpaa>JP-18+</mpaa>", file=code)
            else:
                print("  <mpaa>NC-17</mpaa>", file=code)

        # 输出自定义分级
        if NfoInclude.CUSTOMRATING in nfo_include_new:
            if country == "JP":
                print("  <customrating>JP-18+</customrating>", file=code)
            else:
                print("  <customrating>NC-17</customrating>", file=code)

        # 输出国家
        if NfoInclude.COUNTRY in nfo_include_new:
            write_text_element(code, "countrycode", country)

        # 输出男女演员
        if NfoInclude.ACTOR_ALL in nfo_include_new:
            actors = data.all_actors
        else:
            actors = data.actors
        # 有演员时输出演员
        if NfoInclude.ACTOR in nfo_include_new:
            if not actors:
                actors = [manager.config.actor_no_name]
            for name in actors:
                print("  <actor>", file=code)
                write_text_element(code, "name", name, indent="    ")
                write_text_element(code, "type", "Actor", indent="    ")
                print("  </actor>", file=code)

        # 输出导演
        if NfoInclude.DIRECTOR in nfo_include_new:
            for name in directors:
                write_text_element(code, "director", name)

        # 输出公众评分、影评人评分
        try:
            if data.score:
                score = float(data.score)
                if NfoInclude.SCORE in nfo_include_new:
                    print("  <rating>" + str(score) + "</rating>", file=code)
                if NfoInclude.CRITICRATING in nfo_include_new:
                    print("  <criticrating>" + str(int(score * 10)) + "</criticrating>", file=code)
        except Exception:
            print(traceback.format_exc())

        # 输出我想看人数
        try:
            if data.wanted and NfoInclude.WANTED in nfo_include_new:
                print("  <votes>" + data.wanted + "</votes>", file=code)
        except Exception:
            pass

        # 输出年代
        if str(year) and NfoInclude.YEAR in nfo_include_new:
            print("  <year>" + str(year) + "</year>", file=code)

        # 输出时长
        if str(runtime) and NfoInclude.RUNTIME in nfo_include_new:
            print("  <runtime>" + str(runtime).replace(" ", "") + "</runtime>", file=code)

        # 输出合集(使用演员)
        if NfoInclude.ACTOR_SET in nfo_include_new:
            for name in data.actors:
                print("  <set>", file=code)
                write_text_element(code, "name", name, indent="    ")
                print("  </set>", file=code)

        # 输出合集(使用系列)
        if NfoInclude.SERIES_SET in nfo_include_new and series:
            print("  <set>", file=code)
            write_text_element(code, "name", series, indent="    ")
            print("  </set>", file=code)

        # 输出系列
        if series and NfoInclude.SERIES in nfo_include_new:
            write_text_element(code, "series", series)

        # 输出片商/制作商
        if studio:
            if NfoInclude.STUDIO in nfo_include_new:
                write_text_element(code, "studio", studio)
            if NfoInclude.MAKER in nfo_include_new:
                write_text_element(code, "maker", studio)

        # 输出发行商 label（厂牌/唱片公司） publisher（发行商）
        if publisher:
            if NfoInclude.PUBLISHER in nfo_include_new:
                write_text_element(code, "publisher", publisher)
            if NfoInclude.LABEL in nfo_include_new:
                write_text_element(code, "label", publisher)

        # 输出 tag
        if NfoInclude.TAG in nfo_include_new:
            for t in tags:
                if t:
                    write_text_element(code, "tag", t)

        # 输出 genre
        if NfoInclude.GENRE in nfo_include_new:
            for t in tags:
                if t:
                    write_text_element(code, "genre", t)

        # 输出封面地址
        if poster and NfoInclude.POSTER in nfo_include_new:
            write_text_element(code, "poster", poster)

        # 输出背景地址
        if cover and NfoInclude.COVER in nfo_include_new:
            write_text_element(code, "cover", cover)

        # 输出预告片
        if trailer and NfoInclude.TRAILER in nfo_include_new:
            write_text_element(code, "trailer", trailer)

        # external id
        for site, u in data.external_ids.items():
            if u:
                tag_name = get_external_id_tag_name(site)
                write_text_element(code, tag_name, u)
        # 没有时使用搜索关键词填充 javdbsearchid # todo 允许配置其他网站的后备字段, 允许控制是否输出该字段
        if not data.external_ids.get(Website.JAVDB):
            write_text_element(code, "javdbsearchid", number)

        print("</movie>", file=code)

        async with aiofiles.open(nfo_file, "w", encoding="UTF-8") as f:
            await f.write(code.getvalue())
            LogBuffer.log().write(f"\n ✅ NFO 完成 新增  {seconds(get_used_time(start_time))}")
            return True

    except Exception as e:
        LogBuffer.log().write(f"\n ❌ NFO 写入失败 \n     {str(e)}")
        signal.show_traceback_log(traceback.format_exc())
        return False


async def get_nfo_data(file_path: Path, movie_number: str) -> tuple[CrawlersResult | None, OtherInfo | None]:
    local_nfo_path = file_path.with_suffix(".nfo")
    local_nfo_name = local_nfo_path.name
    file_folder = file_path.parent
    json_data = CrawlersResult.empty()
    json_data.field_sources = dict.fromkeys(CrawlerResultFields, "local")

    if not await aiofiles.os.path.exists(local_nfo_path):
        LogBuffer.error().write("nfo文件不存在")
        json_data.outline = file_path.name
        json_data.tag = str(file_path)
        return None, None

    async with aiofiles.open(local_nfo_path, encoding="utf-8") as f:
        content = await f.read()
        content = content.replace("<![CDATA[", "").replace("]]>", "")

    parser = etree.HTMLParser(encoding="utf-8")
    xml_nfo = etree.HTML(content.encode("utf-8"), parser)

    title = "".join(xml_nfo.xpath("//title/text()"))
    # 获取不到标题，表示xml错误，重新刮削
    if not title:
        LogBuffer.error().write("nfo文件损坏")
        json_data.outline = file_path.name
        json_data.tag = str(file_path)
        return None, None
    # 只剥离本工具写出的 CD 分集后缀, 避免误删标题末尾的普通数字(如「…中出し 3」)
    title = re.sub(r" CD\d{1,2}$", "", title, flags=re.IGNORECASE)

    # 获取其他数据
    originaltitle = "".join(xml_nfo.xpath("//originaltitle/text()"))
    number = "".join(xml_nfo.xpath("//num/text()"))
    if not number:
        number = movie_number
    letters = get_number_letters(number)
    title = _strip_number_prefix(title, number)
    # 欧美标题模板使用基础番号展示（如 [EvilAngel.26.11.09]标题），<num> 保存唯一番号，
    # 读取时需要再按基础番号剥离一次，避免反复整理时标题前缀不断叠加
    base_number = _western_number_base(number)
    if base_number and base_number != number:
        title = _strip_number_prefix(title, base_number)
    originaltitle = _strip_number_prefix(originaltitle, number)
    if base_number and base_number != number:
        originaltitle = _strip_number_prefix(originaltitle, base_number)
    originaltitle_amazon = originaltitle
    if originaltitle:
        for key, value in ManualConfig.SPECIAL_WORD.items():
            originaltitle_amazon = originaltitle_amazon.replace(value, key)
    actor = ",".join(xml_nfo.xpath("//actor/name/text()"))
    originalplot = "".join(xml_nfo.xpath("//originalplot/text()"))
    outline = xml_nfo.xpath("string(//plot)") or xml_nfo.xpath("string(//outline)")
    outline = outline.replace("\r\n", "\n").replace("\r", "\n").strip()
    if outline:
        if match := re.search(r"(?:\n\s*\n|<br>\s*<br>)由\s*(.+?)\s*提供翻译\s*$", outline, re.S):
            json_data.outline_from = match.group(1).strip()
            outline = outline[: match.start()].rstrip()
        if originalplot and originalplot in outline:
            outline = outline.replace(originalplot, "", 1).strip()
            outline = re.sub(r"(?:\n\s*){3,}", "\n\n", outline)
    tag = ",".join(xml_nfo.xpath("//tag/text()"))
    release = "".join(xml_nfo.xpath("//release/text()"))
    if not release:
        release = "".join(xml_nfo.xpath("//releasedate/text()"))
    if not release:
        release = "".join(xml_nfo.xpath("//premiered/text()"))
    if release:
        release = release.replace("/", "-").strip(". ")
        if len(release) < 10:
            release_list = re.findall(r"(\d{4})-(\d{1,2})-(\d{1,2})", release)
            if release_list:
                r_year, r_month, r_day = release_list[0]
                r_month = "0" + r_month if len(r_month) == 1 else r_month
                r_day = "0" + r_day if len(r_day) == 1 else r_day
                release = r_year + "-" + r_month + "-" + r_day
    json_data.release = release
    year = "".join(xml_nfo.xpath("//year/text()"))
    runtime = "".join(xml_nfo.xpath("//runtime/text()"))
    score = "".join(xml_nfo.xpath("//rating/text()"))
    if not score:
        score = "".join(xml_nfo.xpath("//rating/text()"))
        if score:
            score = str(int(score) / 10)
    series = "".join(xml_nfo.xpath("//series/text()"))
    director = ",".join(xml_nfo.xpath("//director/text()"))
    studio = "".join(xml_nfo.xpath("//studio/text()"))
    if not studio:
        studio = "".join(xml_nfo.xpath("//maker/text()"))
    publisher = "".join(xml_nfo.xpath("//publisher/text()"))
    if not publisher:
        publisher = "".join(xml_nfo.xpath("//label/text()"))
    cover = "".join(xml_nfo.xpath("//cover/text()")).replace("&amp;", "&")
    poster = "".join(xml_nfo.xpath("//poster/text()")).replace("&amp;", "&")
    trailer = "".join(xml_nfo.xpath("//trailer/text()")).replace("&amp;", "&")
    wanted = "".join(xml_nfo.xpath("//votes/text()"))

    # 判断马赛克
    if "国产" in tag or "國產" in tag:
        json_data.mosaic = "国产"
    elif "破解" in tag:
        json_data.mosaic = "无码破解"
    elif "有码" in tag or "有碼" in tag:
        json_data.mosaic = "有码"
    elif "流出" in tag:
        json_data.mosaic = "流出"
    elif "无码" in tag or "無碼" in tag or "無修正" in tag:
        json_data.mosaic = "无码"
    elif "里番" in tag or "裏番" in tag:
        json_data.mosaic = "里番"
    elif "动漫" in tag or "動漫" in tag:
        json_data.mosaic = "动漫"
    json_data.mosaic = normalize_mosaic(json_data.mosaic)

    # 获取只有标签的标签（因为启用字段翻译后，会再次重复添加字幕、演员、发行、系列等字段）
    replace_keys = set(filter(None, ["：", ":"] + re.split(r"[,，]", actor)))
    temp_tag_list = list(filter(None, re.split(r"[,，]", tag.replace("中文字幕", ""))))
    only_tag_list = temp_tag_list.copy()
    for each_tag in temp_tag_list:
        for each_key in replace_keys:
            if each_key in each_tag:
                only_tag_list.remove(each_tag)
                break
    tag_only = ",".join(only_tag_list)

    # 获取本地图片路径
    poster_path_1 = file_path.with_name(file_path.stem + "-poster.jpg")
    poster_path_2 = file_folder / "poster.jpg"
    thumb_path_1 = file_path.with_name(file_path.stem + "-thumb.jpg")
    thumb_path_2 = file_folder / "thumb.jpg"
    fanart_path_1 = file_path.with_name(file_path.stem + "-fanart.jpg")
    fanart_path_2 = file_folder / "fanart.jpg"
    if await aiofiles.os.path.isfile(poster_path_1):
        poster_path = poster_path_1
    elif await aiofiles.os.path.isfile(poster_path_2):
        poster_path = poster_path_2
    else:
        poster_path = None
    if await aiofiles.os.path.isfile(thumb_path_1):
        thumb_path = thumb_path_1
    elif await aiofiles.os.path.isfile(thumb_path_2):
        thumb_path = thumb_path_2
    else:
        thumb_path = None
    if await aiofiles.os.path.isfile(fanart_path_1):
        fanart_path = fanart_path_1
    elif await aiofiles.os.path.isfile(fanart_path_2):
        fanart_path = fanart_path_2
    else:
        fanart_path = None

    # 返回数据
    json_data.title = title
    if (
        manager.config.get_field_config(CrawlerResultFields.TITLE).language == Language.JP
        and ReadMode.READ_UPDATE_NFO in manager.config.read_mode
        and originaltitle
    ):
        json_data.title = originaltitle
    json_data.originaltitle = originaltitle
    if is_japanese(originaltitle):
        json_data.originaltitle_amazon = originaltitle
        if actor:
            json_data.actor_amazon = actor.split(",")
    json_data.number = number
    json_data.letters = letters
    json_data.actor = actor
    json_data.all_actor = actor
    json_data.outline = outline
    if (
        manager.config.get_field_config(CrawlerResultFields.OUTLINE).language == Language.JP
        and ReadMode.READ_UPDATE_NFO in manager.config.read_mode
        and originalplot
    ):
        json_data.outline = originalplot
    json_data.originalplot = originalplot
    json_data.tag = tag
    if ReadMode.READ_UPDATE_NFO in manager.config.read_mode:
        json_data.tag = tag_only
    json_data.release = release
    json_data.year = year
    json_data.runtime = runtime
    json_data.score = score
    json_data.director = director
    json_data.series = series
    json_data.studio = studio
    json_data.publisher = publisher
    # json_data.website = website
    json_data.thumb = cover
    if cover:
        json_data.thumb_list.append(("local", cover))
    json_data.poster = poster
    json_data.trailer = trailer
    json_data.wanted = wanted
    info = OtherInfo.empty()
    info.poster_path = poster_path
    info.thumb_path = thumb_path
    info.fanart_path = fanart_path
    LogBuffer.log().write(f"\n 📄 NFO {local_nfo_name}")
    return json_data, info
