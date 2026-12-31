# 订单管理 Agent 人工确认（HITL）与断点恢复设计规格书

- **日期**：2026-12-30
- **状态**：待确认
- **实施模式**：分步引导教学（由开发者亲手逐步编写与验证，AI 助手不直接代写业务源码）

---

## 一、背景与目标

### 1. 业务意图（Why）
当前智能客服在遇到售后建单诉求时，仅能返回 `route="transfer"` 让用户手动打开弹窗从头填写订单与问题描述。现需引入基于 **LangGraph 原生 `interrupt()` + `AsyncSqliteSaver` 检查点持久化** 的企业级 **Human-in-the-Loop（人工确认与断点恢复）** 闭环：

> 当用户在对话中提出「帮我为这笔订单申请售后」时，Agent 先核实订单归属并生成工单草稿，随后暂停执行等待用户确认；用户即使刷新浏览器（甚至后端重启）仍能看到待确认草稿并继续操作；确认后调用现有 `create_ticket` 服务幂等建单，取消则直接礼貌收尾且不建单。

### 2. 目标（Goals）
1. **原生断点暂停与持久化恢复**：接入 LangGraph `AsyncSqliteSaver`，以稳定的 `thread_id`（绑定 `conversation_id`）将状态图断点持久化到本地 SQLite 文件。
2. **三态人工确认（Approve / Edit & Approve / Reject）**：草稿卡片只读锁定经后端核实的订单号，允许用户微调问题描述后点击「确认提交」，或点击「取消」放弃申请。
3. **跨刷新状态恢复**：`GET /api/agent/conversations/{conversation_id}` 在校验会话归属后返回当前挂起的待确认草稿，前端刷新或切换回该会话时自动重建确认卡片。
4. **严格的会话级互斥与防并发重复操作**：单会话同一时刻最多允许一个待确认草稿；待确认期间前后端共同阻止该会话发送新普通消息（不影响切换其他会话或新建对话），并防止多标签页同时确认/取消。

### 3. 非目标（Non-Goals）
- 第一版不支持同一会话内同时挂起多份待确认草稿。
- 不替换现有的手动「联系人工客服 / 转人工客服」弹窗兜底通道（大模型不可用时用户仍可走原手动入口建单）。
- 不在本期引入管理员在聊天窗口内审批工单的 HITL（本期聚焦客户申请售后建单场景）。

### 4. 反目标（Anti-Goals：即使功能跑通也视为失败的情况）
- **严禁前端传 `order_id` 决定建单归属**：前端确认请求不得提交或覆盖 `order_id`，订单必须完全由后端在生成草稿时锁定并在恢复时二次校验归属。
- **严禁在 `interrupt()` 之前提前写入工单表**，或因 LangGraph 节点重入（Node Re-entry）导致每次恢复重新生成不同的 `draft_id` / `idempotency_key` 或向 `agent_messages` 重复插入工具调用消息。
- **严禁在等待用户确认期间保持 SSE 长连接挂起不释放**。

---

## 二、用户已拍板的四大核心约束

1. **订单由后端锁定**：生成草稿时验证订单归属（必须属于当前登录用户与当前租户），将查到的真实 `order_id` 与展示用 `order_no` 写入草稿。前端仅只读展示 `order_no`；恢复请求只提交 `conversation_id`、`draft_id`、`action`（确认或取消）、修改后的 `question`。恢复执行时后端重新验证会话归属和订单归属。
2. **`interrupt()` 前只准备草稿，确认后才建单**：由于 LangGraph 恢复时会从暂停节点的开头重新执行，`draft_id` 和建单 `idempotency_key` 必须在进入 `interrupt()` 之前确定并固化在检查点状态中，重试时原样复用。确认后调用现有 `create_ticket`；取消时直接给出 `「已取消，未提交售后申请」` 的确定性回复。
3. **会话互斥由后端保证**：前端在待确认期间禁用当前会话输入框引导操作；后端在 `begin_turn` 拒绝待确认期间的新消息（返回 HTTP 409），并在恢复接口通过数据库原子 CAS 防止两个标签页同时确认或取消（冲突返回 HTTP 409）。暂停时立即结束本次 SSE 响应、释放流式请求锁与连接资源，同时保留可恢复的草稿状态。
4. **刷新后从会话详情恢复卡片**：使用稳定的 `thread_id = conversation_id` 关联会话与 LangGraph 检查点，检查点 SQLite 文件存放在持久化路径。会话详情接口通过归属校验后返回待确认草稿，前端据此重建待确认卡片；确认或取消时使用同一个 `thread_id` 调用 `Command(resume=...)` 恢复执行。

