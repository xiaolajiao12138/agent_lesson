"""知识库文档管理与 RAG 召回测试路由模块。

【模块作用】
- 提供知识库文档的完整生命周期管理：列表筛选、文件上传入库（文本提取 + 切片 + 向量化）、
  启用/停用切换、删除文档，以及独立的“召回命中测试”接口。
- 所有操作均绑定当前登录用户的 `tenant_id` 实现多租户行级隔离，供智能客服 RAG 检索工具实时引用。

【关键技术选型（类似方法 / 替代方案）】
1. 文件上传采用 `multipart/form-data`（`UploadFile` + `Form`）：
   - 替代方案 A：前端把文件转 Base64 塞进 JSON 请求体（体积膨胀约 33%，内存与序列化开销高）。
   - 替代方案 B：前端直传对象存储（OSS/S3 预签名 URL），后端再异步拉取解析（适合数百 MB 超大文件与高并发生产环境）。
   - 选用原因：本系统聚焦轻量级 Markdown/TXT/PDF 规则文档（上限 10 MB），FastAPI `UploadFile` 基于 `SpooledTemporaryFile`
     原生流式接收文件，无需额外部署对象存储与消息队列即可完成“上传即生效”的 RAG 入库体验。
"""

import json
from pathlib import Path
from typing import Annotated

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
)

from ...db import Database
from ...models.user import User
from ...schemas.base import ApiResponse
from ...schemas.knowledge import (
    KnowledgeCategory,
    KnowledgeDocResult,
    KnowledgeRecallInput,
    KnowledgeRecallItem,
    KnowledgeStatus,
    KnowledgeStatusUpdate,
)
from ...services.knowledge import (
    create_pending_knowledge_document,
    delete_knowledge_document,
    extract_text,
    get_knowledge_document,
    list_knowledge_documents,
    process_knowledge_document_index,
    recall_knowledge_chunks,
    update_knowledge_status,
)
from .auth import get_current_user

upload_file_router = APIRouter(prefix="/knowledge", tags=["知识库"])

# 允许上传的文件后缀白名单：
# - 作用：拦截可执行文件、压缩包或暂未适配的二进制格式（如 .docx/.xlsx），降低解析异常与安全风险。
# - 类似方法：生产安全要求更高时，可叠加文件头魔数校验（如 python-magic 检查 PDF 魔数 %PDF-）防止伪造后缀。
ALLOWED_EXTENSIONS = {".md", ".markdown", ".txt", ".pdf"}
# 单文件大小上限 10 MB：防止恶意超大文件撑爆单机内存或耗时过长导致 Embedding 请求超时。
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB


@upload_file_router.get("", response_model=ApiResponse[list[KnowledgeDocResult]])
def get_knowledge_list(
    session: Database,
    q: str | None = Query(default=None, description="搜索关键词"),
    category: str | None = Query(default=None, description="文档分类"),
    status: str | None = Query(default=None, description="状态筛选"),
    current_user: User = Depends(get_current_user),
) -> ApiResponse[list[KnowledgeDocResult]]:
    """查询当前租户的知识库文档列表。

    【作用是什么】
    - 按可选关键词（匹配标题/文件名/正文）、业务分类和启用状态筛选当前租户的知识库文档，按更新时间倒序返回。
    - 实际过滤与租户隔离逻辑下沉在 `services.knowledge.list_knowledge_documents` 中。
    """
    rows = list_knowledge_documents(session, current_user, q=q, category=category, status=status)
    return ApiResponse(data=[KnowledgeDocResult.model_validate(row) for row in rows])


