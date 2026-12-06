"""从尚未收齐的 JSON 对象中提取 message 字符串，不向页面发送原始 JSON。"""

import json


def partial_message(raw: str) -> str | None:
    decoder = json.JSONDecoder()
    raw = raw.lstrip()
    if not raw.startswith("{"):
        return None
    position = 1
    while position < len(raw):
        while position < len(raw) and (raw[position].isspace() or raw[position] == ","):
            position += 1
        try:
            key, end = decoder.raw_decode(raw, position)
        except ValueError:
            return None
        position = end
        while position < len(raw) and raw[position].isspace():
            position += 1
        if position >= len(raw) or raw[position] != ":":
            return None
        position += 1
        while position < len(raw) and raw[position].isspace():
            position += 1
        if key != "message":
            try:
                _, position = decoder.raw_decode(raw, position)
            except ValueError:
                return None
            continue
        if position >= len(raw) or raw[position] != '"':
            return None
        start = position
        position += 1
        safe_end = position
        while position < len(raw):
            char = raw[position]
            if char == '"':
                return json.loads(raw[start:position + 1])
            if char == "\\":
                if position + 1 >= len(raw):
                    break
                if raw[position + 1] == "u":
                    if position + 6 > len(raw):
                        break
                    code = int(raw[position + 2:position + 6], 16)
                    length = 6
                    if 0xD800 <= code <= 0xDBFF:
                        if position + 12 > len(raw):
                            break
                        length = 12  # 等待完整的 UTF-16 代理对，避免把半个表情字符推给浏览器。
                    position += length
                else:
                    position += 2
            else:
                position += 1
            safe_end = position
        return json.loads(raw[start:safe_end] + '"')
    return None
