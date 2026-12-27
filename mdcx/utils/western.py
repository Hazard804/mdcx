"""欧美（Western）文件名解析与归一化工具.

欧美文件名通常没有固定番号，而是「站点.日期.标题」或「站点.标题」这类自由拼写。
这里集中提供结构化解析，供番号识别、类型分类与 ThePornDB 匹配共用，避免各处
重复写宽松正则导致行为不一致。

设计要点：
- 日期分隔符兼容 `.` / `-` / `_` / 空格，年份兼容 2 位与 4 位；
- 站点名允许由多个 token 组成（如 ``Brazzers.Exxtra``），并支持常见站点缩写展开；
- 严格排除日系番号形态（``SSIS-001``、``hhd800.com@SSIS-001`` 等），保证不会把
  日系文件名误判成欧美；
- 标题段会清洗掉 `2160p` / `60fps` / `XXX` 等画质与版本噪音，用于后续模糊匹配。
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date as date_type
from pathlib import Path

from ..manual import ManualConfig

VIDEO_EXTS = {
    "mp4",
    "mkv",
    "avi",
    "mov",
    "wmv",
    "flv",
    "ts",
    "m4v",
    "mpg",
    "mpeg",
    "webm",
    "rmvb",
    "rm",
    "iso",
    "m2ts",
    "vob",
    "divx",
}

# 日期：yy / yyyy + 两位月 + 两位日，分隔符支持 . - _ 空格
_DATE_RE = re.compile(
    r"(?<![0-9A-Za-z])"
    r"(?P<year>(?:19|20)?\d{2})[._\- ]+"
    r"(?P<month>\d{2})[._\- ]+"
    r"(?P<day>\d{2})"
    r"(?![0-9A-Za-z])"
)

# 日系/无码番号形态：SSIS-001、ABC-12345、031426-001、FC2-PPV-1234567
_JAPANESE_CODE_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:"
    r"[A-Za-z]{2,6}-\d{2,5}"
    r"|\d{6}[-_]\d{2,4}"
    r"|FC2(?:[-_\s]?PPV)?[-_\s]?\d{5,}"
    r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)

_TLD_RE = re.compile(r"\.(?:com|net|org|xxx|tv|info|me)$", re.IGNORECASE)
_WWW_RE = re.compile(r"^www\.", re.IGNORECASE)

# 解析标题段时裁剪的画质/版本噪音（与 namer re_cleanup 思路一致）
_NOISE_BREAK = {"xxx"}
_NOISE_TOKENS = {
    "web-dl",
    "webdl",
    "webrip",
    "web",
    "bluray",
    "blu-ray",
    "brrip",
    "bdrip",
    "hdrip",
    "hdtv",
    "dvdrip",
    "remux",
    "repack",
    "proper",
    "internal",
    "hevc",
    "avc",
    "x264",
    "x265",
    "h264",
    "h265",
    "aac",
    "ac3",
    "dts",
    "10bit",
    "8bit",
    "hdr",
    "60fps",
    "30fps",
    "24fps",
    "halfcd",
    "uncensored",
    # 发布名里的 INTERNAL 简写：intimatepov.26.11.06.mary.kalisy.int.mp4
    "int",
    "hd",
    "fhd",
    "uhd",
    "sd",
    "hq",
    "xpost",
    "siterip",
}
_NOISE_PATTERNS = (
    re.compile(r"^\d{3,4}p$", re.IGNORECASE),
    re.compile(r"^\d{3,4}x\d{3,4}$", re.IGNORECASE),
    re.compile(r"^\d{2}fps$", re.IGNORECASE),
    re.compile(r"^\d{1,2}k$", re.IGNORECASE),
)


@dataclass(frozen=True)
class WesternName:
    """从欧美文件名中解析出的结构化信息."""

    site: str  # 原始站点片段，如 "Brazzers.Exxtra"
    site_norm: str  # 归一化站点名（小写 + 仅字母数字 + 缩写展开），用于搜索/比对
    date: str  # YYYY-MM-DD；无日期时为空串
    date_short: str  # YY.MM.DD；无日期时为空串
    name: str  # 清洗后的标题/演员段，用于模糊匹配
    raw_name: str  # 日期后的原始片段
    source: str  # 命中的来源：文件名/父目录


def _fold(text: str) -> str:
    """去重音并转 ASCII 小写，保留空格规范化前的原始分隔."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return ascii_text.lower()


def normalize_match_text(text: str) -> str:
    """归一化用于模糊匹配的文本：去重音、小写、非字母数字转空格并折叠空白."""
    if not text:
        return ""
    try:
        from unidecode import unidecode

        folded = unidecode(text)
    except Exception:  # pragma: no cover - unidecode 缺失时退回标准库实现
        folded = _fold(text)
    folded = re.sub(r"[^a-z0-9]+", " ", folded.lower())
    return " ".join(folded.split())


def normalize_alnum(text: str) -> str:
    """只保留小写字母数字，用于站点名比对."""
    return normalize_match_text(text).replace(" ", "")