---

## 三、后端详细架构设计

### 1. 依赖与 Checkpointer 持久化生命周期
- **新增依赖**（写入 `backend/requirements.txt`）：
  - `langgraph-checkpoint-sqlite`（及配套异步驱动 `aiosqlite`），用于提供 `AsyncSqliteSaver`。
- **持久化路径配置**（`backend/app/core/config.py`）：
  - 在 `Settings` 中新增可选配置 `checkpoint_db_path: str = ""`（支持环境变量 `ORDER_CHECKPOINT_DB_PATH`）。
  - 辅助解析属性/函数 `resolved_checkpoint_path`：
    - 若显式配置了 `checkpoint_db_path`，按相对 `BACKEND_DIR` 或绝对路径解析；
    - 若未显式配置，则根据 `database_url` 自动派生同目录下的独立 SQLite 文件（例如默认 `backend/data/orders.db` 派生为 `backend/data/agent_checkpoints.sqlite`；测试环境 `tmp_path / "stream.db"` 自动派生为 `tmp_path / "stream.checkpoints.sqlite"`）。
    - **为什么与业务库分成两个同目录 SQLite 文件**：避免 `aiosqlite` 异步写检查点与同步 SQLAlchemy `Session` 写业务表在单文件上争抢 SQLite 文件写锁（`database is locked`），同时保证开发持久化与单元测试 `tmp_path` 天然隔离。
- **应用生命周期托管**（`backend/app/main.py`）：
  - 在 `lifespan(app)` 中通过 `async with AsyncSqliteSaver.from_conn_string(...) as checkpointer:` 初始化检查点保存器，执行 `await checkpointer.setup()` 确保检查点表就绪，并挂载到 `app.state.checkpointer`；应用停机时退出 `async with` 自动关闭底层 `aiosqlite` 连接。

### 2. 数据库模型与 Alembic 迁移
- **会话表扩展**（`backend/app/models/conversation.py`）：
  - 在 `Conversation`（`agent_conversations` 表）新增可空 JSON 列：
    ```python
    pending_draft: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    ```
  - 当会话处于挂起待确认态时，`pending_draft` 存储结构为：
    ```json
    {
      "draft_id": "32位hex",
      "request_id": "原发起轮次的turn.request_id",
      "order_id": "真实订单主键ID",
      "order_no": "展示订单号如NO-001",
      "question": "Agent生成的售后问题描述草稿"
    }
    ```
  - 当会话正常对话或草稿已确认/已取消后，`pending_draft` 清空为 `None`。
- 清空草稿必须写 SQL NULL，不能写 JSON 字面量 null。普通提问的 CAS 使用 `pending_draft IS NULL`。迁移后已有会话默认使用 SQL NULL，如有试运行数据，先将 JSON null 规范化为 SQL NULL。
- **新增业务决策表 `agent_ticket_drafts`**。每个草稿一行，主键为 `draft_id`，记录租户、用户、会话、原始 request_id、order_id、tool_call_id、幂等键、状态、确认后的 question、可空 ticket_id 和更新时间。对 (conversation_id, request_id) 建唯一约束。挂起时与会话草稿同事务写入，终态记录保留供重试核对。会话 JSON 只保存展示与定位信息，不单独决定是否允许建单。
- **数据库迁移**：Alembic 增加可空列、决策表及约束。升级验证旧会话可续聊，降级前先处理未完成草稿并备份决策记录。
- **响应模型**：在 `schemas/agent.py` 的 `AgentResult` 增加 `ticket: agentticketsResult | None = None`，确保引用类型已定义或完成前向引用解析。保留 `extra="forbid"`。仅后端凭真实工单构造该字段，模型输出协议不接受 ticket。普通回答和取消时为空。同步更新历史消息序列化、OpenAPI 和前端类型。

### 3. LangGraph 状态图拓扑与防节点重入设计

