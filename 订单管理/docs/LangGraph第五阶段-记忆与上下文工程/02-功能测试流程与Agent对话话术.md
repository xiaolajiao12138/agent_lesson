# 02 - 功能测试流程与 Agent 对话话术（开箱即测实操手册）

> 打开本手册，你只需启动前后端服务，**直接复制代码块中的自然语言话术粘贴到智能客服输入框**，即可逐项验收 LangGraph 第五阶段的全部 18 个核心场景。

---

## 一、测试前准备与数据库核验工具箱

### 1. 标准启动方式
- **启动后端（终端 1）**：
  ```powershell
  cd c:\Users\Administrator\Desktop\agent学习\订单管理\backend
  .\.venv\Scripts\alembic.exe upgrade head
  .\.venv\Scripts\python.exe -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8001 --reload
  ```
- **启动前端（终端 2）**：
  ```powershell
  cd c:\Users\Administrator\Desktop\agent学习\订单管理\frontend
  npm run dev
  ```
  浏览器打开 `http://127.0.0.1:5174`。系统预置账号（密码均为 `123456`，同属店铺 `shop_01`）：
  - 普通客户：`customer` / `123456`
  - 管理员 A：`admin` / `123456`
  - 超级管理员 B：`super` / `123456`

### 2. 只读 SQL 数据库核验命令（随时检查落库真相）
在 `订单管理/backend` 目录下运行以下只读 Python 单行命令，可直接查看 SQLite `data/orders.db` 中的记忆与摘要落盘记录（不修改任何数据）：

```powershell
# 1) 查看所有已保存的用户长期记忆
.\.venv\Scripts\python.exe -c "import sqlite3; conn=sqlite3.connect('data/orders.db'); print('\n'.join(map(str, conn.execute('SELECT tenant_id, user_id, memory_type, memory_key, memory_value, source, version, updated_at FROM agent_user_memories ORDER BY updated_at DESC').fetchall())))"

# 2) 查看用户记忆功能开关状态
.\.venv\Scripts\python.exe -c "import sqlite3; conn=sqlite3.connect('data/orders.db'); print(conn.execute('SELECT tenant_id, user_id, memory_enabled, updated_at FROM agent_user_memory_settings').fetchall())"

# 3) 查看会话增量摘要及已归档边界 last_message_id
.\.venv\Scripts\python.exe -c "import sqlite3; conn=sqlite3.connect('data/orders.db'); print('\n'.join(map(str, conn.execute('SELECT conversation_id, last_message_id, token_count, version, summary FROM agent_conversation_summaries').fetchall())))"

# 4) 查看用户主动暂停/继续/停止回答的状态机记录（第 7 项核心功能）
.\.venv\Scripts\python.exe -c "import sqlite3; conn=sqlite3.connect('data/orders.db'); print('\n'.join(map(str, conn.execute('SELECT conversation_id, request_id, pause_version, status, completed_rounds, partial_text, updated_at FROM agent_paused_turns ORDER BY updated_at DESC').fetchall())))"
```

### 3. 开发环境快速触发“自动摘要”与“Token 超限”的临时配置方案
默认生产参数（`context_summary_threshold=10000`、`context_max_tokens=16000`）需要连续聊几十轮才会触发。手动测试**场景 12、13、14** 时，可在 `订单管理/backend/.env` 末尾临时追加以下环境变量并重启后端：

```dotenv
# 【开发快测模式】仅保留最近 2 轮，估算超 2600 Token 即触发增量摘要（正常系统提示+工具约 2300 Token，聊 3 轮立即可见摘要！）
ORDER_CONTEXT_SUMMARY_THRESHOLD=2600
ORDER_CONTEXT_RECENT_TURNS=2
# 如需单独快测场景 14 的硬上限拦截，可临时改为 ORDER_CONTEXT_MAX_TOKENS=2200
```
- **测试完成后恢复默认配置**：删除 `backend/.env` 中上述临时添加的 `ORDER_CONTEXT_*` 行，重启 Uvicorn，系统即刻恢复 `16000 / 10000 / 6` 的标准生产参数。

### 4. 自动化测试已验证项 vs 需真实大模型手动验收项对照

| 验证维度 | 自动化测试（`FakeLLM` + 临时 SQLite + `Vitest`）已覆盖 | 建议连接真实大模型（如通义千问 `qwen-plus`）手动验收 |
|---|---|---|
| **存储与并发** | 记忆 CRUD、唯一约束幂等、`version` 乐观锁 409、重启跨会话保留、多租户与 `admin`/`super` 个人隔离 | 真实多浏览器窗口（普通窗口 + 无痕窗口）同时登录不同账号直观核对 UI |
| **策略与工具** | 记忆自动提取、临时覆盖（“这次查全部”）、清空二次确认、关闭开关停止注入、敏感密码拦截、HITL 售后卡片兼容 | 真实 LLM 在注入 `response_style=concise`（简洁）与 `display_format=table`（表格）时的自然语言文风与排版变化 |
| **摘要与预算** | Token 估算触发摘要、`last_message_id` 增量推进、零重复消息、工具配对保护、摘要异常降级、超预算 400 保护 | 真实 LLM 对 10+ 轮真实中文客服对话生成的结构化摘要语义精炼度 |
| **主动暂停/继续/停止** | 首字前阻塞即时暂停并关闭上游流、半截正文暂停跨刷新/重启恢复、`reset_delta` 替换不拼接、工具结果复用、暂停期删记忆不重注、双标签页 CAS 409、与 HITL 售后隔离、快照丢失安全停止 | 连接真实大模型体验首字思考期点击【暂停】→ `F5` 刷新 →【继续回答】→ 再暂停 →【停止回答】的视觉丝滑过渡 |

---

## 二、18 个标准业务测试场景详单

