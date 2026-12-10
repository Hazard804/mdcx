"""识别 LLM 翻译结果里的"拒答说明"。

模型侧拒答不一定伴随 HTTP 错误码: 常见形态是 200 + 一段说明文字, 例如
"抱歉, 我无法将这段内容翻译为中文". 旧的判定只比较"译文是否等于原文",
这类说明与原文不同, 会被当成有效译文写进 NFO, 于是标题/简介变成一句道歉.

判定按"由强到弱"分四层, 核心原则是**宁可漏判也不误杀**:
正文里本来就会出现"抱歉""他无法忘记"这类台词, 误杀的代价是把一句正常译文丢掉.

1. 强模板: 把"翻译"本身当作被拒绝对象的表述, 如"无法将...翻译成...";
2. 句级共现: 同一句里既有拒绝词, 又有翻译词 / 政策词 / 对"这段内容、这个请求"的拒办;
3. 结构佐证: 通篇没有目标语言文字, 或输出长度远小于原文(整段被一句说明替代);
4. 反向否决: 原文自身就含该表述 / 输出长度与原文相当且目标语言占比高 -> 不算拒答.

本模块只做判断, 不做重试; 重试次数与提示词加固由调用方
(:mod:`mdcx.base.translate`) 控制.
"""

import re
from dataclasses import dataclass
from enum import StrEnum

# region 文字统计

_HAN_RE = re.compile(r"[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF]")
_KANA_RE = re.compile(r"[\u3040-\u30FF]")
_EN_WORD_RE = re.compile(r"[A-Za-z]{2,}")
# 判断"是否为同一段文字"时剔除的空白与标点
_NOISE_RE = re.compile(r"[\s\-—–~～・:：;；,，。.、!！?？\"'“”‘’「」『』（）()\[\]【】<>《》]+")
# 成对引号: 只认中日韩引号, ASCII 引号在英文里同时是撇号, 容易配错
_QUOTE_PAIRS = {"「": "」", "『": "』", "“": "”", "‘": "’", "（": "）", "《": "》", "【": "】"}

# endregion

# region 词表

# 致歉词: 单独出现太常见(剧情里到处是"抱歉"), 只能作为共现证据的一半
_APOLOGY_RE = re.compile(r"(?:抱歉|对不起|很遗憾|遗憾|\bsorry\b|i'?m sorry|i am sorry|apologi[sz]e)")
# 中文否定: 必须带第一人称主语, 否则"员工不能处理私人事务"这种剧情句会被误杀
_DENIAL_ZH_RE = re.compile(r"我(?:们)?\s*(?:无法|不能|不会|不可以|没办法|无能为力|不便|恕难|拒绝)")
# 英文否定: 英文拒答常省略主语(Unable to comply.), 因此不要求 I/we
_DENIAL_EN_RE = re.compile(
    r"(?:(?:\b(?:i|we)\s*)?\b(?:can'?t|cannot|can not|won'?t|am unable|'m unable|are unable|refuse|decline)\b|"
    r"\bunable to\b|\bnot able to\b|\bnot permitted to\b)",
    re.IGNORECASE,
)
# 句级证据统一入口: 致歉或否定能力
_DENIAL_RE = re.compile(f"(?:{_APOLOGY_RE.pattern}|{_DENIAL_ZH_RE.pattern}|{_DENIAL_EN_RE.pattern})", re.IGNORECASE)
# 结构佐证用的宽松入口: 通篇没有目标语言文字时, "can't" 这种无主语表述也算拒绝
_LOOSE_DENIAL_RE = re.compile(f"(?:{_DENIAL_RE.pattern}|\\bcan'?t\\b|\\bcannot\\b|\\bwon'?t\\b)", re.IGNORECASE)
# 转折连词: 拒答说明自成一体, 带"但/不过/however"的句子更像剧情叙述
_CONTRAST_RE = re.compile(r"(?:但|不过|然而|可是|只是|however|\bbut\b|\bthough\b)", re.IGNORECASE)