def _abbreviation_variants(site: str) -> list[str]:
    key = site.strip().lower()
    variants = [key]
    compact = re.sub(r"[\s._-]+", "", key)
    if compact != key:
        variants.append(compact)
    # 去掉 .com 之类的后缀再尝试（如 site.com）
    no_tld = _TLD_RE.sub("", _WWW_RE.sub("", key)).strip()
    if no_tld and no_tld not in variants:
        variants.append(no_tld)
        compact_tld = re.sub(r"[\s._-]+", "", no_tld)
        if compact_tld not in variants:
            variants.append(compact_tld)
    return variants


def expand_site_name(site: str) -> str:
    """展开常见欧美站点缩写（如 bex -> BrazzersExxtra），未知则原样返回."""
    cleaned = site.strip(" ._-[]()【】")
    for variant in _abbreviation_variants(cleaned):
        mapped = ManualConfig.OUMEI_NAME.get(variant)
        if mapped:
            return mapped
    return _TLD_RE.sub("", _WWW_RE.sub("", cleaned))


def normalize_site(site: str) -> str:
    """站点名归一化为小写字母数字串，并处理缩写与常见域名后缀."""
    if not site:
        return ""
    return normalize_alnum(expand_site_name(site))


def _known_site_values() -> tuple[frozenset[str], frozenset[str], tuple[str, ...]]:
    keys = frozenset(key.lower() for key in ManualConfig.OUMEI_NAME)
    values = frozenset(normalize_alnum(value) for value in ManualConfig.OUMEI_NAME.values() if value)
    return keys, values, tuple(values)


_SITE_KEYS: frozenset[str]
_SITE_VALUES: frozenset[str]
_SITE_VALUE_TUPLE: tuple[str, ...]
try:
    _SITE_KEYS, _SITE_VALUES, _SITE_VALUE_TUPLE = _known_site_values()
except Exception:  # pragma: no cover - ManualConfig 异常时不影响导入
    _SITE_KEYS, _SITE_VALUES, _SITE_VALUE_TUPLE = frozenset(), frozenset(), ()


def is_known_western_site(site: str) -> bool:
    """判断 token 是否命中内置欧美站点表（缩写或全称，或全称前缀）."""
    if not site:
        return False
    key = site.strip().lower()
    if len(key) >= 3 and key in _SITE_KEYS:
        return True
    norm = normalize_alnum(expand_site_name(site))
    if len(norm) < 3:
        return False
    if norm in _SITE_VALUES:
        return True
    # 允许全称前缀（如 brazzers -> brazzersexxtra），要求足够长避免误伤
    return len(norm) >= 5 and any(value.startswith(norm) for value in _SITE_VALUE_TUPLE)


def clean_western_name(raw_name: str) -> str:
    """清洗日期后的片段：裁掉 XXX 及之后的噪音，丢弃画质/版本标签."""
    if not raw_name:
        return ""
    text = re.sub(r"[._]+", " ", raw_name)
    tokens: list[str] = []
    for token in text.split():
        stripped = token.strip("[](){}.,;")
        if not stripped:
            continue
        low = stripped.lower()
        if low in _NOISE_BREAK:
            break
        # 紧贴日期后的 TS 标记（如 site.24.05.01.TS.Scene）不代表标题内容
        if low == "ts" and not tokens:
            continue
        if low in _NOISE_TOKENS or low.startswith("[webdl-") or low.startswith("webdl-"):
            continue
        # 形如 x264-RARBG / h265-GROUP 的编码器+压制组组合，整段丢弃
        if "-" in low and low.split("-", 1)[0] in _NOISE_TOKENS:
            continue
        if any(pattern.fullmatch(low) for pattern in _NOISE_PATTERNS):
            continue
        tokens.append(stripped)
    return " ".join(tokens)


def _strip_video_ext(text: str) -> str:
    path = Path(text)
    if path.suffix and path.suffix[1:].lower() in VIDEO_EXTS:
        return path.stem
    return text


def _resolve_date(year_text: str, month_text: str, day_text: str) -> tuple[str, str] | None:
    year = int(year_text)
    if len(year_text) == 2:
        year += 2000
    month = int(month_text)
    day = int(day_text)
    try:
        resolved = date_type(year, month, day)
    except ValueError:
        return None
    return resolved.strftime("%Y-%m-%d"), f"{resolved.year % 100:02d}.{month:02d}.{day:02d}"


def _prefix_is_valid(prefix: str) -> bool:
    if not prefix or len(prefix) < 2 or len(prefix) > 60:
        return False
    if not re.search(r"[A-Za-z]", prefix):
        return False
    tokens = [token for token in re.split(r"[._\-\s]+", prefix) if token]
    if not tokens or len(tokens) > 5:
        return False
    # 前缀里包含标准日系/无码番号时一律不当作欧美站点
    if _JAPANESE_CODE_RE.search(prefix):
        return False
    return True