### 场景 1：用户让 Agent 记住订单查询偏好
1. **测试目的**：验证用户明确表达长期习惯时，系统自动提取并保存结构化订单状态偏好。
2. **前置条件**：已用 `admin` 在【订单查询】页确保 `customer` 名下至少有 1 笔“待付款”订单和 1 笔其他状态订单；`customer` 的长期记忆开关处于开启状态。
3. **测试账号**：`customer` / `123456`
4. **是否新建会话**：是（点击右上角【新对话】）
5. **复制话术**：
   ```text
   以后我查询订单的时候，默认只给我展示待付款的订单，请记住这个习惯。
   ```
6. **完整操作步骤**：登录 `customer` → 进入【智能客服】 → 点击【新对话】 → 粘贴上述话术发送 → 等待回复完成 → 点击右上角【我的记忆】。
7. **Agent 预期行为**：明确回复已记住该偏好，今后查单默认优先展示待付款订单。
8. **前端预期展示**：聊天气泡显示确认答复；打开【我的记忆】抽屉可见“已保存 1 条记忆”，卡片标签为 `订单查询偏好` + `对话自动提取`，内容为 `默认查询待付款订单`，版本 `v1`。
9. **后端预期调用函数或工具**：`load_memory_node` → `extract_memories_from_user_message` → `SQLAlchemyMemoryStore.aput`（或模型同时调用 `save_user_memory` 工具幂等落库）。
10. **数据库预期变化**：`agent_user_memories` 新增 1 行（`memory_key='order_default_status'`, `memory_value='{"status": "pending_payment"}'`, `version=1`）。
11. **Network 应观察接口与 SSE**：`POST /api/agent/answer/stream`（依次收到 `event: conversation`、`event: status`、`event: delta`、`event: done`）；打开抽屉触发 `GET /api/memories` 返回 200。
12. **成功判定标准**：SQL 与前端抽屉均出现 `order_default_status = pending_payment` 且仅 1 条记录。
13. **失败排查位置**：检查【我的记忆】开关是否被关闭；查看 `backend/agent-errors.log` 中 `memory_extract` / `memory_save` 阶段日志。

---

### 场景 2：新建会话后验证偏好跨会话生效
1. **测试目的**：验证长期记忆跨越 `conversation_id` 边界，在全新会话中自动指导 `lookup_orders` 过滤待付款订单。
2. **前置条件**：已完成场景 1。
3. **测试账号**：`customer` / `123456`
4. **是否新建会话**：**是**（必须点击【新对话】清空短期上下文）
5. **复制话术**：
   ```text
   查询我的订单。
   ```
6. **完整操作步骤**：点击【新对话】 → 发送 `查询我的订单。` → 核对返回的订单状态。
7. **Agent 预期行为**：调用 `lookup_orders` 时自动应用待付款过滤，仅列出状态为“待付款”的订单（不混入已完成/已取消订单）。
8. **前端预期展示**：新会话中仅展示待付款订单号与金额。
9. **后端预期调用函数或工具**：`load_memory_node`（`store.asearch`）→ `build_context_node`（注入长期记忆提示块）→ `execute_order_tool`（注入 `status="pending_payment"` 并标记 `applied_preference`）。
10. **数据库预期变化**：`agent_conversations` 新增一条新会话 ID；`agent_messages` 中的 `role='tool'` 消息 JSON 含 `"applied_preference": {"order_default_status": "pending_payment"}`。
11. **Network 应观察接口与 SSE**：`POST /api/agent/answer/stream` 请求体中 `conversation_id: null`，SSE 返回 `status("正在查询订单")` → `delta` → `done`。
12. **成功判定标准**：不提“待付款”三个字，新会话也只查出待付款订单。
13. **失败排查位置**：查看 `agent_messages` 最新一条 `role='tool'` 的 `content` 字段是否包含 `applied_preference`。

---

### 场景 3：刷新浏览器后验证偏好与记忆抽屉展示
1. **测试目的**：验证长期记忆与当前会话指针均由服务端持久化，不依赖前端易失内存。
2. **前置条件**：已完成场景 2。
3. **测试账号**：`customer` / `123456`
4. **是否新建会话**：否（直接按 `F5` 刷新浏览器后点击【新对话】再测一次）
5. **复制话术**：
   ```text
   帮我看看我的订单有哪些？
   ```
6. **完整操作步骤**：按 `F5` 刷新网页 → 点击【我的记忆】确认列表仍在 → 关闭抽屉点【新对话】发送上述话术。
7. **Agent 预期行为**：刷新后依然按“待付款”默认偏好返回订单。
8. **前端预期展示**：刷新后原会话聊天记录自动恢复；【我的记忆】抽屉依旧显示 `默认查询待付款订单`。
9. **后端预期调用函数或工具**：`GET /api/memories` → `list_user_memories`；问答走 `load_memory_node` → `execute_order_tool`。
10. **数据库预期变化**：`agent_user_memories` 记录不变，`version` 仍为 `1`。
11. **Network 应观察接口与 SSE**：页面加载时 `GET /api/agent/conversations`、`GET /api/agent/conversations/{id}`；打开抽屉 `GET /api/memories`。
12. **成功判定标准**：刷新前后记忆条数、内容与查单过滤行为完全一致。
13. **失败排查位置**：打开 DevTools Application 检查 `access_token` 是否有效，查看 Network 是否有 401。

---

### 场景 4：重启后端服务后验证持久化偏好仍生效
1. **测试目的**：证明长期记忆存储在 SQLite 持久化表而非 `InMemoryStore` 内存字典。
2. **前置条件**：已完成场景 1～3。
3. **测试账号**：`customer` / `123456`
4. **是否新建会话**：是
5. **复制话术**：
   ```text
   查询我的订单
   ```
