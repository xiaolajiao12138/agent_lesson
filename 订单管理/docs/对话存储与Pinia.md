# 对话存储与 Pinia

会话表 `agent_conversations` 保存 `id/title/user_id/tenant_id` 和创建、更新时间。
标题取第一次提问的前 50 个字符，不额外调用模型。
消息表 `agent_messages` 用 `conversation_id` 关联会话，按自增 ID 排序。

| 字段 | 含义 |
| --- | --- |
| `role` | system、user、assistant、tool |
| `message` | 消息的可读文字；工具调用请求可为空 |
| `content` | JSON 原始结构，保留工具名、参数、tool_call_id、回答路由等 |
| `status` | pending、complete、failed、interrupted |
| `request_id` | 将同一轮的提问、工具调用、回答归为一组 |

`title` 属于整个会话，因此不在每条消息里重复存储。
前端展示用户和助手的文字；系统提示、工具调用及结果也入库，但不会渲染成聊天卡片。

一次提问的过程：

1. 前端提交 `message`，已有对话时同时提交 `conversation_id`。
2. 后端校验会话归属，立即保存用户问题，再从数据库加载成功完成的历史。
3. 工具调用消息和工具结果依次保存；失败的半轮历史不会作为下一轮模型上下文。
4. 最终回答先保存成功，再发送流式 `done`；中断时保留问题与已生成文字并标为未完成。
5. 同一对话一次只允许一个回答生成，防止两个标签页的消息交叉。

普通 `/api/agent/answer` 和流式 `/api/agent/answer/stream` 都会保存对话。
`GET /api/agent/conversations` 列出当前用户的历史，
`GET /api/agent/conversations/{id}` 读取完整消息。所有读写均按用户和租户隔离。

前端 `stores/chat.ts` 是 Pinia Store，管理当前会话 ID、标题、消息、输入草稿和生成状态。
KeepAlive 继续负责保留页面滚动位置；Pinia 是页面的数据来源。
sessionStorage 只存当前用户所选的会话 ID，刷新后通过后端接口恢复聊天。
历史选择器可以重新打开旧对话。“新对话”只切换前端选择，不删除数据库内容。
退出登录会清除前端状态和选择指针；旧账号请求的迟到响应不能写入新账号页面。

数据库使用新增表，应用启动时自动建表；旧 `agents` 表与其他业务数据保持原样。
