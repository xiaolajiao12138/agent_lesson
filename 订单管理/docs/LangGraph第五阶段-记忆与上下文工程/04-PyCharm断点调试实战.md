# 04 - PyCharm 断点调试实战手册（10 大核心现场逐行解剖）

> 看十遍文档不如亲手按一次 `F8`（Step Over）和 `F7`（Step Into）。本手册基于当前版本**精确到行的真实源码行号**，带你在 PyCharm Debugger 中亲眼观察用户消息如何变成长期记忆、如何注入上下文、如何计算 Token、触发摘要裁剪以及彻底遗忘。

---

## 一、PyCharm Debug 启动前置配置

1. 打开菜单 `Run -> Edit Configurations... -> + -> Python`：
   - **Name**：`OrderAgent-Backend-Debug`
   - **Working directory**：`C:\Users\Administrator\Desktop\agent学习\订单管理\backend`
   - **Interpreter**：选择 `backend\.venv\Scripts\python.exe`
   - **Script / Module**：将下拉框切换为 **`Module name`**，填写 `uvicorn`
   - **Parameters**：`app.main:create_app --factory --host 127.0.0.1 --port 8001`
     > **关键提示**：Debug 调试时**不要加 `--reload`**，避免 Uvicorn 启动文件监控子进程导致部分异步协程断点不命中。
2. 前端保持运行：在终端进入 `订单管理/frontend` 执行 `npm run dev`（访问 `http://127.0.0.1:5174`，使用 `customer` / `123456` 登录）。
3. 常用快捷键：
   - `F8`（**Step Over**）：执行当前行，停在当前函数的下一行；
   - `F7`（**Step Into**）：跳进当前行调用的子函数内部；
   - `F9`（**Resume Program**）：放行程序直到命中下一个断点。

---

## 二、10 大核心断点调试现场

### 断点 1：用户消息接收与会话锁抢占
- **文件名称**：`backend/app/api/routes/agent.py`
- **函数名称**：`agentanswer_stream`
- **实际代码行号**：第 **`124`** 行（`turn = await run_in_threadpool(begin_turn, session, current_user, payload, STREAM_SYSTEM_PROMPT)`）
- **为什么在这里打断点**：这是每一次智能客服 SSE 提问进入后端的第一道业务闸门，可以在进入 LangGraph 之前核对身份鉴权结果与客户端入参。
- **前端触发话术**：`以后我查询订单的时候，默认只给我展示待付款的订单，请记住。`
- **应该观察哪些变量及预期值**：
  - `payload.message`：`"以后我查询订单的时候，默认只给我展示待付款的订单，请记住。"`
  - `payload.conversation_id`：新对话时为 `None`，续聊时为 32 位十六进制字符串
  - `current_user.username` / `current_user.tenant_id`：`"customer"` / `"shop_01"`（来自 Bearer Token，非前端传参）
- **Step Into (`F7`) 去向**：进入线程池调用 `services/conversations.py` 第 `338` 行的 `begin_turn()`。
- **Step Over (`F8`) 变化**：生成内存上下文对象 `turn: ChatTurn`（持有 `request_id`、`lock_id` 与已完成历史 ORM 记录列表 `turn.history_records`），并在 `agent_conversations` 表写入 `active_request_id` 并发锁。
- **常见异常及原因**：
  - `HTTPException(409)`：当前会话有待确认的售后草稿尚未点击确认/取消，或另一个标签页正在流式生成中；
  - `HTTPException(503)`：`backend/.env` 未配置 `DASHSCOPE_API_KEY`。

---

### 断点 2：本轮明确指令解析与长期记忆自动提取
- **文件名称**：`backend/app/services/agent_stream.py`
- **函数名称**：`load_memory_node`
- **实际代码行号**：第 **`564`** 行（`extracted = extract_memories_from_user_message(payload.message)`）
- **为什么在这里打断点**：观察系统如何区分“普通单次查单”、“带‘这次’的临时覆盖”与“明确授权长期记住的习惯”，以及敏感信息如何被挡在门外。
- **前端触发话术**：`以后我查询订单的时候，默认只给我展示待付款的订单，请记住。`
- **应该观察哪些变量及预期值**：
  - `directives_dict`：`{"is_temporary": False, "has_long_term_save_intent": True, "override_order_all": False, ...}`
  - `mem_enabled`：`True`
  - `store`：`<SQLAlchemyMemoryStore object>`（由 LangGraph `compile(store=memory_store)` 自动注入！）