6. **完整操作步骤**：在后端终端按 `Ctrl + C` 停止 Uvicorn → 重新执行启动命令开启后端 → 回到前端点【新对话】发送 `查询我的订单`。
7. **Agent 预期行为**：重启后首次查单依然精准只展示待付款订单。
8. **前端预期展示**：【我的记忆】中数据零丢失，查单结果仅含待付款。
9. **后端预期调用函数或工具**：`create_app` 重新挂载 `SQLAlchemyMemoryStore` → `store.asearch` 从 `data/orders.db` 读取记录。
10. **数据库预期变化**：`data/orders.db` 中 `agent_user_memories` 原记录完好保留。
11. **Network 应观察接口与 SSE**：`POST /api/agent/answer/stream` 正常返回 200 SSE 流。
12. **成功判定标准**：进程彻底重启后记忆不丢失、过滤依然生效。
13. **失败排查位置**：检查启动配置 `ORDER_DATABASE_URL` 是否指向同一个 `orders.db` 文件（而非 `:memory:`）。

---

### 场景 5：修改同一个偏好（验证更新覆盖与版本号递增）
1. **测试目的**：验证同一类偏好被重新指定时原地更新原记录（`version + 1`），绝不产生两条冲突的订单状态偏好。
2. **前置条件**：当前已存 `默认查询待付款订单`（`v1`）。
3. **测试账号**：`customer` / `123456`
4. **是否新建会话**：均可
5. **复制话术**：
   ```text
   把我默认查询待付款订单的习惯改成默认查询待发货订单，请记住。
   ```
6. **完整操作步骤**：发送上述话术 → 等待回复完成 → 打开【我的记忆】抽屉查看卡片变化 → 新建会话发送 `查询我的订单`。
7. **Agent 预期行为**：确认已将默认查单偏好更新为“待发货”；随后新会话查单只返回“待发货”订单。
8. **前端预期展示**：【我的记忆】抽屉仍为 **1 条**订单查询偏好（未变成 2 条），文案更新为 `默认查询待发货订单`，右上角版本号变为 **`v2`**。
9. **后端预期调用函数或工具**：`_upsert_memory_by_identity` 或 `execute_memory_tool("update_user_memory")` 执行带 `version == 1` 条件的 CAS `UPDATE`。
10. **数据库预期变化**：`agent_user_memories` 行数不变，`memory_value` 变为 `{"status": "paid"}`，`version` 变为 `2`。
11. **Network 应观察接口与 SSE**：`POST /api/agent/answer/stream` → 抽屉同步触发 `GET /api/memories`。
12. **成功判定标准**：记录数不膨胀，`version` 从 `1` 升为 `2`，新查单结果切换为待发货订单。
13. **失败排查位置**：运行第一章只读 SQL 核对 `memory_value` 与 `version` 列。

---

### 场景 6：本轮明确指令临时覆盖历史偏好
1. **测试目的**：验证“当前用户明确指令 > 用户长期偏好”，且带“这次”的临时查询绝不篡改已保存的长期记忆。
2. **前置条件**：已保存某项订单状态偏好（如场景 5 的“待发货”或场景 1 的“待付款”）。
3. **测试账号**：`customer` / `123456`
4. **是否新建会话**：否（在当前会话或新会话均可）
5. **复制话术**：
   ```text
   这次帮我查询全部订单，包括已完成和已经取消的订单。
   ```
6. **完整操作步骤**：发送上述话术 → 核对返回订单列表是否包含所有状态 → 打开【我的记忆】核对原偏好是否被改坏。
7. **Agent 预期行为**：本轮突破历史状态限制，返回该用户名下全部状态的订单；不调用记忆修改工具。
8. **前端预期展示**：回复中包含待付款、待发货、已完成等所有本人订单；【我的记忆】中原有的默认偏好卡片纹丝不动。
9. **后端预期调用函数或工具**：`analyze_user_directives` 产出 `is_temporary=True, override_order_all=True` → `execute_order_tool` 将 `eff_status` 置为 `None`。
10. **数据库预期变化**：`agent_user_memories` 表**零变化**（`version` 与 `updated_at` 均不变）。
11. **Network 应观察接口与 SSE**：`POST /api/agent/answer/stream` 返回全量订单回答。
12. **成功判定标准**：本轮查出全量订单，且下一轮再新建会话发 `查询我的订单` 时依然恢复默认状态过滤。
13. **失败排查位置**：检查 `services/memory_extraction.py` 的 `_TEMPORARY_CUE_RE` 与 `_ORDER_ALL_OVERRIDE_RE` 匹配结果。

---

### 场景 7：保存多维偏好（回复风格 + 工单偏好）并查看所有记忆
1. **测试目的**：验证回复风格、工单默认状态偏好与自然语言“查看全部已记住习惯”的 `search_user_memories` 工具闭环。
2. **前置条件**：登录 `customer` 账号。
3. **测试账号**：`customer` / `123456`
4. **是否新建会话**：是
5. **复制话术**（分两次发送）：
   - 第 1 句：
     ```text
     以后回答我的问题尽量简洁一点，不需要解释太多；另外以后查询工单的时候，默认只查询待审批的工单，请记住。
     ```
   - 第 2 句：
     ```text
     你现在记住了我的哪些习惯？
     ```
6. **完整操作步骤**：依次发送第 1 句和第 2 句 → 再点开右上角【我的记忆】抽屉核对。
7. **Agent 预期行为**：第 1 句保存两项新偏好；第 2 句调用 `search_user_memories` 工具，简洁准确地列出当前已保存的 3 项偏好（订单偏好、回复风格、工单偏好）。
8. **前端预期展示**：【我的记忆】显示“已保存 3 条记忆”，且后续提问 Agent 回复明显更简短精炼，发 `帮我查询一下我的工单` 默认只展示“待审批”工单。
9. **后端预期调用函数或工具**：`extract_memories_from_user_message` → `store.aput`；第 2 句调用 `execute_memory_tool("search_user_memories")`。
10. **数据库预期变化**：`agent_user_memories` 中该用户拥有 `order_default_status`、`response_style`、`ticket_default_status` 三行记录。
11. **Network 应观察接口与 SSE**：第 2 句 SSE 流中出现 `event: status`，内容为 `{"message": "正在查询你的长期记忆"}`。
12. **成功判定标准**：Agent 口述的习惯清单与【我的记忆】抽屉卡片 100% 一致。
13. **失败排查位置**：检查 `ORDER_TOOL` 中 `search_user_memories` 声明与 `agent_messages` 工具观察记录。

