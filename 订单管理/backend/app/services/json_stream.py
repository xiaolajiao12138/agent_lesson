"""从尚未收齐的 JSON 对象中提取 message 字符串，不向页面发送原始 JSON。"""

import json

from ..schemas.agent import AgentResult, StreamAnswerMetadata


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



class StreamAnswerParser:
    """解析一轮模型正文，并校验最终回答。"""

    def __init__(self, visible_ids: set[str], answering_tickets: bool):
        self.visible_ids = visible_ids
        self.answering_tickets = answering_tickets
        self.raw_output = ""
        self.header = ""
        self.text = ""
        self.metadata: StreamAnswerMetadata | None = None
        self.json_mode = False

    @property
    def has_answer(self) -> bool:
        return self.metadata is not None or self.json_mode

    def feed(self, fragment: str) -> str:
        self.raw_output += fragment
        if len(self.raw_output) > 20000:
            raise ValueError("回答过长")
        decoded = partial_message(self.raw_output)
        if decoded is not None:
            self.json_mode = True
            fragment = decoded[len(self.text) :]
            if len(decoded) > 2000:
                raise ValueError("回答正文过长")
            self.text = decoded
            return fragment
        if self.json_mode:
            return ""
        if self.answering_tickets and self.raw_output.strip() and not self.raw_output.lstrip().startswith("{"):
            # 工单查询的响应元数据已确定，兼容模型直接输出正文。
            self.metadata = StreamAnswerMetadata(route="answer", order_id=None)
            fragment = self.raw_output[len(self.text) :]
        if self.metadata is None:
            self.header = (self.header + fragment).lstrip("\r\n")
            if "\n" not in self.header:
                if len(self.header) > 512:
                    raise ValueError("回答元信息过长")
                return ""
            first_line, fragment = self.header.split("\n", 1)
            try:
                self.metadata = StreamAnswerMetadata.model_validate_json(first_line)
            except ValueError:
                # 完整 JSON 对象可以跨行；等待 message 字段及最终 JSON 校验。
                if first_line.lstrip().startswith("{"):
                    return ""
                raise
            if (
                self.metadata.order_id is not None
                and self.metadata.order_id not in self.visible_ids
            ):
                raise ValueError("未经核实的订单")
        if len(self.text) + len(fragment) > 2000:
            raise ValueError("回答正文过长")
        self.text += fragment
        return fragment

    def finish(self, finish_reason: str | None) -> AgentResult:
        if finish_reason != "stop":
            raise ValueError("模型未返回有效答案")
        if self.json_mode or (self.metadata is None and self.raw_output.lstrip().startswith("{")):
            result = AgentResult.model_validate_json(self.raw_output)
            if result.order_id is not None and result.order_id not in self.visible_ids:
                raise ValueError("未经核实的订单")
        elif self.metadata is not None:
            result = AgentResult(message=self.text, **self.metadata.model_dump())
        else:
            raise ValueError("模型未返回有效答案")
        if self.answering_tickets:
            result = AgentResult(route="answer", order_id=None, message=result.message)
        return result
