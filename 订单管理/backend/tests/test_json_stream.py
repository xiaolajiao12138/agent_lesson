import json

from app.services.json_stream import partial_message


def test_partial_json_message_decodes_quotes_unicode_and_newlines():
    text = '你好\n"测试"🙂'
    raw = json.dumps({"route": "answer", "message": text, "order_id": None}, ensure_ascii=True)
    previous = ""
    for length in range(1, len(raw) + 1):
        result = partial_message(raw[:length])
        if result is not None:
            assert text.startswith(result)
            assert result.startswith(previous)
            previous = result
    assert previous == text


def test_tool_parameters_are_not_mistaken_for_the_message_field():
    assert partial_message('{"route":"answer","order_id":null}') is None
    assert partial_message('{"content":{"message":"工具中的文字"}}') is None