#### （1）可序列化的 `AgentGraphState`（`backend/app/schemas/agent.py`）
图状态只保存重启后仍可用的数据。数据库 Session、当前用户、请求连接与流写入器由每次请求重新注入，不写入检查点。恢复时同时核对业务库与检查点。
- `rounds: int`：已执行的模型轮数；
- `messages: list[dict]`：发往模型的完整消息列表（暂停恢复时不依赖上次 HTTP 请求的内存闭包）；
- `visible_ids: list[str]`：已核实的真实订单 ID 列表（用 `list[str]` 存储确保原生 JSON 可序列化）；
- `tool_calls: list[dict]`：当前轮次待执行的工具调用；
- `answering_tickets: bool`：是否刚执行过工单查询工具；
- `pending_draft: dict | None`：已在进入暂停节点前固化的售后工单草稿（含 `draft_id`、`idempotency_key`、`order_id`、`order_no`、`question`、`tool_call_id`）；
- `result: AgentResult | None`：本轮未完成时为 `None`；
- `disconnected: bool`：客户端是否已断开连接。
- `request_id: str`：原始业务轮次标识，恢复时保持不变。草稿也记录此 ID。

**同一 thread_id 的两种入口**

- 新提问先通过会话互斥与断点核对，按已完成历史和本次提问重建 messages，重新计算 visible_ids。显式传入新 request_id、rounds=0、tool_calls=[]、answering_tickets=False、pending_draft=None、result=None、disconnected=False。列表使用覆盖语义，避免将完整历史再次追加到已有状态。
- 恢复时沿用原 thread_id，只对匹配的挂起中断传入 `Command(resume=decision)`，不能用新提问初始化覆盖断点。decision 由后端根据已持久化的决策构造。
- 流结束时先识别实际中断并核对草稿，再处理断连和终态。仅当 `result is not None` 且轮次匹配才可完成，不能用字段是否存在判断。无中断且无结果时进入异常处理。

#### （2）两阶段节点拆分（避免恢复时重复准备草稿）
将售后建单拆分为 **“`tool_node` 准备并固化草稿” → “`confirm_ticket_node` 暂停等待与恢复执行”** 两个相邻节点：

```text
START ──► model ──(有 tool_calls)──► tools
            ▲                          │
            ├──(普通只读工具完成)───────┤
            │                          ▼ (产出了 pending_draft)
           END ◄──(确认建单或取消)── confirm_ticket (此处调用 interrupt)
```

1. **新增工具声明 `prepare_after_sales_ticket`**（`backend/app/services/agent.py` & `schemas/agent.py`）：
   - Pydantic 参数模型 `PrepareAfterSalesArgs`（`strict=True, extra="forbid"`）：
     - `order_ref: str`（必填，订单号如 `NO-001` 或订单 ID；系统提示词要求：若上下文尚不清楚用户指哪笔订单，先调 `lookup_orders` 查询；若用户有多笔订单且未指明哪一笔，先向用户追问确认是哪笔订单，确定唯一订单后再调用本工具生成售后草稿）；
     - `question: str`（必填，1~2000 字，Agent 归纳的售后申请原因草稿）。
2. **`tool_node` 中的草稿准备（在 `interrupt()` 之前的超步完成！）**：
   - `tool_node` 先将 `assistant(tool_calls)` 落库到 `agent_messages`；
   - 若调用的是原有的 5 个只读工具：按原逻辑执行并写回 `role="tool"` 消息；
   - 若调用的是 `prepare_after_sales_ticket`：
     - 在线程池中按 `current_user`（校验 `Order.username == current_user.username` 且同租户）查询匹配 `order_ref` 的订单：
       - **未找到或非本人订单**：不生成草稿、不暂停，直接向 `messages` 写入 `role="tool"` 错误观察结果 `{"error": "订单不存在或无权访问，请先与用户核实正确的订单号"}` 并落库，随后路由回 `"model"` 让模型提示用户；
       - **找到唯一归属订单 `order_row`**：若同一轮还有其他并行只读工具则先执行完其他只读工具，然后生成**唯一且固定的**：
         - `draft_id = uuid4().hex`
         - `idempotency_key = f"hitl-{draft_id}"`
         - 构造 `pending_draft` 字典写入 `AgentGraphState` 返回。
     - *(注：若模型异常地在同一轮发起了多个 `prepare_after_sales_ticket`，仅保留第一个有效草稿，其余直接写回 `role="tool"` 提示“单次仅支持确认一份售后草稿”。)*
   - `tool_node` 正常返回后，LangGraph 将包含 `pending_draft`（含固定 `draft_id` 与 `idempotency_key`）的检查点持久化到 SQLite！
