import re
from dataclasses import dataclass, field

_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_YEAR_PATTERN = re.compile(r"^\d{4}$")


@dataclass
class EMbyActressInfo:
    name: str
    server_id: str
    id: str
    birthday: str = "0000-00-00"
    year: str = "0000"
    overview: str = ""
    taglines: list = field(default_factory=list)
    genres: list = field(default_factory=list)
    tags: list = field(default_factory=list)
    provider_ids: dict = field(default_factory=dict)
    taglines_translate: bool = False
    locations: list = field(default_factory=list)
    # 维基命中的条目是否带 AV 身份标识(Fanza 编号或 AV 类描述)。
    # 同名条目里常有导演/声优, 只补缺字段时不覆盖服务器已有资料靠它判断。不参与 dump
    wiki_av_confirmed: bool = False
    # search_wiki 命中的 Wikidata 实体, 由 get_detail 在页面解析后再取结构化字段兜底。不参与 dump
    wiki_entity: dict | None = None

    def dump(self) -> dict:
        """生成写入 Emby/Jellyfin 的演员对象。

        只写真正有内容的字段: Emby 的 /emby/Persons 列表接口拿不到 Genres,
        若把空数组一并提交会把服务器上已有的类型清掉; 生日未知时提交 "0000-00-00"
        也会污染 PremiereDate。缺字段保持不提交, 交给服务器保留原值。
        """
        data = {
            "Name": self.name,
            "ServerId": self.server_id,
            "Id": self.id,
            "ProviderIds": self.provider_ids,
            "Overview": self.overview,
        }
        if self.genres:
            data["Genres"] = self.genres
        if self.tags:
            data["Tags"] = self.tags
        if self.locations:
            data["ProductionLocations"] = self.locations
        if self.taglines:
            data["Taglines"] = self.taglines
        if _DATE_PATTERN.match(self.birthday) and not self.birthday.startswith("0000"):
            data["PremiereDate"] = self.birthday
        if _YEAR_PATTERN.match(self.year) and self.year != "0000":
            data["ProductionYear"] = self.year
        return data
