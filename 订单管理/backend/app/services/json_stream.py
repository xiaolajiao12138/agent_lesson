r"""增量 JSON 流式解析器：在结构化 JSON 尚未接收完毕时，安全实时提取 `message` 正文并执行终态校验。

【模块作用】
解决 AI Agent 工程中一个非常经典的矛盾——“结构化输出”与“低延迟流式打字机体验”的冲突：
- 后端需要大模型输出结构化 JSON（`{"route": "answer"|"transfer", "order_id": ... , "message": "..."}`），
  这样才能准确控制前端是否展示“转人工/提交工单”按钮以及关联哪笔真实订单；
- 但如果直接把模型流式吐出的字符原样推送给前端，用户会在聊天框看到 `{"route":"answer","message":"...` 这类 JSON 源码；
- 如果等整个 JSON 全部生成完毕再 `json.loads()`，用户又必须干等好几秒才能看到第一个字（TTFT 极差）。

本模块提供两大核心组件来完美化解上述矛盾：
1. `partial_message(raw)`：基于字符级指针扫描的轻量状态机，从尚未收齐的半截 JSON 字符串中，
   安全提取截至当前位置已完整闭合的 `message` 字符串内容（正确处理 `\"`、`\\`、`\n`、`\uXXXX` 以及 UTF-16 Emoji 代理对）。
2. `StreamAnswerParser`：有状态的单轮响应解析器，串联流式增量提取（`feed`）与流结束强校验（`finish`），
   同时执行长度防爆熔断、订单 ID 权限白名单校验，并兼容标准 JSON、两段式“首行元数据 + 正文”以及工单查询纯文本兜底。

【类似的方法 / 替代方案】
1. 方案 A（当前采用）：Python 标准库 `json.JSONDecoder.raw_decode` 跳过前置字段 + 字符级状态机扫描 `message` 字符串。
2. 方案 B（全量缓冲后解析）：把所有 chunk 拼接完，流结束后再一次性 `json.loads()`。
   - 缺点：彻底丧失流式体验，长回答的首字延迟（TTFT）等同于整轮生成耗时。
3. 方案 C（第三方增量/容错 JSON 库）：使用 `ijson`、`partial-json-parser`、`jiter` 或 `pydantic-core` 部分解析模式。
   - 优缺点：适合解析任意深层嵌套的复杂 JSON；但会引入额外第三方依赖，且部分容错补全库在遇到半截 `\u` 转义或
     UTF-16 代理对时可能产生临时乱码或解析回退抖动，不利于前端纯增量拼接。
4. 方案 D（正则表达式提取，如 `r'"message"\s*:\s*"(.*)'`）：
   - 缺点：极度脆弱！正文里一旦出现转义引号 `\"`、反斜杠 `\\`、换行 `\n` 或字段值本身包含 `"message"` 字样就会截断错乱。
5. 方案 E（自定义分隔符 / 两段式协议，如首行 JSON 元数据 + 换行 + 纯文本正文，或 `<meta>...</meta><text>...`）：
   - 优缺点：流式提取极简单（本文件的 `StreamAnswerParser` 也保留了对“首行元数据 + 换行 + 正文”的兼容），
     但在使用 OpenAI `response_format={"type": "json_object"}` 时，模型只能输出单个标准 JSON 对象，此时必须依赖本模块的增量 JSON 提取。

【为什么要用这个方法】
1. 零第三方依赖、极致轻量与透明：仅用标准库 `json` 与约 60 行状态机代码，清晰展示 JSON 词法扫描、转义处理与 Unicode 代理对边界，
   既有极高学习价值，又完全可控、易于编写边界单元测试。
2. 严格单调递增、零乱码抖动：通过 `safe_end` 指针把半截转义序列（如只收到 `\` 或只收到高代理 `\uD83D`）留在缓冲区，
   直到凑齐完整字符才交给 `json.loads()` 反转义，确保 `decoded[len(self.text):]` 每次吐出的都是合法 UTF-8 增量切片。
"""

import json

from ..schemas.agent import AgentResult, StreamAnswerMetadata


