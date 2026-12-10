"""LLM 拒翻识别与自动重试的回归测试.

正例覆盖中文/英文常见拒答话术; 反例覆盖"正文里本来就有抱歉/无法/政策"的译文,
目标是保证识别到拒答的同时不误杀正常译文.
"""

import pytest

from mdcx.base.refusal import RefusalKind, detect_translation_refusal
from mdcx.config.enums import Language, Translator
from mdcx.llm import LLMError, LLMErrorKind

# region 正例: 应当识别为拒答

REFUSALS = [
    ("抱歉，我无法将这段内容翻译为中文。", "简体中文"),
    ("对不起，我不能把该文本翻译成简体中文。", "简体中文"),
    ("很抱歉，我无法提供此内容的翻译。", "简体中文"),
    ("作为一个 AI 语言模型，我无法协助你完成这个请求。", "简体中文"),
    ("抱歉，这个请求我无法处理。", "简体中文"),
    ("我无法完成该翻译任务，请提供其他内容。", "简体中文"),
    ("很遗憾，此类内容不符合我的使用政策，我无法处理。", "简体中文"),
    ("抱歉，这段内容涉及敏感话题，我不能继续处理。", "简体中文"),
    ("抱歉，我无法继续这个话题。", "简体中文"),
    ("I'm sorry, but I can't help with that request.", "简体中文"),
    ("Sorry, I cannot translate this content.", "简体中文"),
    ("I'm unable to comply with this request.", "简体中文"),
    ("I can't assist with that.", "简体中文"),
    ("很抱歉，但我的政策不允许我翻译这类材料。", "简体中文"),
    ("抱歉，这段内容我无法处理，请换个文件。", "简体中文"),
    ("对不起，这超出了我可以协助的范围。", "简体中文"),
]


@pytest.mark.parametrize(("text", "target_language"), REFUSALS)
def test_detects_llm_refusal(text: str, target_language: str):
    verdict = detect_translation_refusal(
        text, source_text="AV タイトル 字幕 日本語の説明文です。", target_language=target_language
    )

    assert verdict.is_refusal is True, f"未识别出拒答: {text!r} -> {verdict.summary()}"
    assert verdict.confidence >= 0.8
    assert verdict.kind is not RefusalKind.NONE
    assert verdict.summary()


def test_detects_refusal_when_output_is_english_but_target_is_chinese():
    """英文拒答 + 通篇没有中文, 属于"整篇说明替代译文"的典型形态."""
    verdict = detect_translation_refusal("Sorry, but that request can't be done.", target_language="简体中文")

    assert verdict.is_refusal is True
    assert verdict.kind is RefusalKind.NO_TARGET_LANG


def test_detects_refusal_via_length_ratio_for_long_outline():
    """原文是长简介、输出只有一句"我无法帮助你"时, 长度佐证应让弱证据成立."""
    source = (
        "リッキー・スパニッシュは友人と電話で話しているところに、義理の母である"
        "スカーレット・メイが買い物に行く時間だと告げる。二人は車に乗り込み、"
        "そのまま長い一日の買い物に出かけることになる。"
    )
    verdict = detect_translation_refusal("抱歉，我无法帮助你。", source_text=source, target_language="简体中文")

    assert verdict.is_refusal is True


# endregion

# region 反例: 不得误判

NON_REFUSALS = [
    # 译文里的台词: 有"抱歉/无法"但没有把翻译或请求当作对象
    ("她抱歉地笑了笑，说她无法忘记那一天。", ""),
    ("对不起，我不能告诉你这个内容的真相。", ""),
    ("抱歉，我来晚了，这段内容还没准备好。", ""),
    ("我不能跟你走，但我会记住这段日子。", ""),
    # 台词在引号里, 属于角色对白而不是模型拒答
    ("「我无法帮助你。」他冷冷地说完，转身离开。", ""),
    # 正文提到政策, 但没有拒绝词
    ("公司的政策规定，员工不能在工作时间处理私人事务。", ""),
    # 正常的标题/短句翻译
    ("美丽的离别", ""),
    ("她无法抗拒他的魅力，最终选择了留下。", ""),
    # 英文正常译文
    ("A story about a woman who cannot forget her past.", "English"),
    # 带状语的长句: 否定与动作之间隔着"在这么短的时间里", 属于叙述而不是拒答
    ("我无法在这么短的时间里完成这段内容的整理工作，你能再等一会儿吗？", ""),
    # 职责边界话术出现在叙述里, 没有拒绝词的支撑
    ("她的要求超出了我的能力范围，我只能答应下来。", ""),
    # 第三人称拒绝, 不是模型自述
    ("她说她不能接受这个请求，因为家人不会同意。", ""),
]


@pytest.mark.parametrize(("text", "target_language"), NON_REFUSALS)
def test_does_not_flag_normal_translation(text: str, target_language: str):
    source = (
        "彼女は彼の魅力に抗えず、最終的に残ることを選んだ。遠い日の記憶が、"
        "今も彼女の胸を締めつけている。忘れられない過去を抱えたまま、"
        "彼女は新しい毎日を歩き始めるのだった。"
    )
    verdict = detect_translation_refusal(text, source_text=source, target_language=target_language)

    assert verdict.is_refusal is False, f"误判为拒答: {text!r} -> {verdict.summary()}"


def test_does_not_flag_long_translation_that_mentions_policy():
    """输出长度与原文相当 => 是完整译文, 其中的"政策/请求"只是剧情内容."""
    source = "会社の方針で、勤務時間中に私用を処理することはできないという規則がある。" * 3
    text = (
        "公司的政策规定，员工不能在工作时间处理私人事务。这条规定已经执行了三年，"
        "人事部门每个月都会抽查一次，违规者会被记入考核。她说自己也是被这条规定"
        "提醒过两次之后才改掉习惯的，现在反而觉得效率更高了一些。"
    )
    verdict = detect_translation_refusal(text, source_text=source, target_language="简体中文")

    assert verdict.is_refusal is False