3. **条件边 `route_after_tools`**：
   - `if state.get("disconnected"): return END`
   - `if state.get("pending_draft"): return "confirm_ticket"`
   - `return "model"`
4. **独立审批节点 `confirm_ticket_node`（唯一调用 `interrupt()` 的节点）**：
   - 从 `state["pending_draft"]` 读取已在上一超步固化的 `draft`（因此即使本节点在恢复或重试时从头重跑，`draft_id` 和 `idempotency_key` 永远不变，也不会重复向数据库插 `assistant(tool_calls)` 消息）。
   - 调用 `decision = interrupt({"draft_id": draft["draft_id"], "order_id": draft["order_id"], "order_no": draft["order_no"], "question": draft["question"]})`：
     - **首次运行**：在此立即挂起！
     - **恢复运行（收到 `Command(resume=decision)`）**： 先比对 decision、图草稿及业务决策记录中的 draft_id、request_id 和订单关联，核验当前锁与已保存的动作。任何不一致均停止写入并走核对流程。以下工具消息与最终回复统一在 complete_turn 事务内落库，节点内仅组装消息。
       - **分支 A（`decision["action"] == "cancel"`）**：
         - 向 `messages` 追加一条 `role="tool"`（`tool_call_id=draft["tool_call_id"]`，内容为 `{"status": "cancelled", "message": "用户已取消售后申请"}`）；
         - 直接返回确定性结果：`{"messages": messages, "pending_draft": None, "result": AgentResult(route="answer", order_id=draft["order_id"], message="已取消，未提交售后申请")}`。
       - **分支 B（`decision["action"] == "confirm"`）**：
         - 重新校验租户及本人订单归属，使用决策表冻结的 question 和幂等键调用现有 `create_ticket`。该服务允许管理员关联同租户其他客户订单，且可能先回放已有记录，因此本流程必须独立执行本人校验。服务内部单独提交，后续异常按第 4 节补偿。
         - 序列化新建的工单 `ticket_view = agentticketsResult.model_validate(ticket)`；
         - 向 `messages` 追加 `role="tool"`（`tool_call_id=draft["tool_call_id"]`，内容为 `{"status": "created", "ticket_code": ticket.code, "ticket_id": ticket.id, "order_no": draft["order_no"], "question": ticket.question}`），确保后续轮次用户追问“刚才建的工单号是多少”时模型能从历史消息准确作答；
         - 直接返回确定性结果：`{"messages": messages, "pending_draft": None, "result": AgentResult(route="answer", order_id=draft["order_id"], message=f"已为你提交订单 {draft['order_no']} 的售后申请（工单编号：{ticket.code}），可在下方查看处理进度。", ticket=ticket_view)}`。
   - `"confirm_ticket"` 节点执行完毕后通过固定边 `add_edge("confirm_ticket", END)` 直接抵达 `END`。

### 4. 会话并发互斥状态机（`backend/app/services/conversations.py`）

**区分业务轮次与执行锁**。ChatTurn.request_id 始终指向原始轮次，用于关联消息。新增 ChatTurn.lock_id 对应 Conversation.active_request_id。普通请求两者相同，恢复和补偿每次生成新的 lock_id。所有释放锁、续租、暂停与完成更新必须匹配当前 lock_id 并检查影响行数，失去锁时回滚本次事务，不覆盖新持有者的数据。

| 决策状态 | 允许操作 | 约束 |
| --- | --- | --- |
| 无挂起草稿 | 空闲时可发新消息 | 流式执行期间持有会话锁 |
| PENDING | 确认、编辑后确认、取消 | 只能选定一次动作 |
| CONFIRMING | 按已保存的描述继续建单或补齐结果 | 不允许改为取消或更换描述 |
| CANCELLING | 仅继续取消收尾 | 禁止建单 |
| CONFIRMED / CANCELLED | 查询最终结果，允许后续轮次 | 清空会话草稿，保留决策记录 |

**事务边界与并发控制**