- **Step Into (`F7`) 去向**：进入 `services/memory_extraction.py` 第 `139` 行的 `extract_memories_from_user_message(user_message)`。
- **Step Over (`F8`) 变化**：变量 `extracted` 变为 `[{'memory_type': 'order_query_preference', 'memory_key': 'order_default_status', 'memory_value': {'status': 'pending_payment'}, 'source': 'user_message'}]`。
- **常见异常及原因**：如果你输入包含“密码是 123456”或“这次先查待付款”，`extracted` 会预期变为空列表 `[]`（安全门控生效，不是 Bug）。

---

### 断点 3：通过 LangGraph `BaseStore` 幂等写入数据库
- **文件名称**：`backend/app/services/memory.py`
- **函数名称**：`_upsert_memory_by_identity`
- **实际代码行号**：第 **`217`** 行（`existing = session.scalars(select(UserMemory).where(...)).one_or_none()`）
- **为什么在这里打断点**：亲眼验证 `store.aput(ns, key, value)` 是如何落到 SQLAlchemy 的 `agent_user_memories` 表，以及重复保存、乐观锁 `version + 1` 是如何执行的。
- **前端触发话术**：
  - 首次输入：`以后我查询订单的时候，默认只给我展示待付款的订单，请记住。`
  - 第二次输入（测试更新）：`把我默认查询待付款订单的习惯改成查询待发货订单，请记住。`
- **应该观察哪些变量及预期值**：
  - `tenant_id` / `user_id`：`"shop_01"` / `"u-customer-01"`
  - `norm_type` / `norm_key` / `norm_val`：`"order_query_preference"` / `"order_default_status"` / `{"status": "pending_payment"}`
  - `existing`：首次为 `None`；第二次修改时为 `UserMemory(version=1, memory_value={'status': 'pending_payment'})`
- **Step Into (`F7`) 去向**：SQLAlchemy 执行 `SELECT` / `INSERT` 或带 `UserMemory.version == expected_ver` 条件的原子 `UPDATE`。
- **Step Over (`F8`) 变化**：首次提交后新增 `version=1` 的行；相同值重发时在第 `218` 行直接 `return existing, False`（幂等跳过）；修改偏好值时 `version` 变为 `2`。
- **常见异常及原因**：`IntegrityError`（高并发同时首次写入同一 `memory_key`，代码在 `except IntegrityError:` 中会自动 `rollback()` 并进入下一轮循环安全更新）。

---

### 断点 4：跨会话长期记忆读取（`BaseStore.asearch`）
- **文件名称**：`backend/app/services/agent_stream.py`
- **函数名称**：`_reload_active_memories`
- **实际代码行号**：第 **`507`** 行（`found = await store_inst.asearch(ns, limit=max(1, eff_settings.memory_max_items))`）
- **为什么在这里打断点**：验证点击“新对话”后，新会话是如何通过三级 `Namespace` 跨会话检索出刚才保存的偏好的。
- **前端触发话术**：先点击右上角 **【新对话】**，再发送：`查询我的订单`
- **应该观察哪些变量及预期值**：
  - `ns`：`('shop_01', 'u-customer-01', 'preferences')`
  - `enabled`：`True`
- **Step Into (`F7`) 去向**：经 `BaseStore.asearch` → `SQLAlchemyMemoryStore.abatch` → `SQLAlchemyMemoryStore._handle_search`（`services/memory.py` 第 `536` 行）。
- **Step Over (`F8`) 变化**：`found` 返回 `[SearchItem(namespace=('shop_01', 'u-customer-01', 'preferences'), key='order_default_status', value={...})]`，并写入 `state["active_memories"]`。
- **常见异常及原因**：`InvalidNamespaceError`（当 `tenant_id` 或 `user_id` 为空，或命名空间元组长度不为 3 时触发保护）。

---

