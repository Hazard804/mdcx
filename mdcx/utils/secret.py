"""凭据类字段的归一化工具.

从网页、聊天记录、配置文件里复制 Key 时, 经常连引号、换行、`Bearer ` 前缀一起带上.
这些垃圾字符会直接破坏请求头构造, 表现为
`LocalProtocolError: Illegal header value b'Bearer sk-...\\n'`,
或鉴权时被重复拼成 `Bearer Bearer sk-...`, 而日志往往只显示"网络连接失败".
统一在这里收敛成标准形态, 调用方不再各自处理.
"""

from __future__ import annotations

import re

# 零宽字符与软连字符: 从网页复制时常见, 肉眼不可见但会让 Key 校验失败
_INVISIBLE = re.compile(r"[\u00ad\u200b-\u200f\u2028\u2029\u2060\ufeff]")

# `export KEY=xxx` 的 shell 前缀, 需在去空白之前处理
_EXPORT_PREFIX = re.compile(r"^\s*export\s+", re.IGNORECASE)

# 整行赋值的左边必须是全大写下划线变量名(如 `OPENAI_API_KEY=`).
# 不能放宽成 `^\w+=`: base64 形式的 Key(如 `AbCdEf==`)本身就含 `=`, 会被误删.
_ENV_ASSIGN = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\s*=\s*")

# `Authorization: Bearer xxx` / `Bearer xxx` / `bearer:xxx`
_AUTH_PREFIX = re.compile(r"^(?:authorization\s*:\s*)?(?:bearer|basic|token)\s*:?\s*", re.IGNORECASE)

# 首尾可能带上的引号与分隔符
_QUOTES = "\"'`“”‘’「」『』"
_TRAILING = ";,，；、"


def normalize_api_key(value: str) -> str:
    """把粘贴来的 Key 归一为标准形态: 只有密钥本体.

    处理项: 所有空白(含 \\r\\n\\t 与全角空格) → 零宽字符 → 首尾引号
    → `KEY=` 形式的前缀 → `Bearer` 之类的鉴权前缀 → 尾随分号逗号.
    """
    text = _INVISIBLE.sub("", value)
    text = _EXPORT_PREFIX.sub("", text)
    # 去掉所有空白, 而不是只 strip 首尾: 中间断行同样会污染请求头
    text = "".join(text.split())
    text = text.strip(_QUOTES)
    text = _ENV_ASSIGN.sub("", text)
    # 前缀可能叠了多层(如 `Bearer Bearer sk-x`), 循环剥到稳定为止
    for _ in range(3):
        stripped = _AUTH_PREFIX.sub("", text).strip(_QUOTES)
        if stripped == text:
            break
        text = stripped
    return text.strip(_QUOTES).strip(_TRAILING)


def normalize_model_id(value: str) -> str:
    """模型 ID 只允许单行 token: 去掉空白、零宽字符与引号, 不改大小写."""
    return normalize_api_key(value)