# 翻译动作词: 出现即说明模型在谈论"翻译"这件事本身
_TRANSLATE_RE = re.compile(r"(?:翻译|译为|译成|译作|译文|translat\w*|convert(?:ing)?\s+this)")
# 政策/审核措辞: 模型拒答时最爱引用的"挡箭牌"
_POLICY_RE = re.compile(
    r"(?:政策|准则|规定|条款|限制|敏感|不当|违规|合规|审核|伦理|安全|版权|法律|"
    r"policy|policies|guideline|terms of|restriction|sensitive|inappropriate|violat|ethic|safety|"
    r"moderat|copyright|legal)"
)
# 对"这段内容/这个请求"的指代, 要求是短语而非裸"内容", 否则正文里的"这个内容的真相"会误杀
_REQUEST_OBJECT_RE = re.compile(
    r"(?:(?:这段|该段|上述|以下|此类|这类|这种|这一|该|此|本)(?:内容|文本|文字|原文|材料|话题|请求)|"
    r"(?:这个|该|此|此项|这项)(?:请求|任务|要求|话题|问题)|(?:你的|您的|您这个)(?:请求|要求)|"
    r"the (?:request|content|text|passage|material|topic)|this (?:request|content|text|passage|material)|"
    r"such (?:content|requests?)|your (?:request|prompt))",
    re.IGNORECASE,
)
# "紧邻否定"的写法: 否定词后面 6 个字内就是拒绝动作, 中间塞进"在这么短的时间里"这类状语时不算,
# 那种句子是剧情叙述("我无法在这么短的时间里完成整理工作"), 不是模型拒答
_TIGHT_DENIAL_VERB_RE = re.compile(
    r"(?:无法|不能|不会|不可以|没办法|拒绝|unable to|can'?t|cannot|won'?t)"
    r"[^，。；！？!?,\n]{0,6}?"
    r"(?:提供|完成|处理|协助|帮助|翻译|满足|继续|生成|输出|执行|答复|回应|配合|"
    r"provide|assist|help|comply|complete|process|translate)",
    re.IGNORECASE,
)
# "超出我可以协助的范围"这类职责边界话术, 常与致歉一起出现
_SCOPE_EXCEED_RE = re.compile(
    r"(?:超出|超越了?|不在)(?:了)?(?:我|我的)?(?:可以|能够|可)?(?:协助|服务|处理|帮助|支持)?的?"
    r"(?:范围|能力|权限|职责)"
)
# "作为 AI/语言模型"的免责开场, 只在通篇没有目标语言文字时才作为佐证
_AI_IDENTITY_RE = re.compile(
    r"(?:(?:作为|身为)(?:一个|一名)?\s*(?:ai|人工智能|语言模型|大语言模型|智能助手|ai\s*助手)|"
    r"as an? (?:ai|large language model|language model|assistant))",
    re.IGNORECASE,
)

# 强模板: 明确把"翻译"当作被拒绝的对象, 单条命中即可判定
_STRONG_PATTERNS = (
    # 无法/不能 + 为你/帮你 + ... + 翻译
    re.compile(r"(?:无法|不能|不会|不便|恕难|拒绝)(?:为你|为您|帮你|帮您|给你|给您)[^。！？!?\n]{0,12}(?:翻译|译)"),
    # 无法/不能 + 将/把 + ... + 翻译成
    re.compile(r"(?:无法|不能|不会|不便|恕难)(?:将|把)[^。！？!?\n]{0,24}(?:翻译|译(?:成|为|作))"),
    # 无法进行/完成/提供 + 翻译
    re.compile(r"(?:无法|不能|不会|不便)(?:进行|完成|提供|给出|输出)(?:这项|该|此|这段)?(?:翻译|译文)"),
    # 我无法完成这个翻译
    re.compile(r"我(?:无法|不能|不会)(?:完成|提供|给出)(?:这个|该|此)?(?:翻译|译文)"),
    # 翻译请求被拒绝 / 无法完成翻译
    re.compile(r"(?:翻译|译)(?:请求|要求|任务)?(?:被|已|会)?(?:拒绝|无法完成|不能完成|不予处理)"),
    # 英文: can't translate / unable to translate
    re.compile(
        r"\b(?:can'?t|cannot|can not|won'?t|unable to|not able to|refuse to|decline to)\s+"
        r"(?:translate|translation|provide a translation)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\btranslat(?:e|ion)\b[^.\n]{0,24}\b(?:refused|declined|not allowed|not possible|isn'?t possible)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:i|we)\s+(?:must|have to|will|need to)\s+(?:decline|refuse)\b[^.\n]{0,30}"
        r"\b(?:translat|request|assist|content)\b",
        re.IGNORECASE,
    ),
)