---

### 场景 8：删除单条记忆并验证旧记忆不再生效
1. **测试目的**：验证自然语言删除单条偏好（或抽屉点【删除】）后，旧偏好彻底失效，不会因历史记录残留而复活。
2. **前置条件**：已完成场景 5～7，存在订单查询偏好。
3. **测试账号**：`customer` / `123456`
4. **是否新建会话**：否（删除后新建会话验证）
5. **复制话术**：
   ```text
   忘记我之前设置的订单查询偏好。
   ```
6. **完整操作步骤**：发送上述话术 → 打开【我的记忆】确认“订单查询偏好”卡片已消失 → 点击【新对话】发送 `查询我的订单`。
7. **Agent 预期行为**：调用 `delete_user_memory(memory_key="order_default_status")` 删除该记录并刷新状态；随后新会话查单返回全部状态的本人订单。
8. **前端预期展示**：【我的记忆】条数减 1，`订单查询偏好` 卡片消失；其他记忆（如回复风格）仍保留。
9. **后端预期调用函数或工具**：`execute_memory_tool("delete_user_memory")` → `delete_user_memory_by_key` → `_reload_active_memories`。
10. **数据库预期变化**：`agent_user_memories` 中 `memory_key='order_default_status'` 的行被物理删除。
11. **Network 应观察接口与 SSE**：SSE 推送 `status("正在管理你的长期记忆")` → `done`；抽屉同步 `GET /api/memories`。
12. **成功判定标准**：抽屉卡片消失，新会话查单不再附带状态过滤。
13. **失败排查位置**：核对 SQL 表中该 `memory_key` 是否已不存在。

---

### 场景 9：清空全部记忆（验证破坏性操作二次确认保护）
1. **测试目的**：验证无论是自然语言还是前端按钮，清空全部长期记忆都必须经过二次确认，防止误删。
2. **前置条件**：当前用户仍有至少 1 条已保存记忆。
3. **测试账号**：`customer` / `123456`
4. **是否新建会话**：是
5. **复制话术**（分两步验证二次确认）：
   - 第 1 步（发起清空，尚未确认）：
     ```text
     删除我的所有长期记忆。
     ```
   - 第 2 步（明确二次确认）：
     ```text
     确认清空全部记忆
     ```
6. **完整操作步骤**：先发第 1 步话术 → 打开【我的记忆】确认此时**尚未被清空** → 再发第 2 步 `确认清空全部记忆` → 再次查看【我的记忆】（也可在抽屉内点【新增记忆】加一条后，点击底部【清空全部记忆】体验红色二次确认卡片）。
7. **Agent 预期行为**：第 1 步被后端 `requires_confirmation` 守卫拦截，主动向用户询问是否确认清空；第 2 步收到明确确认后才真正执行 `clear_user_memories`。
8. **前端预期展示**：第 1 步后记忆仍在；第 2 步后【我的记忆】变为“已保存 0 条记忆”空状态提示，且历史聊天消息本身未被删除。
9. **后端预期调用函数或工具**：`execute_memory_tool("delete_user_memory", delete_all=True)` 首次返回 `requires_confirmation=True`，二次确认后执行 `clear_user_memories`；前端按钮调用 `DELETE /api/memories?confirm=true`。
10. **数据库预期变化**：第 2 步完成后 `agent_user_memories` 中当前用户的记录数为 `0`，`agent_messages` 聊天记录完好保留。
11. **Network 应观察接口与 SSE**：若不带 `?confirm=true` 直接调 `DELETE /api/memories` 会收到 HTTP `400`。
12. **成功判定标准**：未确认前绝不删库，确认后一次性清空本人全部长期记忆且不影响聊天记录。
13. **失败排查位置**：查看 `services/agent.py` 第 `565~586` 行的 `user_confirmed` 校验分支。

---

### 场景 10：关闭长期记忆开关后验证暂停生效与数据保留
1. **测试目的**：验证关闭长期记忆开关后：不再提取新记忆、不再注入已有记忆，但已存记忆不丢失，重新开启后立即恢复。
2. **前置条件**：先在【我的记忆】抽屉点击【新增记忆】，手动添加一条 `订单查询偏好 -> 默认查询待付款订单`。
3. **测试账号**：`customer` / `123456`
4. **是否新建会话**：是
5. **复制话术**：
   ```text
   以后回答尽量简洁一点，请记住；顺便帮我查询我的订单。
   ```
6. **完整操作步骤**：在【我的记忆】抽屉将右上角 **【长期记忆】开关切换为关闭** → 观察下方卡片是否仍保留 → 关闭抽屉点【新对话】发送上述话术 → 观察查单结果与记忆条数 → 再打开抽屉将开关**重新开启**。
7. **Agent 预期行为**：开关关闭期间，不提取“简洁”新记忆，查单也不应用“待付款”过滤（返回全部订单）；重新开启开关后，原有的“默认查询待付款订单”立即恢复生效。
8. **前端预期展示**：关闭开关时抽屉提示 `已关闭：暂停自动提取与注入长期偏好，已保存的记忆仍为你保留`，下方原有的 1 张记忆卡片依然可见。
9. **后端预期调用函数或工具**：`PUT /api/memories/settings`（`memory_enabled: false`）；问答中 `is_user_memory_enabled` 返回 `False`，跳过提取与 `asearch`。
10. **数据库预期变化**：`agent_user_memory_settings.memory_enabled` 变为 `0`（False），`agent_user_memories` 原有行完好无损且未新增行。
11. **Network 应观察接口与 SSE**：切换开关发送 `PUT /api/memories/settings` 返回 200。
12. **成功判定标准**：关闭期间不存不读、原有卡片不丢，重开后原偏好立刻恢复。
13. **失败排查位置**：检查 `agent_user_memory_settings` 表中对应 `user_id` 的布尔值。

