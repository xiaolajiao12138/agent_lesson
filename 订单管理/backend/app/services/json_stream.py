"""从尚未收齐的 JSON 对象中提取 message 字符串，不向页面发送原始 JSON。"""

import json

from ..schemas.agent import AgentResult, StreamAnswerMetadata


def partial_message(raw: str) -> str | None:
    """从尚未接收完整的 JSON 流字符串中，安全提取已生成的 message 字段正文。

    为什么不能等完整 JSON 收完再 json.loads，而要自己逐字符扫描：
    - 等收完再解析会失去流式打字机效果，用户必须干等模型全部生成完毕才能看到第一个字；
    - 如果直接把原始 chunk 推给前端，用户会在聊天框里看到 `{"route":"answer","message":"...` 这种 JSON 源码。
    - 遇到未结束的转义序列（如半截 `\\uD83D` 表情代理对）时暂停在 safe_end，避免把非法字符或乱码推给浏览器。
    """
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
    """解析一轮模型正文，并在流式阶段与结束阶段做格式、长度与订单权限校验。"""

    def __init__(self, visible_ids: set[str], answering_tickets: bool):
        # visible_ids：本会话经工具核实的真实订单 ID 白名单；不校验的话模型可能编造/越权返回他人 order_id。
        self.visible_ids = visible_ids
        # answering_tickets：工单查询场景的宽松开关；为 True 时即使模型不包 JSON 直接输出纯文本也能正常解析，
        # 且最终强制收口为 route="answer", order_id=None（防止工单查询误触发转人工或误填订单 ID）。
        self.answering_tickets = answering_tickets
        self.raw_output = ""
        self.header = ""
        self.text = ""
        self.metadata: StreamAnswerMetadata | None = None
        self.json_mode = False

    @property
    def has_answer(self) -> bool:
        """标记本轮是否已经开始解析出正文/JSON，用来拦截“同轮既吐正文又调工具”的异常输出。"""
        return self.metadata is not None or self.json_mode

    def feed(self, fragment: str) -> str:
        """喂入模型新吐出的一小段文本，返回可以安全推送给前端展示的增量正文。"""
        self.raw_output += fragment
        # 限制原始输出总长度 20000 字符：防止模型陷入复读机死循环撑爆内存。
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
            # 工单查询的响应元数据已确定，兼容模型直接输出正文；不加此兜底的话模型输出纯文本会直接报错。
            self.metadata = StreamAnswerMetadata(route="answer", order_id=None)
            fragment = self.raw_output[len(self.text) :]
        if self.metadata is None:
            self.header = (self.header + fragment).lstrip("\r\n")
            if "\n" not in self.header:
                # 限制首行元信息不超过 512 字符：如果模型一直在吐非 JSON 长文本且不换行，尽早熔断报错。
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
        """流结束后做最终完整性校验并返回结构化 AgentResult。

        为什么必须检查 finish_reason == "stop"：
        - 如果模型因为达到 max_tokens（length）或内容审查被截断，JSON 或回答可能是不完整的；
        - 不校验的话会把被腰斩的残缺回答当成正常结果存库并返回给用户。
        """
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