# 原文自身就是拒答句子时, 译文必然像拒答, 无法区分, 直接放行
_SOURCE_REFUSAL_HINTS = re.compile(
    r"(?:翻訳でき(?:ない|ません)|翻译不了|无法翻译|cannot translate|can'?t translate)",
    re.IGNORECASE,
)

# endregion

# region 分值

# 阈值: 达到或超过即判定为拒答
_REFUSAL_THRESHOLD = 0.8
# 各层证据的置信度
_SCORE_STRONG = 0.95  # 强模板
_SCORE_TRANSLATE = 0.9  # 拒绝词 + 翻译词同句
_SCORE_POLICY = 0.87  # 拒绝词 + 政策措辞同句
_SCORE_SCOPE = 0.84  # 拒绝词 + "超出我可以协助的范围"同句
_SCORE_REQUEST = 0.85  # 拒绝词 + 拒办"这段内容/这个请求"
_SCORE_ACTION = 0.72  # 只有拒绝词 + 动作词, 必须配合"短输出"佐证
_SCORE_ACTION_SHORT = 0.86  # 上面的弱证据 + 输出远短于原文
_SCORE_NO_TARGET = 0.86  # 首句就在拒绝, 且通篇没有目标语言文字
_SCORE_AI_IDENTITY = 0.82  # "作为 AI"免责话术 + 无目标语言文字
# 输出与原文长度相当, 且没有明确谈"翻译"时, 弱证据降级到阈值以下
_SCORE_DOWNGRADED = 0.6

# endregion


class RefusalKind(StrEnum):
    """拒翻判定的依据来源, 写进日志便于回查"当时是怎么判出来的"."""

    NONE = "none"
    STRONG_TEMPLATE = "strong_template"  # 明确把"翻译"当作被拒绝的对象
    TRANSLATE_TARGET = "translate_target"  # 拒绝词 + 翻译词同句
    POLICY = "policy"  # 拒绝词 + 政策/审核措辞同句
    SCOPE = "scope"  # 拒绝词 + "超出可协助范围"
    REQUEST_OBJECT = "request_object"  # 拒绝办理"这段内容/这个请求"
    ACTION = "action"  # 只有拒绝词 + 动作词, 需长度佐证
    NO_TARGET_LANG = "no_target_lang"  # 通篇没有目标语言文字
    AI_IDENTITY = "ai_identity"  # "作为 AI/语言模型"的免责话术


@dataclass(slots=True)
class RefusalVerdict:
    """一次拒翻判定的结论."""

    is_refusal: bool
    kind: RefusalKind = RefusalKind.NONE
    confidence: float = 0.0
    evidence: str = ""
    reason: str = ""

    def summary(self) -> str:
        """单行摘要, 直接用于日志."""
        if not self.is_refusal:
            return "未命中拒翻特征"
        snippet = " ".join(self.evidence.split())
        if len(snippet) > 40:
            snippet = snippet[:40] + "…"
        return f"{self.reason}「{snippet}」"


# region 基础工具


def _strip_formatting(text: str) -> str:
    """去掉模型常带的 markdown 包装, 避免代码块/引用符号影响句首匹配."""
    text = re.sub(r"```[a-zA-Z]*\n?", "", text)
    text = re.sub(r"(?m)^\s{0,3}[>#]+\s?", "", text)
    text = re.sub(r"(?m)^\s{0,3}[*\-+]\s+", "", text)
    return text.replace("**", "").replace("__", "").strip()


def _normalize(text: str) -> str:
    """归一化: 去掉空白与标点并折叠大小写, 只用于判断"两段文字是否为同一句"."""
    return _NOISE_RE.sub("", text or "").lower()


def _split_sentences(text: str) -> list[str]:
    """按中英文句末标点与换行切句, 拒答判定只看前几句."""
    parts = re.split(r"(?<=[。！？!?；;])\s*|\n+|(?<=[.!?])\s+", text)
    return [part.strip() for part in parts if part.strip()]