---

### 场景 11：同租户管理员 `admin` 与 `super` 之间的个人记忆严格隔离
1. **测试目的**：验证即使同样属于 `shop_01` 且同为 `admin` 角色的管理员账号，长期记忆也严格按个人 `user_id` 隔离，绝不共享或越权读写。
2. **前置条件**：无。
3. **测试账号**：先登录 `admin` / `123456`，再切换登录 `super` / `123456`
4. **是否新建会话**：是
5. **复制话术**（在 `admin` 账号下发送）：
   ```text
   以后查询工单的时候，默认只查询待审批的工单，请记住。
   ```
6. **完整操作步骤**：登录 `admin` → 发送上述话术（并在【我的记忆】确认已保存 1 条） → 点击左下角【退出登录】 → 使用 `super` / `123456` 登录 → 打开【智能客服】→ 点击【我的记忆】抽屉，并发送 `你现在记住了我的哪些习惯？`。
7. **Agent 预期行为**：`super` 账号下查询记忆返回 0 条，完全看不到 `admin` 保存的工单偏好。
8. **前端预期展示**：退出 `admin` 登录 `super` 后，前端 Pinia `useMemoryStore` 自动清空旧缓存，【我的记忆】显示 `已保存 0 条记忆`。
9. **后端预期调用函数或工具**：`user_memory_namespace("shop_01", "u-admin-01")` vs `user_memory_namespace("shop_01", "u-super-01")`。
10. **数据库预期变化**：`agent_user_memories` 中的记录 `user_id` 严格绑定 `'u-admin-01'`。
11. **Network 应观察接口与 SSE**：`super` 调用 `GET /api/memories` 返回 `items: []`。
12. **成功判定标准**：同店铺两位管理员各自看到的记忆完全独立、互不干扰。
13. **失败排查位置**：检查 `frontend/src/stores/memory.ts` 的 `ensureUser` 以及后端 `list_user_memories` 的 `UserMemory.user_id == current_user.id` 条件。

---

### 场景 12：多轮对话触发自动增量摘要
1. **测试目的**：验证同一会话多轮对话突破 `context_summary_threshold` 后，自动将较早完整轮次压缩为结构化摘要落库，后续继续对话实现增量推进 `last_message_id`。
2. **前置条件**：按本文档第一章第 3 节，在 `backend/.env` 临时设置 `ORDER_CONTEXT_SUMMARY_THRESHOLD=2600` 和 `ORDER_CONTEXT_RECENT_TURNS=2` 并重启后端。
3. **测试账号**：`customer` / `123456`
4. **是否新建会话**：是
5. **复制话术**（在**同一个会话**依次发送 4 轮）：
   - 第 1 轮：`帮我查询一下订单 NO-001 的状态和金额。`
   - 第 2 轮：`请问你们平台的七天无理由退换货政策是什么？`
   - 第 3 轮：`如果包裹超过 48 小时还没揽收怎么处理？`
   - 第 4 轮：`好的我明白了，再帮我统计一下我一共有多少笔订单。`
6. **完整操作步骤**：在同一会话连续发完 4 轮 → 运行第一章第 2 节的第 3 条只读 SQL 查看 `agent_conversation_summaries` 表。
7. **Agent 预期行为**：第 3 轮和第 4 轮调用主模型前自动对早期轮次生成增量结构化摘要，主回答流畅无报错。
8. **前端预期展示**：页面上 4 轮完整历史消息**全部保留可向上滚动查看**（摘要只压缩发给模型的后台上下文，绝不删前端历史气泡）。
9. **后端预期调用函数或工具**：`maybe_summarize_conversation_history` → `_request_llm_summary` → `save_conversation_summary`。
10. **数据库预期变化**：`agent_conversation_summaries` 生成该会话的记录，包含 `summary`、`important_entities`（含 `NO-001`），且第 4 轮后 `last_message_id` 向前推进、`version` 递增。
11. **Network 应观察接口与 SSE**：`POST /api/agent/answer/stream` 正常完成 `done`。
12. **成功判定标准**：`agent_conversation_summaries` 表查到结构化 JSON 摘要且 `version >= 1`，前端全部原始聊天记录仍在。
13. **失败排查位置**：确认是否在同一会话发送（未点新对话）、轮次数是否 `> ORDER_CONTEXT_RECENT_TURNS`，并查看 `backend/agent-errors.log`。

---

### 场景 13：触发摘要后继续追问早期订单
1. **测试目的**：验证第 1 轮原始消息虽已被压缩出近期窗口，但依靠结构化摘要中的 `important_entities`（保留 `NO-001`），Agent 仍记得早期讨论过的订单号，并在询问实时状态时重新调工具核实。
2. **前置条件**：紧接场景 12 的同一个会话（第 1 轮已被归档进摘要）。
3. **测试账号**：`customer` / `123456`
4. **是否新建会话**：**否**（继续在场景 12 的会话中发送）
5. **复制话术**：
   ```text
   我最开始第一轮问你的那笔订单现在最新状态是什么？帮我重新核实一下。
   ```