### 断点 5：长期偏好格式化注入与优先级约束
- **文件名称**：`backend/app/services/memory.py`
- **函数名称**：`format_memories_for_prompt`
- **实际代码行号**：第 **`433`** 行（`return ("【当前生效的用户个人长期记忆偏好】\n" ...)`）
- **为什么在这里打断点**：查看长期记忆究竟是以什么文本形态注入大模型上下文的，以及系统是如何用提示词防止历史偏好覆盖用户本轮明确指令的。
- **前端触发话术**：在已有记忆状态下发送：`查询我的订单`
- **应该观察哪些变量及预期值**：
  - `memories`：当前生效的记忆字典列表
  - `lines`：`["- [订单查询偏好 | order_default_status] 默认查询待付款订单"]`
- **Step Into (`F7`) 去向**：已在叶子格式化函数内，返回拼接完成的字符串。
- **Step Over (`F8`) 变化**：返回带 3 条优先级与安全铁律的完整 `system` 提示块给 `context_manager.py` 的 `_assemble()`。

---

### 断点 6：统一 Token 估算器（正文 + 消息协议 + Tools Schema）
- **文件名称**：`backend/app/services/context_manager.py`
- **函数名称**：`build_budgeted_model_messages`
- **实际代码行号**：第 **`120`** 行（`tools_tokens = estimate_tools_tokens(tools_schema)`）与第 **`163`** 行（`tokens_before = estimate_messages_tokens(initial_messages) + tools_tokens + reserved_out`）
- **为什么在这里打断点**：对比观察 Tools JSON Schema、系统提示词、长期记忆与聊天消息各自占了多少 Token，以及剩余可用输入预算 `available_for_messages` 是怎么算出来的。
- **前端触发话术**：任意非快捷转人工提问，如 `查询我的订单`
- **应该观察哪些变量及预期值**：
  - `max_tokens`：默认 `16000`
  - `reserved_out`：默认 `2000`
  - `tools_tokens`：约 `1900 ~ 2100`（10 个 Function Calling 工具的完整 Schema 开销）
  - `available_for_messages`：约 `11900 ~ 12100`
  - `tokens_before`：压缩前总估算 Token 数
- **Step Into (`F7`) 去向**：进入 `services/token_counter.py` 第 `105` 行的 `estimate_tools_tokens` 与第 `36` 行的 `estimate_text_tokens`（可观察 CJK 汉字与 ASCII 词块的分段计算过程）。
- **Step Over (`F8`) 变化**：计算出精确的 `available_for_messages` 预算红线，供后续 `_fits()` 判断是否需要裁剪。

---

### 断点 7：会话早期历史增量摘要生成
- **文件名称**：`backend/app/services/conversation_summary.py`
- **函数名称**：`maybe_summarize_conversation_history`
- **实际代码行号**：第 **`492`** 行（`if estimated_total < settings.context_summary_threshold:`）与第 **`504`** 行（`structured = await _request_llm_summary(...)`）
- **为什么在这里打断点**：观察增量摘要如何切分 `units_to_archive`（待归档早期轮次）与 `kept_recent_units`（保留最近轮次），以及 `last_message_id` 边界如何推进。
- **快速触发配置与话术**：
  - 临时在 `backend/.env` 加入两行并重启 Debug：`ORDER_CONTEXT_SUMMARY_THRESHOLD=300`、`ORDER_CONTEXT_RECENT_TURNS=1`；
  - 在**同一个会话**连续发 3 句话：① `帮我查一下我的订单` → ② `一般付款后多久发货？` → ③ `好的了解了，再确认一下售后流程`（发第 3 句时将穿过第 `492` 行进入第 `504` 行！）。
- **应该观察哪些变量及预期值**：
  - `base_last_id`：首次触发时为 `0`，第二次增量触发时为上次已归档的 `ConversationMessage.id`
  - `post_summary_units`：`list[DialogueTurnUnit]`（仅含 `id > base_last_id` 的完整闭合轮次）
  - `units_to_archive`：即将被压缩进摘要的较早轮次
  - `kept_recent_units`：原样保留的最新 `1` 轮完整对话
  - `new_boundary_id`：`units_to_archive[-1].last_message_id`
- **Step Into (`F7`) 去向**：进入第 `295` 行 `_request_llm_summary` 请求大模型生成结构化 JSON 摘要，随后进入第 `353` 行 `save_conversation_summary` 写入 `agent_conversation_summaries` 表。
- **常见异常及原因**：若模型返回非 JSON 或超时，自动跳入第 `509` 行 `except Exception` 调用 `_build_deterministic_fallback_summary` 本地确定性摘要兜底，对话不会中断。