def _known_site_from_prefix(prefix: str) -> str | None:
    """从带额外噪音的欧美文件名前缀里提取已知站点（如 ``eporner.com - [id]``）."""
    if not prefix or _JAPANESE_CODE_RE.search(prefix):
        return None
    tokens = [token for token in re.split(r"[._\-\s\[\]()【】]+", prefix) if token]
    if not tokens:
        return None
    for take in (2, 1):
        if len(tokens) >= take:
            candidate = " ".join(tokens[:take])
            if is_known_western_site(candidate):
                return candidate
    return None


def parse_western_stem(stem: str, *, source: str = "文件名") -> WesternName | None:
    """解析「站点.日期.标题」结构的欧美文件名片段（不含扩展名也可以）."""
    if not stem:
        return None

    for match in _DATE_RE.finditer(stem):
        prefix = stem[: match.start()].strip(" ._-[]()【】")
        site = _known_site_from_prefix(prefix) or (prefix if _prefix_is_valid(prefix) else None)
        if not site:
            continue
        resolved = _resolve_date(match["year"], match["month"], match["day"])
        if resolved is None:
            continue
        iso_date, short_date = resolved
        raw_name = stem[match.end() :].strip(" ._-[]()【】")
        cleaned_name = clean_western_name(raw_name)
        return WesternName(
            site=site,
            site_norm=normalize_site(site),
            date=iso_date,
            date_short=short_date,
            name=cleaned_name,
            raw_name=raw_name,
            source=source,
        )
    return None


def parse_western_without_date(stem: str, *, source: str = "文件名") -> WesternName | None:
    """无日期时按已知欧美站点前缀兜底解析（如 ``Bex.Scene.Title``）."""
    if not stem:
        return None
    # 先排除明显日系番号
    if _JAPANESE_CODE_RE.search(stem):
        return None
    tokens = [token for token in re.split(r"[._\-\s\[\]()【】]+", stem) if token]
    if len(tokens) < 2:
        return None
    for take in (2, 1):
        if len(tokens) <= take:
            continue
        site_tokens = tokens[:take]
        site_raw = " ".join(site_tokens)
        if not is_known_western_site(site_raw):
            # 两个 token 拼起来不命中时再试第一个 token
            if take == 2:
                continue
            break
        remainder = re.split(r"[._\-\s\[\]()【】]+", stem, maxsplit=take)[-1]
        cleaned = clean_western_name(remainder)
        if not cleaned:
            continue
        return WesternName(
            site=site_raw,
            site_norm=normalize_site(site_raw),
            date="",
            date_short="",
            name=cleaned,
            raw_name=remainder,
            source=source,
        )
    return None


def apply_escape_strings(text: str, escape_strings: Iterable[str] | None) -> str:
    """应用用户配置的转义字符串（设置里的「转义字符串」），不含任何内置前缀规则.

    与 ``mdcx.number.strip_escape_strings`` 行为一致：大小写不敏感、长串优先；
    区别是保留原文本大小写，避免影响后续展示与查询串。
    """
    if not text or not escape_strings:
        return text
    for item in sorted((value for value in escape_strings if value), key=len, reverse=True):
        text = re.sub(re.escape(item), "", text, flags=re.IGNORECASE)
    return text


def parse_western_path(
    file_path: str | Path | None,
    *,
    allow_parent_dir: bool = True,
    escape_strings: Iterable[str] | None = None,
) -> WesternName | None:
    """解析路径中的欧美信息：优先文件名，文件名无日期时回退父目录名，再尝试无日期站点前缀.

    escape_strings 对应用户配置的转义字符串（如 ``489155.com@``），先应用用户配置的
    转义规则再解析，否则前缀会混进站点名，导致后续 parse 查询全部落空。
    """
    if not file_path:
        return None
    path_parts = [part for part in re.split(r"[\\/]", str(file_path).strip()) if part]
    candidates: list[tuple[str, str]] = []
    basename = path_parts[-1] if path_parts else ""
    basename_stem = apply_escape_strings(_strip_video_ext(basename), escape_strings)
    candidates.append((basename_stem, "文件名"))
    # 父目录只有在文件名本身不像日系番号时才作为兜底，避免日系文件被欧美目录名带偏
    parent_name = path_parts[-2] if len(path_parts) >= 2 else ""
    if parent_name:
        parent_name = apply_escape_strings(parent_name, escape_strings)
    has_japanese_code = bool(_JAPANESE_CODE_RE.search(basename_stem)) or bool(
        re.fullmatch(r"[A-Za-z]{2,}\d{2,}[A-Za-z]?", basename_stem)
    )
    if allow_parent_dir and parent_name and not has_japanese_code:
        candidates.append((parent_name, "父目录"))

    # 1) 带日期解析（文件名优先）
    for stem, source in candidates:
        parsed = parse_western_stem(stem, source=source)
        if parsed:
            return parsed
    # 2) 无日期但命中已知站点前缀
    for stem, source in candidates:
        parsed = parse_western_without_date(stem, source=source)
        if parsed:
            return parsed
    return None


def looks_like_western_path(file_path: str | Path | None, *, escape_strings: Iterable[str] | None = None) -> bool:
    """分类入口：判断路径是否像欧美内容（不放宽日系番号的判定）."""
    return parse_western_path(file_path, escape_strings=escape_strings) is not None