1. `begin_turn`：校验会话归属。遇到过期锁或未完成轮次，先按下表核对。用一次条件更新检查会话归属、草稿为 SQL NULL、锁可用，写入新锁。活跃锁或未完成草稿返回 409。
2. `pause_turn`：确认图已持久化匹配的中断。按原锁条件在同一业务事务写入 PENDING 记录、会话草稿并释放锁。保留本轮 pending 消息。提交成功后才置 turn.finished=True、发送 approval_required 并结束 SSE。失败时保留可核对的轮次信息，不能由普通流的 finally 误标失败。
3. `begin_resume_turn`：先鉴权，越权返回 404。确认时校验去空白后的描述长度 1～2000 及订单归属，取消不依赖订单仍存在。先核对断点，再在同一业务事务执行以下两次条件更新，任一影响行数不为 1 则整体回滚并返回 409。
   - 唯一例外为缺失断点时的安全取消。后端必须重新确认断点确实缺失、业务状态为 PENDING、没有匹配工单且请求为 cancel。执行下述两次更新后直接走取消补偿，不调用 Command。断点错配或检查点库暂时不可用时不得推断为缺失。
   - 更新会话锁，WHERE 同时匹配会话 ID、当前用户及租户归属、`pending_draft["draft_id"].as_string() == payload.draft_id`、原始 request_id 和锁可用条件。写入新的 lock_id 和租约时间。不能只判断草稿非空，也不能仅在 Python 中比较 ID。
   - 更新同一草稿的决策行，限定所属用户、租户、会话、原始轮次与状态 PENDING。确认写入 CONFIRMING 并冻结编辑后的描述，取消写入 CANCELLING。提交后才恢复图。重复提交、过期草稿、相反动作均返回 409，前端重读详情。补偿任务只能续做原决策。
4. `complete_turn`：按锁和草稿 ID 校验写入资格。在同一业务事务中按原始 request_id 完成本轮消息，按 tool_call_id 去重工具结果，每轮只写一条最终回答，保存可选 content.ticket。更新终态及 ticket_id，清空会话草稿和锁。提交后才发送 done。普通问答不更新决策表。
5. `release_resume_lock`：异常或断连时在受保护的 finally 中仅释放本人仍持有的锁，保留已提交决策。沿用现有租约超时，超时接管须按读到的旧锁值和过期时间做 CAS。旧执行者不得再写会话结果。建单仍使用同一幂等键。

**检查点与业务库不一致时的恢复规则**

Ticket 是建单事实，决策表记录用户已选动作，Checkpoint 决定图能从哪里继续，Conversation.pending_draft 是界面展示副本。两份 SQLite 文件不共享事务。启动时扫描未完成轮次，访问异常会话或接管过期锁时再次核对。修复操作须先抢占会话锁，重新读取状态，活跃请求未过期时不得接管。查询工单使用租户、用户及固定幂等键，并核对订单和已冻结描述。

| 检测结果 | 处理方式 |
| --- | --- |
| 图已暂停，业务草稿尚未提交 | 仅在断点属于当前未完成轮次且无终态记录时，校验归属并补写 PENDING 和展示副本，不重复写消息 |
| 业务草稿存在，断点缺失或 ID 不符 | 不向其他断点发送 Command。无工单且尚未选择动作时允许经 CAS 安全取消并标记原轮次中断，禁止直接确认。已选动作按下面规则处理 |
| CONFIRMING 且已查到匹配工单 | 复用真实工单补齐工具结果、最终消息与 CONFIRMED 状态，不再创建，也不能取消 |
| CONFIRMING 且尚无工单 | 重新验证权限。匹配中断时恢复原决策，已消费中断时按图当前进度继续。断点丢失时仅在业务记录完整且能重新鉴权时使用冻结参数和原幂等键补做，否则保留记录等待人工核查 |
| CANCELLING 且无工单 | 恢复取消分支或补齐取消结果。若意外查到工单则停止并告警，禁止返回“未提交” |
| 图已结束但业务未收尾，或业务已完成但响应丢失 | 根据决策与真实工单补齐缺失结果或直接展示历史结果，不重复恢复已结束的图 |
| 业务已终结但仍有旧断点 | 按终态记录阻止旧草稿重现。隔离旧断点，确认无活跃执行后清理对应线程的失效状态，再由业务历史重建上下文。不得清理其他轮次的有效断点 |