---

### 断点 8：6 级优先级历史消息动态裁剪
- **文件名称**：`backend/app/services/context_manager.py`
- **函数名称**：`build_budgeted_model_messages`
- **实际代码行号**：第 **`175`** 行（`if not _fits():` 裁剪状态机入口，一直延续到第 **`224`** 行）
- **为什么在这里打断点**：亲眼观察当上下文超出预算时，系统如何严格按照“超长单条工具结果 → P6 历史摘要 → P4 早期完整轮次 → P5 长期记忆条数”的顺序逐级让路，同时保证 `assistant(tool_calls)` 与 `tool` 绝不拆单。
- **快速触发配置与话术**：
  - 临时在 `backend/.env` 设置：`ORDER_CONTEXT_SUMMARY_ENABLED=false`、`ORDER_CONTEXT_MAX_TOKENS=4600`（仅够放系统提示+工具+约 1 轮对话），在同一会话连续聊 2～3 轮较长问题即可触发 `_fits() == False`。
- **应该观察哪些变量及预期值**：
  - `working_summary` / `working_units` / `working_memories`：每次 `pop` 后长度递减
  - `trim_count`：记录总共执行了几步裁剪（`> 0` 时 `trace.stage` 会标记为 `"context_trim"`）
- **Step Over (`F8`) 变化**：`working_units.pop(0)` 将最早的一整轮 `DialogueTurnUnit` 弹出，直到 `_fits()` 返回 `True`；若全裁空仍放不下，在第 `223` 行抛出 `ContextBudgetExceededError`。

---

### 断点 9：模型最终接收到的完整上下文结构与工具层偏好仲裁
- **文件名称**：
  1. `backend/app/services/agent_stream.py` 第 **`735`** 行（`model_node` 中 `stream = await await_with_control(...)`）
  2. `backend/app/services/agent.py` 第 **`408`** 行（`execute_order_tool` 中 `elif name == "lookup_orders":`）
- **为什么在这里打断点**：
  - 在 `agent_stream.py:735` 可以展开 `cur_messages`，逐条检查真正发往大模型的最终 `messages` 数组长什么样；
  - 在 `agent.py:408` 可以观察“本轮明确指令（这次查所有订单）”是如何一票否决长期默认偏好的。
- **前端触发话术**：
  - 对比测试 A：`查询我的订单`
  - 对比测试 B：`这次我要查看所有订单`
- **应该观察哪些变量及预期值**：
  - 在 `agent_stream.py:735` 观察 `cur_messages`：
    - `[0]`：`{"role": "system", "content": STREAM_SYSTEM_PROMPT}`
    - `[1]`：`{"role": "system", "content": "【当前生效的用户个人长期记忆偏好】..."}`（若有生效记忆）
    - `[2]`：`{"role": "system", "content": "【当前会话早期历史对话摘要】..."}`（若已生成摘要）
    - `[...]`：近期未归档的完整对话轮次消息
    - `[-2]`（首轮）：`{"role": "user", "content": payload.message}`
    - `[-1]`（首轮）：`{"role": "system", "content": STREAM_FORMAT_RULE}`
  - 在 `agent.py:408` 观察：
    - 话术 A 时：`directives.get("override_order_all")` 为 `False` → `eff_status` 自动取记忆中的 `"pending_payment"`；
    - 话术 B 时：`directives.get("override_order_all")` 为 `True` → `eff_status` 被强制置为 `None`，查出全部订单，且原记忆表不被修改！

---

### 断点 10：用户删除记忆后的即时状态刷新与旧摘要脱敏
- **文件名称**：`backend/app/services/agent_stream.py`
- **函数名称**：`tool_node`（记忆工具分支）
- **实际代码行号**：第 **`942`** 行（`observation = await run_in_threadpool(execute_memory_tool, ...)`）与第 **`954`** 行（`cur_active_memories = await _reload_active_memories(...)`）
- **为什么在这里打断点**：观察用户通过自然语言说“忘记之前的订单查询偏好”或“删除我的所有长期记忆”时，工具如何校验二次确认、物理删库，并在同一轮立刻刷新 `cur_active_memories` 防止后续节点读到脏缓存。
- **前端触发话术**：
  - 单条遗忘：`忘记我之前设置的订单查询偏好`
  - 全量清空二次确认体验：先发 `删除我的所有长期记忆`（观察返回 `requires_confirmation: True`），再发 `确认清空全部记忆`
