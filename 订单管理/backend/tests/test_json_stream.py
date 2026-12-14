r"""流式 JSON 增量解析器（`partial_message`）的纯单元测试。

- **作用是什么**：
  当大模型以 JSON Mode 流式输出 `{"route":"answer","message":"...","order_id":null}` 时，
  后端需要在 JSON 尚未闭合前就实时把顶层 `message` 字段里已经吐出的文本增量推送给前端。
  本文件专门验证 `partial_message()` 在逐字节截断输入下能否正确解码转义字符、Unicode/Emoji
  与换行符，并且不会把嵌套对象里的同名 `"message"` 键误当成最终回复正文。
- **类似的方法 / 替代方案**：
  1. 在完整的 SSE 端到端流式测试（`test_agent_stream.py`）中通过分片 `FakeStream` 间接测试。
  2. 只抽样测试几个固定截断点（如半个 JSON、完整 JSON）而非逐字符穷举。
- **为什么要用这个方法**：
  流式 JSON 解析最容易在“转义序列被拦腰截断”（如 `\n`、`\"`、`\u4f60`、代理对 Emoji）时
  吐出乱码或崩溃。用纯单元测试做**逐字符前缀穷举**（1 到 `len(raw)`），执行时间极短却能
  百分之百覆盖每一个可能的网络分片切分点，比端到端 SSE 测试定位 Bug 更精准。
"""

import json

from app.services.json_stream import partial_message


def test_partial_json_message_decodes_quotes_unicode_and_newlines():
    r"""验证逐字符喂入含换行、引号、中文 Unicode 转义和 Emoji 的 JSON 片段时解码始终单调正确。

    - **作用是什么**：
      将包含中文、换行符 `\n`、双引号 `"` 和 Emoji `🙂` 的回复序列化为纯 ASCII 转义的 JSON
      （`ensure_ascii=True` 会产生 `\uXXXX` 及 UTF-16 代理对），然后按长度 `1..len(raw)` 逐步喂给
      `partial_message`，断言每次解析出的文本既必须是目标文本的前缀，又必须单调递增不回退，
      且全部喂完后与原文本完全一致。
    - **类似的方法 / 替代方案**：
      - 手工构造几个固定字符串切片（如 `raw[:10]`、`raw[:20]`）分别断言（容易漏掉刚好切在
        `\u` 中间或代理对中间的致命边界）。
      - 使用 `Hypothesis` 随机切分分片（结果不如全前缀穷举确定）。
    - **为什么要用这个方法**：
      全长度前缀循环属于确定性的穷举边界测试，能确保哪怕网络包在任何单字节位置切开
      `\\n`、`\\"` 或 `\\ud83d\\ude42`，流式解析器都不会吐出半截转义符或非法字符。
    """
    text = '你好\n"测试"🙂'
    # 强制 ensure_ascii=True，制造出 \u4f60、\ud83d\ude42 等多字节转义序列以压力测试流式状态机
    raw = json.dumps({"route": "answer", "message": text, "order_id": None}, ensure_ascii=True)
    previous = ""
    # 模拟最严苛的逐字符到达场景：每多收到 1 个字符就尝试提取当前已解码的 message 正文
    for length in range(1, len(raw) + 1):
        result = partial_message(raw[:length])
        if result is not None:
            # 已提取的文本必须是最终完整文本的合法前缀（不能出现错字或未解码转义符）
            assert text.startswith(result)
            # 随着输入增长，已输出的正文只能追加、绝不能回退或改写前面已推送给前端的字
            assert result.startswith(previous)
            previous = result
    assert previous == text


def test_tool_parameters_are_not_mistaken_for_the_message_field():
    """验证缺少顶层 `message` 字段或仅在嵌套对象中出现 `message` 时不会被误提取。

    - **作用是什么**：
      确保当 JSON 仅包含元信息（无 `message`）或嵌套结构（如 `{"content":{"message":"..."}}`）时，
      `partial_message` 返回 `None`，避免把工具参数或嵌套内部字段错误当作客服回复推给用户。
    - **类似的方法 / 替代方案**：
      使用 `@pytest.mark.parametrize` 传入多组不含顶层 `message` 的 JSON 样例。
    - **为什么要用这个方法**：
      此处仅有两条非常直观的反例，直接并排断言最简洁明了，一目了然地交代了“只认 JSON 顶层
      `message` 字段”的协议边界。
    """
    assert partial_message('{"route":"answer","order_id":null}') is None
    assert partial_message('{"content":{"message":"工具中的文字"}}') is None