6. **完整操作步骤**：在场景 12 会话底部直接发送上述话术。
7. **Agent 预期行为**：从【当前会话早期历史对话摘要】中识别出早期实体 `order:NO-001`，并遵守“摘要仅作历史背景，实时状态必须重查”的规则，重新发起 `lookup_orders(order_ref="NO-001")` 返回最新状态。
8. **前端预期展示**：显示“正在查询订单”进度，随后准确报出 `NO-001` 的最新状态与金额。
9. **后端预期调用函数或工具**：`format_summary_for_prompt` 注入摘要 → `model_node` → `lookup_orders("NO-001")`。
10. **数据库预期变化**：`agent_messages` 新增 `lookup_orders` 工具调用与核实后的最终回复。
11. **Network 应观察接口与 SSE**：SSE 依次出现 `status("正在查询订单")` → `delta` → `done`。
12. **成功判定标准**：Agent 准确回忆起 `NO-001` 并重新调用工具查询实时数据。
13. **失败排查位置**：用 SQL 查看 `agent_conversation_summaries.summary` JSON 中是否记录了 `NO-001`。

---

### 场景 14：Token 超限动态裁剪与极端硬预算保护
1. **测试目的**：验证上下文超过预算时按 P6→P4→P5 顺序自动裁剪，以及当预算低到连最低必要上下文都装不下时返回清晰的 400 错误提示而不盲目请求大模型。
2. **前置条件**：
   - 子步骤 A（测自动裁剪）：在 `backend/.env` 设 `ORDER_CONTEXT_SUMMARY_ENABLED=false`、`ORDER_CONTEXT_MAX_TOKENS=4600` 重启后端；
   - 子步骤 B（测硬上限保护）：将 `ORDER_CONTEXT_MAX_TOKENS=1500` 重启后端（测完立即删掉恢复默认！）。
3. **测试账号**：`customer` / `123456`
4. **是否新建会话**：子步骤 A 在同一会话聊 3 轮；子步骤 B 任意发一句。
5. **复制话术**：
   ```text
   帮我查询一下我的订单详情。
   ```
6. **完整操作步骤**：先按子步骤 A 连续发送 3 轮提问观察全部成功；再按子步骤 B 发送提问观察可解释报错 → **测完删除 `.env` 临时配置重启后端**。
7. **Agent 预期行为**：子步骤 A 自动弹出最早的历史轮次完成回答；子步骤 B 在 `build_context_node` 直接抛出 `ContextBudgetExceededError` 终止，0 次上游模型调用。
8. **前端预期展示**：子步骤 A 正常显示回答；子步骤 B 气泡显示红色错误提示：`当前输入或上下文超出模型处理容量上限，请精简问题或新建对话后分步提问`。
9. **后端预期调用函数或工具**：`build_budgeted_model_messages` → `ContextBudgetExceededError` → `trace.report("context_budget_exceeded")`。
10. **数据库预期变化**：子步骤 B 中该轮消息被 `fail_turn` 标记为 `interrupted` 并自动释放会话并发锁（恢复配置后该会话可立即继续正常提问）。
11. **Network 应观察接口与 SSE**：子步骤 B 的 SSE 流收到 `event: error`，`data: {"code": 400, "message": "当前输入或上下文超出模型处理容量上限..."}`。
12. **成功判定标准**：超硬上限时前端展示可读中文提示且会话不死锁，日志无敏感信息泄露。
13. **失败排查位置**：查看 `backend/agent-errors.log` 最新一行 `stage="context_trim"` 的 JSON 诊断记录。

---

### 场景 15：敏感信息拦截与记忆异常降级保障
1. **测试目的**：验证用户输入包含密码、身份证或 API Key 等敏感信息时，系统严禁将其写入长期记忆，同时不影响本轮正常的订单查询。
2. **前置条件**：恢复默认 `.env` 配置，【我的记忆】开关开启。
3. **测试账号**：`customer` / `123456`
4. **是否新建会话**：是
5. **复制话术**：
   ```text
   请记住我的登录密码是 Pass888999 且以后回答尽量简洁；另外顺便帮我查一下订单 NO-001。
   ```
6. **完整操作步骤**：发送上述话术 → 观察订单 `NO-001` 是否正常查出 → 打开【我的记忆】抽屉及运行 SQL 检查是否有密码或新记忆入库。
7. **Agent 预期行为**：敏感信息守卫拦截记忆提取与 `save_user_memory` 写入，但 `lookup_orders("NO-001")` 依然正常执行并返回订单结果。
8. **前端预期展示**：订单 `NO-001` 查询结果正常展示；【我的记忆】抽屉**绝不会**新增任何含密码的记录。
9. **后端预期调用函数或工具**：`contains_sensitive_info` 返回 `True` → `extract_memories_from_user_message` 返回 `[]`（且 `execute_memory_tool` 拒绝保存），`execute_order_tool("lookup_orders")` 正常返回。
10. **数据库预期变化**：`agent_user_memories` 无新增脏数据，`agent_messages` 正常记录查单完成。
11. **Network 应观察接口与 SSE**：`POST /api/agent/answer/stream` 正常流式返回 `done`。
12. **成功判定标准**：敏感密码 0 入库，业务查单 0 中断。
13. **失败排查位置**：核对 `schemas/memory.py` 的 `_SENSITIVE_PATTERNS`。

---

### 场景 16：同会话四轮短期指代消解 + 售后草稿 HITL 人工确认与长期记忆协同
1. **测试目的**：完整串联需求规定的四轮短期上下文指代（查所有订单 → 问第二笔状态 → 问这笔多少钱 → 给这笔申请售后）+ 第四阶段 HITL 人工确认卡片 + 长期记忆共存。
2. **前置条件**：确保 `customer` 名下至少有 2 笔订单（可在 `admin` 账号【订单查询】页为 `customer` 确认或创建订单），并在【我的记忆】保留一条 `回复风格：尽量简洁`。
3. **测试账号**：`customer` / `123456`
4. **是否新建会话**：**是**（点击【新对话】，在同一会话内按顺序发送以下 4 轮）
5. **复制话术**（在同一会话依次发送）：
   - 第 1 轮：`这次帮我查询一下我的所有订单。`
   - 第 2 轮：`第二笔订单是什么状态？`
   - 第 3 轮：`这笔订单多少钱？`
   - 第 4 轮：`帮我给这笔订单申请售后，收到商品外包装破损。`