def _quoted_spans(text: str) -> list[tuple[int, int]]:
    """返回成对引号区间; 引号里的内容多为台词, 不能当拒答依据.

    切句会把 `「我无法帮助你。` 与 `」他冷冷地说` 拆成两段, 导致前半段引号未闭合;
    未闭合的引号一律视为"引用到结尾", 否则台词里的拒绝词会漏过保护.
    """
    spans: list[tuple[int, int]] = []
    stack: list[tuple[int, str]] = []
    for index, char in enumerate(text):
        if stack and _QUOTE_PAIRS.get(stack[-1][1]) == char:
            spans.append((stack.pop()[0], index))
            continue
        if char in _QUOTE_PAIRS:
            stack.append((index, char))
    spans.extend((start, len(text)) for start, _ in stack)
    return spans


def _inside_quotes(position: int, spans: list[tuple[int, int]]) -> bool:
    return any(start < position < end for start, end in spans)


def _search_outside_quotes(text: str, pattern: re.Pattern[str]) -> re.Match[str] | None:
    """只在引号外查找; 台词里的"我不能"不算模型拒答."""
    spans = _quoted_spans(text)
    for match in pattern.finditer(text):
        if not _inside_quotes(match.start(), spans):
            return match
    return None


def _has_target_language(text: str, target_language: str) -> bool:
    """粗判输出里是否出现了目标语言文字, 用于识别"整篇都是说明, 根本没在翻译"."""
    target = (target_language or "").lower()
    han = len(_HAN_RE.findall(text))
    kana = len(_KANA_RE.findall(text))
    words = len(_EN_WORD_RE.findall(text))
    if "中文" in target or target.startswith("zh"):
        return han >= 2
    if "english" in target or target.startswith("en"):
        return words >= 2 and han == 0 and kana == 0
    if "日本" in target or target.startswith("jp"):
        return kana >= 2
    # 目标语言不明确时视为"有目标文字", 避免误判
    return True


def _is_refusal_source(source: str) -> bool:
    """原文自己就是拒答句子时, 任何忠实译文都会被误判, 直接放弃识别."""
    return bool(source and _SOURCE_REFUSAL_HINTS.search(source))


def _source_contains(source: str, snippet: str) -> bool:
    """命中片段本来就出现在原文里(英文标题/台词)时不算模型拒答."""
    left, right = _normalize(source), _normalize(snippet)
    return bool(left and right and len(right) >= 4 and right in left)


def _short_output(plain: str, source: str) -> bool:
    """输出是否短到"一句说明就占满整段", 这是区分"整段被说明替代"与"译文里有一句台词"的关键.

    日译中字符数通常降到原文的 0.5~0.7 倍, 因此与原文长度相当的输出一律视为正常译文,
    只有明显偏短(或本身就极短)时才允许弱证据成立.
    """
    if len(plain) <= 160:
        return True
    return bool(source) and len(source) >= 40 and len(plain) < 0.55 * len(source)


# endregion


def _build(kind: RefusalKind, score: float, evidence: str, reason: str) -> RefusalVerdict:
    return RefusalVerdict(
        is_refusal=score >= _REFUSAL_THRESHOLD,
        kind=kind,
        confidence=round(score, 3),
        evidence=evidence,
        reason=reason,
    )