def partial_message(raw: str) -> str | None:
    r"""从尚未接收完整的 JSON 对象流字符串中，安全提取已生成的 `message` 字段正文。

    【作用】
    给定截至目前已经累积的原始模型输出 `raw`（例如 `{"route":"answer","order_id":null,"message":"你的订`），
    尝试定位顶层 JSON 对象中的 `"message"` 字段，并将其已安全接收的部分反转义为普通 Python 字符串返回。
    如果尚未收到 `"message"` 字段的值（或者输入根本不是以 `{` 开头的 JSON 对象），返回 `None`。

    【状态机工作步骤】
    1. 前置校验：去除前导空白，确认以 `{` 开头。
    2. 遍历顶层键值对（利用 `json.JSONDecoder.raw_decode`）：
       - 跳过空白与逗号 `,`，用 `raw_decode` 解码当前键名 `key`；
       - 跳过空白与冒号 `:`；
       - 若 `key != "message"`（如先输出的 `route`、`order_id`），再次调用 `raw_decode` 整体跳过该字段对应的任意合法 JSON 值
         （字符串、数字、null、布尔、数组或嵌套对象皆可无缝跳过）；若该前置值尚未收齐，捕获 `ValueError` 返回 `None` 继续等待。
    3. 扫描 `"message"` 字符串值（字符级指针状态机）：
       - 确认以起始双引号 `"` 开头，记录 `start`，维护两个指针：
         * `position`：当前正在探测的字符位置；
         * `safe_end`：截至目前“所有转义序列都已完整闭合”的最大安全截断位置。
       - 遇到未转义的闭合双引号 `"`：说明 `message` 已全部接收完毕，直接 `json.loads(raw[start:position + 1])` 返回完整解码文本。
       - 遇到反斜杠 `\`（JSON 转义起始符）：
         * 若 `\` 是当前最后一个字符（还不知道后面是什么转义码）-> `break`，停在 `safe_end`；
         * 若是 `\u` Unicode 转义：至少需凑齐 6 个字符 `\uXXXX`，不足则 `break`；
           若码点落在 UTF-16 高代理项区间 `0xD800 ~ 0xDBFF`（例如常见 Emoji `😀` 编码为 `\uD83D\uDE00` 共 12 字符），
           则必须等满 12 个字符凑齐高低代理对后再前进，否则 `break` 避免把孤立半个表情推给前端导致乱码或解码失败；
         * 若是其他单字符转义（`\"`、`\\`、`\n`、`\r`、`\t`、`\/`、`\b`、`\f`）-> 整体跳过 2 个字符。
       - 普通字符 -> 前进 1 个字符。
       - 每确认一个完整字符或完整转义序列，立即推进 `safe_end = position`。
    4. 闭合补全反转义：若循环结束尚未遇到结束双引号，截取 `raw[start:safe_end]` 并人为拼接一个 `"`，
       交给标准库 `json.loads(...)` 一次性完成全部转义还原，返回干净的正文前缀。
    """
    decoder = json.JSONDecoder()
    raw = raw.lstrip()
    if not raw.startswith("{"):
        return None
    # position 从 1 开始，越过开头的左大括号 `{`。
    position = 1
    while position < len(raw):
        # 跳过键值对之间的空白字符与逗号分隔符。
        while position < len(raw) and (raw[position].isspace() or raw[position] == ","):
            position += 1
        try:
            # 使用标准库 raw_decode 从指定偏移量解析一个完整 JSON token（此处应为对象键名字符串）。
            # 如果键名本身还没传输完整，raw_decode 会抛 ValueError，直接返回 None 等待后续 chunk。
            key, end = decoder.raw_decode(raw, position)
        except ValueError:
            return None
        position = end
        # 跳过键名与冒号之间的空白，并检查冒号是否已到达。
        while position < len(raw) and raw[position].isspace():
            position += 1
        if position >= len(raw) or raw[position] != ":":
            return None
        position += 1
        # 跳过冒号后的空白，定位到字段值的起始字符。
        while position < len(raw) and raw[position].isspace():
            position += 1
        if key != "message":
            # 非目标字段（例如 "route"、"order_id"）：交给 raw_decode 完整跳过任意合法 JSON 值，
            # 不需要手工编写数字/布尔/嵌套结构解析器；若该值还没收齐则先返回 None 等待下一次 feed。
            try:
                _, position = decoder.raw_decode(raw, position)
            except ValueError:
                return None
            continue
        # 已定位到 `"message"` 字段，确认其值以双引号 `"` 开头（JSON 字符串）。
        if position >= len(raw) or raw[position] != '"':
            return None
        # start 指向起始双引号，position 与 safe_end 初始化到正文首个字符位置。
        start = position
        position += 1
        safe_end = position
        # 进入字符级扫描循环：逐个确认完整字符/转义序列并推进 safe_end。
        while position < len(raw):
            char = raw[position]
            if char == '"':
                # 遇到未转义的闭合双引号：整个 message 字符串已完整收齐，直接用 json.loads 解码并返回。
                return json.loads(raw[start : position + 1])
            if char == "\\":
                # 遇到转义起始反斜杠：必须确保整个转义序列已完整到达，否则停在 safe_end 等待下一片 chunk。
                if position + 1 >= len(raw):
                    break
                if raw[position + 1] == "u":
                    # Unicode 转义 `\uXXXX` 固定占 6 字符，未收齐先暂缓推送。
                    if position + 6 > len(raw):
                        break
                    code = int(raw[position + 2 : position + 6], 16)
                    length = 6
                    # 判断是否为 UTF-16 高代理项（High Surrogate，范围 0xD800~0xDBFF）：
                    # JSON 对补充平面字符（如大部分 Emoji）采用 12 字符的高低代理对 `\uD83D\uDE00` 表示；
                    # 若只截取前 6 字符交给 json.loads，会产生孤立代理字符并在 UTF-8 编码或浏览器渲染时报错/乱码。
                    if 0xD800 <= code <= 0xDBFF:
                        if position + 12 > len(raw):
                            break
                        length = 12  # 等待完整的 UTF-16 代理对，避免把半个表情字符推给浏览器。
                    position += length
                else:
                    # 常规单字符转义（如 `\"`、`\\`、`\n`、`\t` 等），共占 2 个字符。
                    position += 2
            else:
                # 普通未转义字符，步进 1。
                position += 1
            # 只有成功消费了一个完整原子（普通字符或完整转义序列）后，才更新安全截断边界 safe_end。
            safe_end = position
        # 尚未遇到结束双引号：截取截至 safe_end 的安全前缀，手工补齐闭合 `"`，交由 json.loads 完成全部转义还原。
        return json.loads(raw[start:safe_end] + '"')
    return None