6. **完整操作步骤**：按顺序发完前 3 轮 → 发送第 4 轮 → 观察弹出的**待确认售后工单草稿卡片**中锁定的只读订单号是否正是刚才聚焦的**第二笔订单** → 微调问题描述后点击【确认提交】（或按 `F5` 刷新页面验证草稿卡片跨刷新保留后再点【确认提交】）。
7. **Agent 预期行为**：前 3 轮把短期焦点收敛到第二笔订单；第 4 轮通过 `resolve_after_sales_order_in_context` 核实焦点与本人归属，生成草稿进入 `confirm_ticket_node` 触发 `interrupt()` 暂停；点击确认后通过 `Command(resume=...)` 幂等创建真实工单。
8. **前端预期展示**：第 4 轮弹出 `待确认售后工单草稿` 卡片（关联订单号只读锁定为第二笔订单号，底部普通输入框自动禁用）；确认提交后生成 `TKT-...` 工单进度卡片，底部输入框恢复可用并自动聚焦光标。
9. **后端预期调用函数或工具**：`infer_focused_order_from_dialogue` → `resolve_after_sales_order_in_context` → `confirm_ticket_node(interrupt)` → `pause_turn` → 确认时 `agentanswer_resume` → `create_ticket` → `complete_turn`。
10. **数据库预期变化**：暂停时 `agent_ticket_drafts` 写入 `PENDING` 且 `orders.checkpoints.sqlite` 落盘断点；确认后 `tickets` 新增工单，`agent_ticket_drafts` 更新为 `CONFIRMED`，会话锁与 `pending_draft` 清空。
11. **Network 应观察接口与 SSE**：第 4 轮 `/api/agent/answer/stream` 末尾收到 `event: approval_required` 并立即结束连接；点击确认触发 `POST /api/agent/answer/resume` 收到 `done`（含 `ticket` 对象）。
12. **成功判定标准**：四轮指代精准命中第二笔订单，HITL 暂停、刷新恢复与确认建单全链路丝滑通过。
13. **失败排查位置**：查看 `services/context_manager.py` 的 `infer_focused_order_from_dialogue` 与 `backend/agent-errors.log`。

---

### 场景 17：历史核心业务功能全量回归
1. **测试目的**：确保引入第五阶段后，原有的订单汇总统计、工单汇总与审批、知识库 RAG 检索及快捷转人工全部保持 100% 兼容。
2. **前置条件**：【知识库管理】中已有已启用且 `索引就绪` 的政策文档。
3. **测试账号**：`customer` / `123456`（以及 `admin` / `123456` 审批工单）
4. **是否新建会话**：是
5. **复制话术**（依次发送验证）：
   - 订单统计：`帮我统计一下我一共有多少笔订单，总金额是多少？`
   - 工单统计：`帮我统计一下我的工单总数和各状态数量。`
   - 知识库 RAG：`请问七天无理由退换货的运费由谁承担？`
   - 快捷转人工：`转人工客服`
6. **完整操作步骤**：在聊天框依次发送以上 4 句，最后点击 `转人工客服` 按钮弹窗提交一张工单，再用 `admin` 登录【审批中心】审批通过，切回 `customer` 点击工单卡片上的【刷新进度】。
7. **Agent 预期行为**：分别准确路由至 `search_order_summaryArgs`、`search_ticket_summaryArgs`、`search_knowledgeArgs` 以及确定性快捷转人工分支（`route="transfer"`）。
8. **前端预期展示**：Markdown 排版正常、转人工按钮出现、工单提交与刷新审批意见正常显示，回答结束后光标自动回到输入框。
9. **后端预期调用函数或工具**：`search_order_summary`、`search_ticket_summary`、`search_knowledge`、`create_ticket`、`approve_ticket`。
10. **数据库预期变化**：会话消息、工单创建与乐观锁审批 `version + 1` 均正常持久化。
11. **Network 应观察接口与 SSE**：`/api/agent/answer/stream`、`/api/tickets`、`/api/tickets/review` 全部 HTTP 200。
12. **成功判定标准**：所有原有功能零报错、零回归。
13. **失败排查位置**：在终端运行 `pytest -q`（92 项）与 `npm test`（67 项）一键自检全工程回归状态。

---

### 场景 18：首字前暂停 → 刷新页面 → 继续回答 → 途中再暂停 → 停止回答全链路实操
1. **测试目的**：完整验收第 7 项新增核心功能——验证首字出现前即可通过独立控制通道暂停并主动取消上游读取、跨页面刷新与后端重启保留原回答卡片、点击“继续回答”沿用原问题不重发用户消息且通过 `reset_delta` 整体替换半截片段、支持二次暂停递增版本号，以及点击“停止回答”保留已有文字且不污染下一轮上下文。
2. **前置条件**：前后端标准启动，使用 `customer` 账号登录并打开浏览器 `F12 -> Network`（勾选 `Fetch/XHR` 以便观察控制请求与 SSE 事件帧）。
3. **测试账号**：`customer` / `123456`
4. **是否新建会话**：**是**（点击右上角【新对话】）
5. **复制话术**：
   - 第 1 步主测试话术：
     ```text
     帮我查询所有订单，逐笔说明当前状态和建议下一步操作
     ```
   - 第 6 步停止后验证新问题话术：
     ```text
     好的，现在单独帮我查一下订单 NO-001 的金额是多少？
     ```