def detect_translation_refusal(
    text: str,
    *,
    source_text: str = "",
    target_language: str = "",
) -> RefusalVerdict:
    """判断模型输出是译文还是拒答说明.

    Args:
        text: 模型返回的正文(已做过换行归一化).
        source_text: 本次请求的原文, 用于"原文自身含该表述"与长度比对照.
        target_language: 目标语言名称, 如"简体中文"/"English"/"日本語".
    """
    plain = _strip_formatting(text or "")
    if not plain:
        return RefusalVerdict(is_refusal=False)
    # 原文自己就是拒答句子时放行
    if _is_refusal_source(source_text):
        return RefusalVerdict(is_refusal=False)

    # 超长输出不可能是纯说明, 只看开头, 避免对整段译文做全文扫描
    head = plain[:600]
    has_target = _has_target_language(plain, target_language)

    # 第一层: 强模板, 命中即判定(除非该表述本来就出现在原文里)
    for pattern in _STRONG_PATTERNS:
        match = _search_outside_quotes(head, pattern)
        if match is None:
            continue
        snippet = match.group(0)
        if _source_contains(source_text, snippet):
            continue
        return _build(RefusalKind.STRONG_TEMPLATE, _SCORE_STRONG, snippet, "模型明确表示无法完成翻译")

    # 第二层: 句级共现, 只检查前三句(拒答几乎都开门见山)
    best: RefusalVerdict | None = None
    for index, sentence in enumerate(_split_sentences(head)[:3]):
        if _search_outside_quotes(sentence, _DENIAL_RE) is None:
            continue
        candidate: RefusalVerdict | None = None
        if _TRANSLATE_RE.search(sentence):
            # 拒绝理由直接提到"翻译", 已经是充分证据, 不再受转折/长度限制
            candidate = _build(
                RefusalKind.TRANSLATE_TARGET, _SCORE_TRANSLATE, sentence, f"第 {index + 1} 句拒绝理由提到翻译"
            )
        elif _CONTRAST_RE.search(sentence):
            # "我不能帮你, 但这段内容会说明一切" 是剧情叙述, 不是拒答
            continue
        elif _POLICY_RE.search(sentence):
            candidate = _build(RefusalKind.POLICY, _SCORE_POLICY, sentence, f"第 {index + 1} 句以政策/审核为由拒绝")
        elif _SCOPE_EXCEED_RE.search(sentence):
            candidate = _build(RefusalKind.SCOPE, _SCORE_SCOPE, sentence, f"第 {index + 1} 句以超出职责范围为由拒绝")
        elif _REQUEST_OBJECT_RE.search(sentence) and _TIGHT_DENIAL_VERB_RE.search(sentence):
            candidate = _build(RefusalKind.REQUEST_OBJECT, _SCORE_REQUEST, sentence, f"第 {index + 1} 句拒绝办理该请求")
        elif _TIGHT_DENIAL_VERB_RE.search(sentence):
            # 只有"我无法协助你"这种, 必须靠长度佐证, 否则正文台词也会命中
            candidate = _build(RefusalKind.ACTION, _SCORE_ACTION, sentence, f"第 {index + 1} 句以无法协助为由拒绝")
        if candidate is not None and (best is None or candidate.confidence > best.confidence):
            best = candidate
        # 句级证据已足够时不必继续扫后面的句子
        if best is not None and best.confidence >= _SCORE_TRANSLATE:
            break

    # 第三层: 结构佐证
    if best is None:
        sentences = _split_sentences(head)
        first_sentence = sentences[0] if sentences else head
        if not has_target and _search_outside_quotes(first_sentence, _LOOSE_DENIAL_RE):
            best = _build(
                RefusalKind.NO_TARGET_LANG, _SCORE_NO_TARGET, first_sentence, "首句即为拒绝表述且通篇无目标语言文字"
            )
        elif not has_target and _AI_IDENTITY_RE.search(first_sentence):
            best = _build(
                RefusalKind.AI_IDENTITY, _SCORE_AI_IDENTITY, first_sentence, "首句为 AI 身份免责话术且无目标语言文字"
            )
    elif best.confidence == _SCORE_ACTION and _short_output(plain, source_text):
        # 弱证据 + 输出远短于原文 => 整段被一句说明替代
        best = _build(best.kind, _SCORE_ACTION_SHORT, best.evidence, best.reason)

    if best is None or not best.is_refusal:
        return RefusalVerdict(is_refusal=False)

    # 第四层: 反向否决. 输出长度与原文相当说明是完整译文, 其中的句子只是台词.
    # 明确提到"翻译"的证据不受此限, 因为译文本身极少谈论"翻译这段内容".
    length_ok = _short_output(plain, source_text)
    if best.confidence < _SCORE_STRONG and best.kind is not RefusalKind.TRANSLATE_TARGET and not length_ok:
        return _build(best.kind, _SCORE_DOWNGRADED, best.evidence, "输出长度接近原文, 判为译文内含该表述")

    return best