@upload_file_router.post("/upload", response_model=ApiResponse[KnowledgeDocResult])
async def upload_file(
    session: Database,
    request: Request,
    background_tasks: BackgroundTasks,
    file: Annotated[UploadFile, File(description="知识库文档")],
    title: Annotated[str, Form(min_length=1, max_length=60)],
    category: Annotated[KnowledgeCategory, Form()] = "order",
    status: Annotated[KnowledgeStatus, Form()] = "enabled",
    tags: Annotated[str, Form()] = "[]",
    current_user: User = Depends(get_current_user),
) -> ApiResponse[KnowledgeDocResult]:
    """上传知识库文档 -> 解码文本 -> 自动切片 -> 生成向量 -> 写入数据库。

    【作用是什么】
    - 接收前端 `FormData` 提交的文档二进制流和元数据（标题、分类、状态、标签 JSON 字符串），
      完成格式/空文件/大小校验后，同步提取纯文本并入库切片，接口返回时该文档即可被客服 RAG 检索命中。

    【类似的方法 / 替代方案】
    1. 同步入库（当前方案）vs 异步队列入库（Celery / FastAPI BackgroundTasks）：
       - 异步任务适合几十页大 PDF 或并发批量上传，避免接口等待 Embedding 耗时；
       - 当前文档体量小，同步入库能让前端立即看到 `chunk_count` 并提示确切解析错误（如加密 PDF / 扫描件），反馈最直接。
    2. `await file.read()` 一次性读入内存 vs 按块 `while chunk := await file.read(1024 * 1024)` 边读边校验大小：
       - 因为已限制 `MAX_FILE_SIZE = 10 MB`，且后续 `BytesIO` 解析 PDF 也需要完整字节流，一次性读取实现更简洁。
    3. 为什么 `tags` 用 `Form()` 传 JSON 字符串而不是 `list[str]`：
       - `multipart/form-data` 原生不携带复杂 JSON 类型结构，用 JSON 字符串传输可以稳定表达空数组 `[]` 且与主流前端封装一致。
    """
    # 使用 Path(...).name 剥离客户端可能携带的目录前缀（如 "../../etc/passwd" 或 Windows 绝对路径），防范路径穿越风险。
    filename = Path(file.filename or "").name
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=422, detail=f"暂仅支持 {', '.join(sorted(ALLOWED_EXTENSIONS))} 格式"
        )

    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=422, detail="上传的文件内容不能为空")
    if len(raw_bytes) > MAX_FILE_SIZE:
        raise HTTPException(status_code=422, detail="单个文件不能超过 10 MB")

    # 严格校验 tags 表单项必须能解析为“纯字符串列表”，防止脏结构写入数据库 JSON 列。
    try:
        parsed_tags = json.loads(tags)
        if not isinstance(parsed_tags, list) or not all(isinstance(t, str) for t in parsed_tags):
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=422, detail="tags 必须是字符串数组") from None

    # 第一步：按后缀提取纯文本（去除 UTF-8 BOM 或解析 PDF 文本层）。
    content = extract_text(raw_bytes, suffix)
    # 第二步：清洗标签（去空格、过滤空项、最多保留 8 个）并在同一事务内写入主文档、切片及向量。
    doc = create_pending_knowledge_document(
        session,
        current_user,
        title=title.strip(),
        file_name=filename,
        file_size=len(raw_bytes),
        category=category,
        status=status,
        tags=[t.strip() for t in parsed_tags if t.strip()][:8],
        content=content,
    )
    background_tasks.add_task(
        process_knowledge_document_index,
        request.app.state.sessions,
        doc.id,
        request.app.state.settings,
    )
    return ApiResponse(data=KnowledgeDocResult.model_validate(doc), message="文档上传成功")


@upload_file_router.patch("/{doc_id}/status", response_model=ApiResponse[KnowledgeDocResult])
def patch_knowledge_status(
    doc_id: str,
    payload: KnowledgeStatusUpdate,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> ApiResponse[KnowledgeDocResult]:
    """启用或停用知识库文档。

    【作用是什么】
    - 仅切换文档的 `status`（`enabled` / `disabled`），控制该文档切片是否参与客服 RAG 召回。

    【类似的方法 / 替代方案】
    - 使用 RESTful `PATCH` 表达局部字段修改，优于 `PUT`（语义为整条文档全量替换）；
    - 通过“停用”代替“删除再重传”，可以在下线过时政策时保留历史向量与记录，随时一键恢复且不重复消耗 Embedding 费用。
    """
    doc = update_knowledge_status(session, current_user, doc_id, payload.status)
    return ApiResponse(
        data=KnowledgeDocResult.model_validate(doc),
        message="文档已启用" if doc.status == "enabled" else "文档已停用",
    )


@upload_file_router.get("/{doc_id}", response_model=ApiResponse[KnowledgeDocResult])
def get_knowledge_detail(
    doc_id: str, session: Database, current_user: User = Depends(get_current_user)
) -> ApiResponse[KnowledgeDocResult]:
    doc = get_knowledge_document(session, current_user, doc_id)
    return ApiResponse(data=KnowledgeDocResult.model_validate(doc))


@upload_file_router.delete("/{doc_id}", response_model=ApiResponse[None])
def remove_knowledge_document(
    doc_id: str, session: Database, current_user: User = Depends(get_current_user)
) -> ApiResponse[None]:
    """删除指定知识库文档及其关联切片。

    【作用是什么】
    - 永久移除当前租户下的目标文档及全部切片，释放 SQLite 存储空间并立即从检索候选集中消失。

    【类似的方法 / 替代方案】
    - 替代方案是逻辑软删除（增加 `deleted_at` 字段，便于审计恢复）；
    - 本项目已有“停用”状态承担暂存职责，删除动作直接物理清理，保证单机 SQLite 数据库精简、查询逻辑无多余过滤条件。
    """
    delete_knowledge_document(session, current_user, doc_id)
    return ApiResponse(data=None, message="文档已删除")


@upload_file_router.post("/recall", response_model=ApiResponse[list[KnowledgeRecallItem]])
def recall_knowledge(
    payload: KnowledgeRecallInput,
    request: Request,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> ApiResponse[list[KnowledgeRecallItem]]:
    """知识库召回测试接口（RAG 调试台）。

    【作用是什么】
    - 输入测试问句 `query` 与期望条数 `top_k`，直接运行混合检索（向量余弦相似度 + 2-gram 关键词匹配），
      返回命中的文档切片及综合得分，方便运营或开发者在不调用对话大模型的情况下验证切片效果与命中质量。

    【类似的方法 / 替代方案】
    - 也可以只在客服对话时被动触发检索、通过后台日志看命中结果；
    - 单独暴露 `/recall` 测试端点是主流知识库产品（如 Dify / FastGPT）的标准实践，能把“检索不准”和“大模型胡说”两个问题解耦排查。
    """
    items = recall_knowledge_chunks(
        session, current_user, payload.query, payload.top_k, settings=request.app.state.settings
    )
    return ApiResponse(data=[KnowledgeRecallItem.model_validate(item) for item in items])