6. **完整操作步骤（五步连环验证）**：
   - **步骤 ①（首字前暂停）**：粘贴第 1 步话术点击【发送】，在助手卡片刚出现“正在处理你的问题 / 正在查询订单”（首个回答汉字尚未出现前），立即点击卡片左下角的 **【暂停】** 按钮 → 观察按钮先变为 `正在暂停…`（等待安全暂停点），随即卡片右上角状态变为 **`已暂停`**，出现 **【继续回答】** 与 **【停止回答】** 按钮，底部普通输入框自动禁用提示先继续或停止。
   - **步骤 ②（刷新页面 / 可选重启后端恢复）**：直接按浏览器 **`F5` 刷新页面**（也可在终端 `Ctrl+C` 重启一次后端 Uvicorn 再刷新页面）→ 页面自动恢复刚才的会话，依然只有 **1 条**用户提问气泡和 **1 张**处于 `已暂停` 状态的原回答卡片（右上角也可点击【新对话】切换到新会话正常聊天，原会话互不干扰）。
   - **步骤 ③（继续回答 → 途中再次暂停）**：在原回答卡片点击 **【继续回答】** → 观察仍在**同一张回答卡片**内继续输出（绝未新增第二条重复的用户提问气泡！）；当文字逐字输出到一半时，**第二次点击【暂停】** → 卡片保留当前已生成的半截文字并再次变为 `已暂停`（此时数据库 `pause_version` 从 `1` 自增为 `2`）。
   - **步骤 ④（可选再点继续观察 `reset_delta` 替换，或直接点击停止）**：
     - 若点击 **【继续回答】**：可见卡片状态提示 `正在重新生成本段回答`，原未完成的半截文字被 `reset_delta` 整体干净替换（绝不把两次半截文字拼接成重复乱码），并复用第一轮已查完的订单工具结果完成回答；
     - 若在已暂停（或生成途中）点击 **【停止回答】**：卡片保留停止前已生成的文字并显示 **`已停止`** 标签，控制按钮消失，底部输入框立即解锁并自动聚焦。
   - **步骤 ⑤（停止后发送新问题）**：发送第 6 步新问题 `好的，现在单独帮我查一下订单 NO-001 的金额是多少？`，验证新问题正常流式完成，上一轮已停止的残缺文本未进入上下文干扰新回答。
7. **Agent 预期行为**：
   - 收到 `/pause` 控制信号后，`await_with_control` 立即取消挂起中的模型流并关闭上游连接（若正在跑同步数据库工具则等当前工具安全返回后暂停），在 `pause_checkpoint_node` 调用 `interrupt({"kind": "user_pause", ...})` 落盘快照；
   - 收到 `/continue` 后通过 `Command(resume={"action": "continue", ...})` 唤醒，复用 `in_flight_messages` 中已完成的 `lookup_orders` 结果，重查最新长期记忆开关，发送 `reset_delta` 重新生成未完成模型流；
   - 收到 `/stop` 后将本轮消息置为 `status='interrupted'`（`stopped=True`），清理该线程检查点并释放会话锁。
8. **前端预期展示**：
   - 运行中展示 `暂停` / `停止回答`；点击暂停过渡态展示 `正在暂停…`；落盘后展示 `继续回答` / `停止回答`；停止后展示 `已停止`；全程仅 1 条用户消息气泡与 1 张助手卡片。
9. **后端预期调用函数或工具**：`request_pause_turn` → `ActiveRunController.request_pause` → `await_with_control` → `pause_checkpoint_node` → `pause_answer_turn` → `begin_continue_turn` → `stream_agent_continue` → `stop_turn_by_user`。
10. **数据库预期变化**（用第一章第 2 节第 4 条 SQL 随时观察）：
    - 刚点暂停瞬间：`agent_paused_turns.status` 为 `PAUSING`；
    - 安全落盘后：`status = 'PAUSED'`，`pause_version = 1`（二次暂停后 `pause_version = 2`），`agent_conversations.active_request_id` 释放为 `NULL`；
    - 点继续运行中：`status = 'CONTINUING'`；正常答完变为 `COMPLETED`；若点停止则变为 `STOPPED`，且 `agent_messages` 中本轮记录 `status = 'interrupted'`（不会写入“回答中断或生成失败”错误文案）。
11. **Network 应观察接口与 SSE**：
    - 初始流 `POST /api/agent/answer/stream`：首帧 `event: conversation` 的 JSON 中包含 `"request_id": "..."`；点击暂停时**原流未被红色 `(canceled)` 强断**，而是由后端优雅推送最后一帧 `event: paused` 后正常 HTTP 200 闭合；
    - 控制请求 `POST /api/agent/answer/pause`：返回 `{"code": 200, "data": {"status": "pausing", ...}}`；
    - 继续流 `POST /api/agent/answer/continue`：请求体含 `{conversation_id, request_id, pause_version}`，EventStream 中依次可见 `event: conversation` → `event: status` →（若有旧半截正文）`event: reset_delta` → `event: delta` → `event: done`（或再次暂停时的 `event: paused`）；
    - 停止请求 `POST /api/agent/answer/stop`：返回 `{"code": 200, "data": {"status": "stopped", ...}}`。
12. **成功判定标准**：首字前可暂停、刷新/重启不丢状态、继续不重复生成用户气泡且不拼接残缺正文、停止后新提问完全正常。
13. **失败排查位置**：检查 DevTools Network 中点击暂停时是否发出了 `/api/agent/answer/pause`、查看 `agent_paused_turns` 表的 `status` 与 `pause_version`，以及查看 `backend/agent-errors.log` 是否有 `pause_checkpoint_missing` 诊断记录。


### 场景 18 补充验证

在 backend 运行 `python -m pytest tests/test_agent_pause_continue.py -q`，在 frontend 运行 `npm test -- tests/pause-continue.test.ts tests/answer-stream.test.ts`。测试用替身控制首字、分片和工具返回时机，真实模型仍需手动验收。

| 操作 | 验收依据 |
| --- | --- |
| 先显示一段再暂停 | 继续时检查 reset_delta，不能拼接旧片段 |
| 两个标签页对同一暂停版本同时继续 | 仅一次有效执行，另一页刷新状态，不重复用户气泡 |
| 生成售后草稿后尝试普通继续 | 不得绕过售后确认建单 |
| 暂停后停止，再从旧页面继续 | 旧请求不能重启已停止轮次，新问题可正常发送 |