无法安全判定时返回可识别的恢复异常，记录会话、轮次和草稿 ID，不记录用户描述。后台缺少当前用户授权上下文时只做核对，需写工单的补偿留到用户重新鉴权后执行。

### 5. 接口与 SSE 协议契约

1. **原提问流接口 `POST /api/agent/answer/stream`**：
   - 正常问答不变；
   - 当触发 `interrupt()` 暂停时，推送新增的 SSE 终态帧后正常关闭流：
     ```text
     event: approval_required
     data: {"conversation_id": "...", "title": "...", "draft": {"draft_id": "...", "order_id": "...", "order_no": "NO-001", "question": "..."}}
     ```
2. **新增断点恢复流接口 `POST /api/agent/answer/resume`**（同样挂在 `check_stream_rate_limiter` 与 `Depends(get_current_user)` 下）：
   - 请求体 `AgentResumeInput`：
     - `conversation_id: str`
     - `draft_id: str`
     - `action: Literal["confirm", "cancel"]`
     - `question: str | None = None`（`action="confirm"` 时必填，1~2000 字；**不接收 `order_id`**）
   - 在打开 SSE 前完成鉴权、参数检查及决策抢占。仅对有效中断执行 `Command(resume=...)`。响应依次推送 status、可选 delta 和 done。流开启后的异常通过 error 事件通知重新查询详情，不能改写已发送的 HTTP 状态码。
3. **会话详情接口 `GET /api/agent/conversations/{conversation_id}`**：
   - `ConversationDetail` 新增 `pending_draft: PendingTicketDraft | None = None` 和 `draft_status: Literal["PENDING", "CONFIRMING", "CANCELLING", "RECOVERY_REQUIRED"] | None = None`。仅返回展示字段，不暴露内部锁、幂等键。终态两者均为空。断点缺失且核实可安全取消时额外返回 `can_cancel=true`，默认 false。
   - 当会话存在挂起草稿时，该轮处于 `pending` 态的 `user` 提问保留在返回消息列表中，前端据此展示用户刚问的那句话 + 紧随其后的待确认草稿卡片。

---

## 四、前端交互与刷新恢复设计

1. **OpenAPI 契约导出与流解析器（`frontend/src/utils/answerStream.ts`）**：
   - 后端 Schema 更新后重新导出 `openapi.json` / `openapi.d.ts`；
   - `consumeAnswerStream` 支持两种合法终态帧：
     - `event: done` → 返回 `{ kind: "done", answer: ChatAnswer }`（或保持兼容结构）；
     - `event: approval_required` → 正常结束流读取（不抛“连接已中断”异常），返回待确认草稿对象 `PendingTicketDraft`。
   - 收到 error、409 或连接意外关闭时重读对应会话详情，不自动重复提交。
2. **Pinia 状态与刷新恢复（`frontend/src/stores/chat.ts`）**：
   - Store 新增 `pendingDraft: PendingTicketDraft | null` 和可编辑草稿文本 `draftQuestion: string`；
   - `visibleMessages(detail)`：当某条 `user` 消息为待确认轮次的提问时正常展示；若历史已完成的 `assistant` 消息 `content.ticket` 存在，还原 `ticket` 字段以在刷新后继续显示工单卡片；
   - `restore(detail)`：同步 `this.pendingDraft = detail.pending_draft ?? null` 与 `this.draftQuestion = detail.pending_draft?.question ?? ""`；切换会话或点击「新对话」时自动按目标会话切换/清空内存中的 `pendingDraft`（服务端草稿仍保存在原会话中，切回来还能继续确认！）。
