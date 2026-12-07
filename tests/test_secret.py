import pytest

from mdcx.utils.secret import normalize_api_key, normalize_model_id


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # 换行 / 回车 / 制表符: 会触发 httpx LocalProtocolError(非法请求头)
        ("sk-abcdef\n", "sk-abcdef"),
        ("sk-abcdef\r\n", "sk-abcdef"),
        ("sk-abc\tdef", "sk-abcdef"),
        ("  sk-abcdef  ", "sk-abcdef"),
        # 全角空格与零宽字符
        ("sk-abc\u3000def", "sk-abcdef"),
        ("sk-abc\u200bdef", "sk-abcdef"),
        ("\ufeffsk-abcdef", "sk-abcdef"),
        # 引号包裹
        ('"sk-abcdef"', "sk-abcdef"),
        ("'sk-abcdef'", "sk-abcdef"),
        ("“sk-abcdef”", "sk-abcdef"),
        # 鉴权前缀: SDK 会自己拼 Bearer, 重复前缀会变 401
        ("Bearer sk-abcdef", "sk-abcdef"),
        ("bearer sk-abcdef", "sk-abcdef"),
        ("Bearer Bearer sk-abcdef", "sk-abcdef"),
        ("Authorization: Bearer sk-abcdef", "sk-abcdef"),
        ('Bearer "sk-abcdef"', "sk-abcdef"),
        # 整行赋值粘贴
        ("OPENAI_API_KEY=sk-abcdef", "sk-abcdef"),
        ("export DEEPSEEK_API_KEY=sk-abcdef", "sk-abcdef"),
        # base64 形式的 Key 自带 `=`, 不能被当成整行赋值误删
        ("AbCdEf123==", "AbCdEf123=="),
        ("QUJDRA==", "QUJDRA=="),
        ("sk-abc=", "sk-abc="),
        # 尾随分隔符
        ("sk-abcdef;", "sk-abcdef"),
        ("sk-abcdef，", "sk-abcdef"),
        # 正常输入不应被改动
        ("sk-0123456789abcdef0123456789abcdef", "sk-0123456789abcdef0123456789abcdef"),
        ("", ""),
    ],
)
def test_normalize_api_key(raw: str, expected: str) -> None:
    assert normalize_api_key(raw) == expected


def test_normalize_model_id_strips_whitespace_and_quotes() -> None:
    assert normalize_model_id(" deepseek-flash\n") == "deepseek-flash"
    assert normalize_model_id('"deepseek-flash"') == "deepseek-flash"


def test_translate_config_normalizes_pasted_values() -> None:
    """配置层必须把脏值归一, 否则脏值会被原样写回 config.json。"""
    from mdcx.config.models import TranslateConfig

    cfg = TranslateConfig(llm_key="Bearer sk-abcdef\r\n", llm_model=" deepseek-flash\n")
    assert cfg.llm_key == "sk-abcdef"
    assert cfg.llm_model == "deepseek-flash"


def test_llm_client_accepts_dirty_key_without_header_error() -> None:
    """带换行的 Key 不应在构造请求头时抛 LocalProtocolError。"""

    import httpx

    from mdcx.llm import LLMClient

    client = LLMClient(
        api_key="Bearer sk-abcdef\n",
        base_url=" https://api.deepseek.com/v1 ",
        timeout=httpx.Timeout(1.0),
        rate=(1, 1),
    )
    assert client.client.api_key == "sk-abcdef"
    assert str(client.client.base_url).rstrip("/") == "https://api.deepseek.com/v1"