- **应该观察哪些变量及预期值**：
  - `tool_name`：`"delete_user_memory"`
  - `observation`：单条删除时为 `'{"status": "deleted", "memory_key": "order_default_status"}'`；未确认清空全部时为 `'{"status": "requires_confirmation", "requires_confirmation": true, ...}'`
  - 执行过第 `954` 行后：`cur_active_memories` 立刻从非空列表刷新为删除后的最新列表（或 `[]`）！
- **Step Into (`F7`) 去向**：进入 `services/agent.py` 第 `473` 行 `execute_memory_tool` → `services/memory.py` 第 `381` 行 `delete_user_memory_by_key` 或第 `398` 行 `clear_user_memories`。

---

## 三、用户主动暂停、继续与停止回答专项断点调试（断点 11 ～ 断点 13）

> **异步协程与同步线程池跨线程调试关键技巧**：
> 在调试“流式生成中途点击暂停”时，原 SSE 流运行在 **主事件循环协程线程（`MainThread`）** 中，而你点击前端【暂停】按钮触发的 `POST /api/agent/answer/pause` 是一个同步路由（`def agentanswer_pause`），FastAPI 会把它调度到 **AnyIO 工作线程池线程（`AnyIO worker thread`）** 执行！
> 因此，单靠在流协程按 `F7` 是进不去 `/answer/pause` 的——**你必须同时在控制接口目标函数（`conversations.py:request_pause_turn`）和主协程唤醒点（`run_control.py:await_with_control`）两边都打上红点断点**，并在 PyCharm Debugger 左下角的 `Threads & Variables` 下拉框观察线程切换！

### 断点 11：独立暂停控制请求受理与 `await_with_control` 首字前信号唤醒
- **文件名称与实际行号（双端设断点）**：
  1. 控制端（线程池）：`backend/app/services/conversations.py` 第 **`896`** 行（`request_pause_turn` 中 `if not ctrl.request_pause():`）
  2. 执行端（主事件循环）：`backend/app/services/run_control.py` 第 **`142`** 行（`await_with_control` 中 `work_task.cancel()`）
- **为什么在这里打断点**：亲眼见证点击前端【暂停】按钮时，控制线程如何在数据库写完 `PAUSING` 后通过 `signal_event.set()` 瞬间唤醒正在 `asyncio.wait(FIRST_COMPLETED)` 中等待大模型吐 Token 的主事件循环，并主动 `cancel()` 上游请求释放连接。
- **前端触发话术与操作**：点击【新对话】，发送 `帮我查询所有订单，逐笔说明当前状态和建议下一步操作`，在回答卡片刚显示进度提示时立刻点击卡片上的 **【暂停】** 按钮。
- **应该观察哪些变量及预期值**：
  - 先命中 `conversations.py:896`：`paused_row.status` 已提交为 `"PAUSING"`，`ctrl.mode` 即将从 `"running"` 变为 `"pausing"`；
  - 按 `F9` 放行后，主线程立刻在 `run_control.py:142` 被唤醒命中！此时观察 `done` 集合包含 `sig_task` 而 `work_task.done()` 为 `False`，`ctrl.pause_requested` 为 `True`。
- **Step Over (`F8`) 变化**：`work_task.cancel()` 取消上游流并抛出 `RunControlInterrupted("pause")`，回到 `agent_stream.py:model_node` 的 `except RunControlInterrupted` 分支（第 `803` 行），自动退出 `async with stream` 关闭底层 HTTP 连接并丢弃任何半截 `calls`。

---

### 断点 12：`pause_checkpoint_node` 落盘与 `pause_answer_turn` 释放执行锁
- **文件名称与实际行号**：
  1. `backend/app/services/agent_stream.py` 第 **`1050`** 行（`pause_checkpoint_node` 中 `resume_signal = interrupt(...)`）
  2. `backend/app/services/conversations.py` 第 **`911`** 行（`pause_answer_turn` 入口）