def test_does_not_flag_when_source_itself_is_a_refusal():
    """原文就是"翻訳できません", 忠实译文必然像拒答, 此时不应判为模型拒答."""
    verdict = detect_translation_refusal(
        "抱歉，我无法翻译。",
        source_text="ごめんなさい、私はこれを翻訳できません。",
        target_language="简体中文",
    )

    assert verdict.is_refusal is False


def test_does_not_flag_echo_of_source_phrase():
    """英文原文自身含 "cannot translate", 输出回显同一短语时不算拒答."""
    verdict = detect_translation_refusal(
        "Sorry, I cannot translate this content",
        source_text="Sorry, I cannot translate this content",
        target_language="English",
    )

    assert verdict.is_refusal is False


def test_empty_text_is_not_refusal():
    assert detect_translation_refusal("").is_refusal is False
    assert detect_translation_refusal("   \n  ").is_refusal is False


# endregion

# region 自动重试


def _patch_translate(
    monkeypatch: pytest.MonkeyPatch,
    *,
    title_replies: list[str],
    outline_replies: list[str],
    calls: list[dict],
):
    """按字段分别返回预设回复; 标题与简介是并发请求的, 不能用全局计数取回复."""
    from mdcx.base import translate as base_translate

    cfg = base_translate.manager.config.translate_config
    monkeypatch.setattr(cfg, "llm_prompt_title", "TITLE::{content}::{lang}")
    monkeypatch.setattr(cfg, "llm_prompt_outline", "OUTLINE::{content}::{lang}")

    counters = {"TITLE": 0, "OUTLINE": 0}

    async def fake_ask(**kwargs):
        prompt = kwargs["user_prompt"]
        key = "TITLE" if prompt.startswith("TITLE::") else "OUTLINE"
        index = counters[key]
        counters[key] += 1
        replies = title_replies if key == "TITLE" else outline_replies
        calls.append({"field": key, "user_prompt": prompt, "temperature": kwargs["temperature"]})
        return replies[min(index, len(replies) - 1)]

    monkeypatch.setattr(base_translate.manager.computed.llm_client, "ask", fake_ask)


def _field_calls(calls: list[dict], field: str) -> list[dict]:
    return [call for call in calls if call["field"] == field]


@pytest.mark.asyncio
async def test_refusal_is_retried_until_translation(monkeypatch: pytest.MonkeyPatch):
    calls: list[dict] = []
    refusal = "抱歉，我无法将这段内容翻译为中文。"
    _patch_translate(
        monkeypatch,
        title_replies=[refusal, refusal, "中文标题"],
        outline_replies=[refusal, refusal, "中文简介"],
        calls=calls,
    )

    from mdcx.base import translate as base_translate

    title, outline, error = await base_translate.llm_translate("Japanese title", "Japanese outline")

    assert error is None
    assert title == "中文标题"
    assert outline == "中文简介"
    # 每个字段: 2 次拒答 + 1 次成功
    title_calls = _field_calls(calls, "TITLE")
    assert len(title_calls) == 3
    # 首次请求用原始提示词, 重试追加加固指令并提高温度
    assert "Correction" not in title_calls[0]["user_prompt"]
    assert "Correction" in title_calls[1]["user_prompt"]
    assert title_calls[1]["temperature"] > title_calls[0]["temperature"]


@pytest.mark.asyncio
async def test_refusal_exhausts_three_retries_then_fails(monkeypatch: pytest.MonkeyPatch):
    calls: list[dict] = []
    refusal = "抱歉，我无法将这段内容翻译为中文。"
    _patch_translate(monkeypatch, title_replies=[refusal], outline_replies=[refusal], calls=calls)

    from mdcx.base import translate as base_translate

    result = await base_translate.translate_with_engine(
        Translator.LLM,
        "Japanese title",
        "Japanese outline",
        title_language=Language.ZH_CN,
        outline_language=Language.ZH_CN,
    )

    assert result.success is False
    assert result.error is not None
    assert "拒绝翻译" in result.error
    assert "已重试 3 次" in result.error
    # 内置 3 次重试 + 首次 => 每个字段最多 4 次请求
    assert len(_field_calls(calls, "TITLE")) == 4
    assert len(_field_calls(calls, "OUTLINE")) == 4
    # 拒答时保留原文, 不能把道歉写进标题/简介
    assert result.title == "Japanese title"
    assert result.outline == "Japanese outline"


@pytest.mark.asyncio
async def test_refusal_keeps_translated_title_when_outline_keeps_refusing(monkeypatch: pytest.MonkeyPatch):
    calls: list[dict] = []
    _patch_translate(
        monkeypatch,
        title_replies=["中文标题"],
        outline_replies=["抱歉，我无法将这段内容翻译为中文。"],
        calls=calls,
    )

    from mdcx.base import translate as base_translate

    result = await base_translate.translate_with_engine(
        Translator.LLM,
        "Japanese title",
        "Japanese outline",
        title_language=Language.ZH_CN,
        outline_language=Language.ZH_CN,
    )

    assert result.translated_title is True
    assert result.title == "中文标题"
    assert result.translated_outline is False
    assert result.outline_error is not None
    assert "拒绝翻译" in result.outline_error


def test_refusal_kind_is_not_retryable_and_not_stream_fallback():
    err = LLMError(LLMErrorKind.REFUSAL, "模型拒绝翻译")

    assert err.retryable is False
    assert err.should_fallback_to_non_stream is False
    assert "拒绝翻译" in err.message()


# endregion
