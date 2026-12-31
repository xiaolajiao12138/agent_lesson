"""统一 Token 估算服务：支持精确 Tokenizer 优先探测与面向中英/JSON 校准的保守估算回退。

【设计说明】
1. 为什么不能直接用 `len(text)`（字符串字符长度）当作 Token 数：
   - 在主流大模型 BPE 分词器（如 Qwen / GPT `cl100k_base`）中，1 个常见汉字往往占 1~2 个 Token（高频词组约 0.7~0.85 Token/字），
     而 1 个英文单词（4~5 个字母）通常只占 1 个 Token，但 JSON 转义符、引号、大括号及 Emoji 的单字符 Token 密度远高于普通英文；
   - 直接用 `len(text)` 会导致纯英文/JSON 严重高估、特殊符号与多字节字符严重低估。
2. 双模式策略：
   - 若环境中安装了 `tiktoken`，优先加载 `cl100k_base` 词表做真实 BPE 切分计数；
   - 若未安装 `tiktoken`（保持轻量零强依赖）或使用兼容接口的国产模型（如通义千问 `qwen-plus`），
     自动启用保守分段词法估算器（`is_estimated = True`），对汉字、ASCII 词块、JSON 结构符号、Emoji 及 Chat 协议头分别加权并预留约 12% 安全余量，宁可略微高估提前触发摘要，绝不低估导致上游报 Context Length Exceeded。
"""

import json
import math
import re
from typing import Any

try:
    import tiktoken  # type: ignore[import-not-found]

    _ENCODING = tiktoken.get_encoding("cl100k_base")
except Exception:  # pragma: no cover - 当前默认环境未安装 tiktoken，走校准保守估算
    _ENCODING = None

_CJK_RE = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")
_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_ASCII_PUNCT_RE = re.compile(r"[^\w\s]", re.ASCII)


def is_exact_tokenizer() -> bool:
    """返回当前是否使用了精确 BPE 分词器（False 表示使用保守词法估算方案）。"""
    return _ENCODING is not None


def estimate_text_tokens(text: str) -> int:
    """估算单段文本占用的 Token 数（保守向上取整）。"""
    if not text:
        return 0
    if _ENCODING is not None:
        return len(_ENCODING.encode(text))

    cjk_count = len(_CJK_RE.findall(text))
    # 剥离 CJK 后统计 ASCII 词块与 JSON/标点符号
    without_cjk = _CJK_RE.sub(" ", text)
    ascii_word_tokens = sum(
        max(1, math.ceil(len(match.group(0)) / 3.5))
        for match in _ASCII_WORD_RE.finditer(without_cjk)
    )
    without_words = _ASCII_WORD_RE.sub(" ", without_cjk)
    punct_count = len(_ASCII_PUNCT_RE.findall(without_words))
    other_non_space = sum(
        1 for ch in _ASCII_PUNCT_RE.sub("", without_words) if not ch.isspace()
    )

    # 保守加权：汉字/全角标点按 0.9 token 计、每 2 个 JSON/ASCII 标点计 1 token、Emoji/罕见字符按 2 token 计
    raw_tokens = (
        cjk_count * 0.9
        + ascii_word_tokens
        + (punct_count * 0.55)
        + (other_non_space * 2.0)
    )
    # 乘以 1.10 保守安全系数并向上取整，兼容不同模型（如 Qwen / DeepSeek / OpenAI）分词差异
    return max(1, math.ceil(raw_tokens * 1.10))


def estimate_message_tokens(message: dict[str, Any]) -> int:
    """估算单条 OpenAI Chat Completions 格式消息（含 `tool_calls` 与 `tool_call_id`）的 Token 数。"""
    # 每条消息固定包含 <|im_start|>role\n ... <|im_end|>\n 等协议帧开销约 4 tokens
    total = 4
    role = str(message.get("role") or "")
    if role:
        total += 1
    content = message.get("content")
    if isinstance(content, str) and content:
        total += estimate_text_tokens(content)
    elif content is not None and not isinstance(content, str):
        total += estimate_text_tokens(json.dumps(content, ensure_ascii=False))

    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        for call in tool_calls:
            total += 8  # tool_call 结构封装开销
            if isinstance(call, dict):
                total += estimate_text_tokens(str(call.get("id") or ""))
                fn = call.get("function")
                if isinstance(fn, dict):
                    total += estimate_text_tokens(str(fn.get("name") or ""))
                    total += estimate_text_tokens(str(fn.get("arguments") or ""))

    tool_call_id = message.get("tool_call_id")
    if isinstance(tool_call_id, str) and tool_call_id:
        total += 2 + estimate_text_tokens(tool_call_id)
    return total


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    """估算整个消息列表的输入 Token 总数。"""
    if not messages:
        return 0
    # 末尾额外 +3 为 assistant 回复起始引导标记开销
    return 3 + sum(estimate_message_tokens(msg) for msg in messages)


def estimate_tools_tokens(tools: list[dict[str, Any]] | None) -> int:
    """估算 Function Calling 工具定义列表（Tools JSON Schema）注入系统提示所占用的 Token 数。"""
    if not tools:
        return 0
    serialized = json.dumps(tools, ensure_ascii=False)
    # +16 为模型底层 Function Calling 协议说明固定前缀开销
    return 16 + estimate_text_tokens(serialized)