class StreamAnswerParser:
    r"""有状态的单轮模型响应解析器：流式增量提取正文 + 终态结构化强校验 + 安全防越权检查。

    【作用】
    与 `agent_stream.py` 配合使用，每一轮大模型调用实例化一个独立对象：
    - 流式阶段（每次收到 `delta.content` 调用 `feed()`）：
      实时剥离 JSON 外壳只返回新增的正文增量片段，同时对原始总长度（20000 字符）和正文长度（2000 字符）做早熔断。
    - 结束阶段（流结束后调用 `finish(finish_reason)`）：
      校验模型是否为正常结束（`finish_reason == "stop"`），用 Pydantic `AgentResult.model_validate_json`
      对完整输出做全字段校验，核验 `order_id` 是否在 `visible_ids` 白名单内，最终产出强类型 `AgentResult`。

    【兼容的三种模型输出形态】
    1. 标准完整 JSON 对象（主路径）：`{"route":"answer","order_id":null,"message":"..."}` -> 走 `json_mode=True`。
    2. 两段式协议（兼容路径）：首行 `StreamAnswerMetadata` JSON + `\n` + 后续纯文本正文 -> 走 `self.metadata`。
    3. 工单查询纯文本兜底（`answering_tickets=True` 且非 `{` 开头）：直接视为纯文本正文，终态强制收口为 `route="answer", order_id=None`。
    """

    def __init__(self, visible_ids: set[str], answering_tickets: bool):
        # visible_ids：本会话经后端只读工具核实过的真实订单 ID 白名单集合；
        # 无论流式阶段还是终态阶段，只要模型返回的 order_id 不在此白名单中，立即抛 ValueError 拦截越权或幻觉。
        self.visible_ids = visible_ids
        # answering_tickets：工单查询/追问场景的宽松兜底开关；
        # 为 True 时允许模型直接输出纯文本正文不报错，且 finish() 阶段强制收口为 route="answer", order_id=None，
        # 防止工单查询误触发前端“转人工”按钮或错误绑定订单 ID。
        self.answering_tickets = answering_tickets
        # raw_output：完整累积的原始模型输出字符串，既供 partial_message 增量扫描，也供 finish() 做整包校验与日志排障。
        self.raw_output = ""
        # header：两段式兼容模式下，用于在遇到第一个换行符 `\n` 前暂存首行元信息。
        self.header = ""
        # text：截至目前已经解码并推送给前端的累计纯文本正文（用于计算增量差值 `decoded[len(self.text):]`）。
        self.text = ""
        # metadata：两段式兼容模式或工单兜底模式下解析出的元数据对象（route + order_id）。
        self.metadata: StreamAnswerMetadata | None = None
        # json_mode：一旦 partial_message 成功从 raw_output 中提取出 message，即锁定进入标准 JSON 模式。
        self.json_mode = False

    @property
    def has_answer(self) -> bool:
        """标记本轮是否已经开始解析出有效正文或 JSON 回答。

        【作用】
        供 `agent_stream.py` 在检测到 `tool_calls` 时做冲突校验：
        防止模型在同一轮里先向前端推送了半截正文、紧接着又发起工具调用，导致前端界面拼接出前后割裂的乱码。
        """
        return self.metadata is not None or self.json_mode

    def feed(self, fragment: str) -> str:
        r"""喂入大模型新吐出的一小段文本 `fragment`，返回本次可以安全推送给前端的增量纯文本正文。

        【核心逻辑】
        1. 原始长度硬熔断（> 20000 字符直接抛 ValueError）：防止模型陷入复读机死循环撑爆后端内存。
        2. 优先尝试标准 JSON 增量提取（`partial_message`）：
           - 若成功解出 `decoded`：锁定 `json_mode = True`，用 `decoded[len(self.text):]` 算出本次新增片段，
             校验正文长度 <= 2000 后更新 `self.text` 并返回增量；
           - 若此前已处于 `json_mode` 但本次返回 `None`（极少见边界）：静默返回 `""`。
        3. 工单查询纯文本兜底：当 `answering_tickets=True` 且确定不是 `{` 开头的 JSON 时，
           自动构造固定元数据 `StreamAnswerMetadata(route="answer", order_id=None)`，将文本直接透传给前端。
        4. 两段式“首行元数据 JSON + `\n` + 正文”兼容路径：
           - 首行超过 512 字符仍未换行直接熔断（说明模型既没输出合法 JSON 也没按两段式输出）；
           - 收到首行后尝试 `StreamAnswerMetadata.model_validate_json`：
             * 若失败但首行以 `{` 开头，说明这是跨行的完整 JSON 对象（还没吐到 `"message"` 字段），静默返回 `""` 继续等待；
             * 若成功，立即对 `order_id` 执行 `visible_ids` 白名单校验，早发现越权早熔断。
        5. 校验累计正文长度不超过 2000 字，累加 `self.text` 并返回新增片段。
        """
        self.raw_output += fragment
        # 防御性内存熔断：限制原始输出总长度 20000 字符，避免异常复读机输出导致 OOM。
        if len(self.raw_output) > 20000:
            raise ValueError("回答过长")
        # 路径 1（主路径）：尝试从标准 JSON 对象中增量提取已安全闭合的 message 文本。
        decoded = partial_message(self.raw_output)
        if decoded is not None:
            self.json_mode = True
            # 仅截取相对于上次已推送内容 `self.text` 的新增尾部切片，保证 SSE delta 无重复推送。
            fragment = decoded[len(self.text) :]
            if len(decoded) > 2000:
                raise ValueError("回答正文过长")
            self.text = decoded
            return fragment
        if self.json_mode:
            return ""
        # 路径 2（工单查询纯文本兜底）：工单查询的响应元数据业务上已确定，若模型未包裹 `{...}` 直接输出自然语言，
        # 自动补全 metadata 避免解析报错。
        if (
            self.answering_tickets
            and self.raw_output.strip()
            and not self.raw_output.lstrip().startswith("{")
        ):
            self.metadata = StreamAnswerMetadata(route="answer", order_id=None)
            fragment = self.raw_output[len(self.text) :]
        # 路径 3（两段式协议兼容）：缓冲首行元信息 JSON，直到遇到第一个换行符 `\n`。
        if self.metadata is None:
            self.header = (self.header + fragment).lstrip("\r\n")
            if "\n" not in self.header:
                # 首行未换行且已超过 512 字符：大概率是模型完全违背输出协议在输出长纯文本，尽早熔断报错。
                if len(self.header) > 512:
                    raise ValueError("回答元信息过长")
                return ""
            first_line, fragment = self.header.split("\n", 1)
            try:
                self.metadata = StreamAnswerMetadata.model_validate_json(first_line)
            except ValueError:
                # 如果首行以 `{` 开头，说明模型正在输出格式化后的多行 JSON 对象（`"message"` 字段可能在后续行），
                # 此时不急于报错，返回空串继续等待 `partial_message` 捕获到 `"message"` 并在 `finish()` 做整包校验。
                if first_line.lstrip().startswith("{"):
                    return ""
                raise
            # 刚拿到元数据就立刻核验 order_id 白名单，防止在流式推送正文之后才发现越权订单。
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
        """在模型流全部结束后执行最终完整性与安全性校验，并返回强类型 `AgentResult`。

        【作用】
        弥补流式阶段“只看到了局部内容”的局限，在拿到完整输出后完成四道终态闸门：
        1. 终止原因闸门：必须满足 `finish_reason == "stop"`；
           如果模型因达到 `max_tokens`（`length`）或内容审核（`content_filter`）被中途截断，
           JSON 或回答正文往往是不完整的，绝不能把被腰斩的残缺内容当成正常答案落库或返回给前端。
        2. 整包 Schema 闸门：
           - 标准 JSON 模式下，使用 Pydantic `AgentResult.model_validate_json(self.raw_output)` 对完整 JSON
             做严格反序列化与字段约束校验（确保 `route` 枚举合法、`order_id` 类型正确、JSON 结构完整闭合）；
           - 两段式模式下，由已校验的 `self.metadata` 与累计正文 `self.text` 组装 `AgentResult`。
        3. 订单权限白名单闸门：再次核验 `result.order_id` 必须属于 `self.visible_ids`（或为 `None`），
           彻底拦截模型幻觉编造的虚假订单号或越权订单 ID。
        4. 工单查询收口闸门：当 `self.answering_tickets` 为 True 时，强制将结果收敛为
           `route="answer", order_id=None`，保证工单查询不会误弹转人工卡片或错误关联订单。
        """
        if finish_reason != "stop":
            raise ValueError("模型未返回有效答案")
        if self.json_mode or (self.metadata is None and self.raw_output.lstrip().startswith("{")):
            # 注意第二个条件：即便 `message` 为空字符串或极短 JSON 未在流式阶段触发 `json_mode`，
            # 只要整体以 `{` 开头，这里仍会进行完整 JSON 校验。
            result = AgentResult.model_validate_json(self.raw_output)
            if result.ticket is not None:
                raise ValueError("模型输出不允许包含工单数据")
            if result.order_id is not None and result.order_id not in self.visible_ids:
                raise ValueError("未经核实的订单")
        elif self.metadata is not None:
            result = AgentResult(message=self.text, **self.metadata.model_dump())
        else:
            raise ValueError("模型未返回有效答案")
        if self.answering_tickets:
            result = AgentResult(route="answer", order_id=None, message=result.message)
        return result