- **为什么在这里打断点**：观察 `model_node` 返回 `user_paused=True` 后，条件边 `route_after_model_with_pause` 如何把图路由到专用的 `pause_checkpoint` 节点触发 LangGraph `interrupt()` 写入 `orders.checkpoints.sqlite`，随后外层如何把 `agent_paused_turns` 更新为 `PAUSED` 并释放会话并发锁。
- **前端触发操作**：紧接断点 11 按 `F9` 继续运行即命中。
- **应该观察哪些变量及预期值**：
  - 在 `agent_stream.py:1050`：`state.get("in_flight_messages")` 保存了暂停前已完整执行完的工具调用配对，`state.get("partial_text")` 保存了已推送给前端的可见文字；
  - 首次调用 `interrupt(...)` 会直接抛出 LangGraph 内部中断异常跳出节点（注意：像售后确认一样，**不会往下走到第 `1058` 行**！）；
  - 按 `F9` 进入 `conversations.py:911`（在线程池执行）：观察 `Conversation.active_request_id` 被置为 `None`，`paused_row.status` 从 `"PAUSING"` 变为 `"PAUSED"`，首次暂停 `final_version = 1`（若是继续后第二次暂停则变为 `2`）。

---

### 断点 13：点击“继续回答”双表 CAS 抢锁、实时记忆刷新与 `reset_delta` 重生成
- **文件名称与实际行号（三处串联断点）**：
  1. `backend/app/services/conversations.py` 第 **`1119`** 行（`begin_continue_turn` 核验检查点 `cp_interrupt.get("kind") == "user_pause"`）
  2. `backend/app/services/agent_stream.py` 第 **`533`** 行（`load_memory_node` 中 `skip_memory_extract = bool(is_continuing_run or existing_in_flight)`）
  3. `backend/app/services/agent_stream.py` 第 **`721`** 行（`model_node` 中 `if needs_reset_partial:` 下发 `reset_delta`）
- **为什么在这里打断点**：验证点击前端【继续回答】时：
  1. 后端如何校验 `pause_version` 并通过双表 CAS 防止两个浏览器标签页同时继续；
  2. `Command(resume={"action": "continue", ...})` 如何从 `pause_checkpoint_node` 第 `1050` 行拿到返回值继续流入 `load_memory_node`，跳过重复记忆提取并实时重查最新长期记忆（如果你在暂停期间去【我的记忆】删掉了一条偏好，这里 `loaded_memories` 会立即生效剔除！）；
  3. 如果暂停前已有半截正文（`prior_partial_text != ""`），`model_node` 如何先推送 `event: reset_delta` 让前端清空半截残片再重新生成完整回答。
- **前端触发操作**：在卡片已输出部分文字后点击【暂停】，待变为 `已暂停` 后点击 **【继续回答】**。
- **应该观察哪些变量及预期值**：
  - 在 `conversations.py:1119`：`valid_pause_cp` 为 `True`；进入 `_acquire_continue_tx`（因切入线程池，可在第 `1008` 行补打一个断点）可见 `paused_row.status` 从 `"PAUSED"` 原子变更为 `"CONTINUING"`，且 `turn.request_id` **沿用原始提问的 `request_id`**（因此绝不会重复插入第二条 `user` 消息！）；
  - 在 `agent_stream.py:533`：`skip_memory_extract` 为 `True`，`existing_in_flight` 保留了暂停前已完成的工具结果；
  - 在 `agent_stream.py:721`：`needs_reset_partial` 为 `True`，发出 `sse("reset_delta", ...)` 后立即将 `partial_text = ""` 与 `needs_reset_partial = False` 归零。


### 断点 14：停止与过期继续请求

在 `frontend/src/views/ChatView.vue:487` 的 stopCurrentOrPausedAnswer 触发停止。在 `backend/app/services/conversations.py:1305` 的 stop_turn_by_user 及第 1174 行的 finalize_stopped_turn_in_db 函数体首行设断点。暂停后点击停止，核对 request_id 与 pause_version。进入数据库收尾后放行，检查 STOPPED、会话锁和已显示片段。回到旧标签页继续时，原版本不能再次取得执行权。并发调试建议只挂起当前线程。