3. **聊天页待确认草稿卡片（`frontend/src/views/ChatView.vue`）**：
   - 仅 PENDING 状态允许编辑和选择动作。CONFIRMING / CANCELLING 显示处理中并定时刷新当前会话详情，切换时停止刷新。RECOVERY_REQUIRED 显示恢复提示和刷新入口，仅当 can_cancel=true 才展示安全取消按钮。所有非空 draft_status 均禁用普通发送。
     - **关联订单**：只读展示 `pendingDraft.order_no`（不可下拉篡改）；
     - **问题描述**：`NInput` 文本域绑定 `draftQuestion`（预填 Agent 草稿，允许用户微调，1~2000 字）；
     - **操作按钮**：「确认提交」按钮（调用 `api.resumeStream({ conversation_id, draft_id, action: "confirm", question: draftQuestion })`）与「取消申请」按钮（调用 `action: "cancel"`）。
   - **输入框禁用引导**：当 `draftStatus !== null` 时，底部聊天输入框禁用，占位提示改为 `"请先确认或取消上方的售后申请草稿…"`；顶部历史会话下拉框与右上角「新对话」按钮在非请求进行中（`!busy`）时**保持可用**，允许自由切换会话。
   - Store 的 restore 同步 draftStatus 和 canCancel。确认成功、取消成功或切换会话时清理旧状态，忽略非当前会话返回的延迟响应。

---

## 五、验证与测试策略

1. **后端集成测试（`backend/tests/test_agent_hitl.py`）**：
   - 完整暂停与确认闭环：用户请求售后 → 模型调用 `prepare_after_sales_ticket` → 收到 `approval_required` 且此时数据库**尚未创建 Ticket**、`active_request_id` 已释放、`pending_draft` 已保存 → 查询会话详情包含 `pending_draft` → 调用 `/api/agent/answer/resume` 修改 `question` 并确认 → 成功调用 `create_ticket` 建单、返回工单编号、清空 `pending_draft` 且消息全部转为 `complete`；
   - 跨实例/模拟重启恢复：新建另一个共享同一临时 SQLite + Checkpoint 文件的 `create_app` 实例，直接调用 `/api/agent/answer/resume` 确认，验证借助业务库和检查点文件即可从断点恢复建单；
   - 取消分支：暂停后提交 `action="cancel"` → 返回 `「已取消，未提交售后申请」`、工单表无记录、`pending_draft` 清空且会话解锁可继续发新消息；
   - 安全与互斥校验：
     - 模型传入他人订单号时不会暂停建草稿；
     - 待确认期间向同一会话发普通新消息返回 `409`；
     - 同一 `draft_id` 重复确认或并发确认返回 `409` 且严格只创建 1 条工单；
     - 他人账号调用会话详情或恢复接口返回 `404`。
2. **前端测试（Vitest）**：
   - `answer-stream.test.ts` 覆盖 `approval_required` 终态解析；
   - `chat-store.test.ts` / `page-ui.test.ts` 覆盖从会话详情恢复待确认草稿卡片、禁用输入框与确认后渲染工单卡片。

### 必测的并发与故障恢复场景

使用独立数据库连接和可控制的执行顺序模拟并发，分别在持久化边界注入异常。每次恢复后同时检查工单数量、决策状态、消息数量、会话锁、图中断及页面显示。

| 场景 | 验收条件 |
| --- | --- |
| 原始请求 R1，恢复锁 R2，旧请求晚到释放锁 | 旧请求不能释放 R2。R2 完成 R1 的消息，锁清空后下一轮可发送 |
| D1 预读后被取消并创建 D2，再执行 D1 的更新 | 旧请求返回 409，D2 的锁、草稿与断点不变 |
| 两个标签页同时确认和取消 | 只有一个决策提交。取消胜出时零工单，确认胜出时仅一张工单 |
| 工单提交后、图结束后、done 发送前分别崩溃 | 重启后分别补齐结果或回放，保留用户编辑的描述，只有一张工单、一条对应工具结果和一条最终回复，不允许改为取消 |
| 旧会话迁移、确认或取消后再发消息 | 实际 SQL 查询 pending_draft IS NULL 为真，普通提问成功 |
| 验证 AgentResult 与前端契约 | 普通回复和取消兼容空 ticket，确认成功的 SSE 与刷新后的工单编号一致，额外未知字段仍被拒绝 |
| 同线程连续两轮及断连后重试 | 上轮 result、工具调用和断连标记不残留，历史消息不重复，恢复操作不清空原断点 |
| 图先暂停但业务写入失败、断点缺失、断点 ID 错配 | 按恢复表补写或阻止错误恢复，不能操作其他草稿，前端仅展示允许的操作 |
| 用户权限变化、租约过期后旧执行者返回 | 重新鉴权，无权时不建单，旧执行者不能覆盖新锁持有者的结果 |
