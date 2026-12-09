# 开发进度交接笔记（Handover）

> 换电脑后 `git pull`，新开对话直接发送：**“先看 `docs/handover.md`，我们接着继续”**。

## 1. 当前进度（截至最新提交 `f3e510f`）

### 已完成
- **问答接口清理与多轮优化**（`fc4c83f`）：
  - 清理未使用的 `/api/agent/answer`、`/api/order/detail` 及前端 `api.answer`/`order`/`approvals`，测试全部迁移到 `/api/agent/answer/stream`。
  - 修复多轮工单追问纯文本兼容、历史订单 ID 恢复、工单 `events` 返回与 10 条截断。
  - 统一发给大模型的历史 `assistant` 消息为标准 JSON 格式（`backend/app/services/conversations.py`），并补充了问答链路详细中文注释与排查日志。
  - 已在 `backend/app/services/agent.py` 补充订单/工单防过时查询提示词。
- **知识库管理前端 + 上传后端骨架**（`f3e510f`）：
  - 前端新增 `frontend/src/views/KnowledgeView.vue`、路由 `/knowledge`、菜单入口与 `api.knowledge*` 接口（纯上传模式，无本地假数据）。
  - 在 `docs/knowledge/` 下已生成 4 份贴合本项目业务的 Markdown 政策文档（可直接拖拽上传）。
  - 后端已创建 `models/knowledge.py`（`knowledge_documents` 文档表 + `knowledge_chunks` 切片表）、`schemas/knowledge.py`、`services/knowledge.py`（UTF-8 解码 + 滑动窗口切片 + 入库 + 列表查询）、`routes/uploadfile.py`（`GET /api/knowledge`、`POST /api/knowledge/upload`）。

## 2. 接下来要做的步骤（按顺序）

1. **验证上传闭环**：启动后端确认 `orders.db` 自动建出 `knowledge_documents` 和 `knowledge_chunks` 两张表，在前端上传 `docs/knowledge/` 下的 `.md` 文档并确认列表正常显示。
2. **补齐知识库管理剩余接口**（`routes/uploadfile.py` + `services/knowledge.py`）：
   - `PATCH /api/knowledge/{id}/status`：启用 / 停用文档
   - `DELETE /api/knowledge/{id}`：删除文档及关联切片
3. **实现知识库召回测试接口**：
   - `POST /api/knowledge/recall`：接收 `{ query, top_k }`，先用关键词/BM25 或接入 Embedding 向量检索，返回匹配切片与分数。
4. **将知识库接入智能客服大模型（RAG）**：
   - 在 `backend/app/services/agent.py` 的 `ORDER_TOOL` 新增只读工具（如 `search_knowledge`），让客服在回答政策类问题时实时检索已启用的知识库切片。

## 3. 换电脑环境注意 & 协作约定

- **环境依赖**：新电脑的 `backend/.venv` 若未安装 `python-multipart`，启动前需执行 `pip install python-multipart`。
- **教学方式**：用户希望**一步步教学引导**写代码（解释“为什么加、解决什么、不加会怎么样”），不要未经确认直接替用户把整块后端功能全部写完。
- **代码规则**：全程使用简体中文；不要随意改动用户手动修改的代码。
