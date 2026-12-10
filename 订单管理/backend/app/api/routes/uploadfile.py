import json
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile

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
    create_knowledge_document,
    delete_knowledge_document,
    extract_text,
    list_knowledge_documents,
    recall_knowledge_chunks,
    update_knowledge_status,
)
from .auth import get_current_user

upload_file_router = APIRouter(prefix="/knowledge", tags=["知识库"])

ALLOWED_EXTENSIONS = {".md", ".markdown", ".txt", ".pdf"}
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB


@upload_file_router.get("", response_model=ApiResponse[list[KnowledgeDocResult]])
def get_knowledge_list(
    session: Database,
    q: str | None = Query(default=None, description="搜索关键词"),
    category: str | None = Query(default=None, description="文档分类"),
    status: str | None = Query(default=None, description="状态筛选"),
    current_user: User = Depends(get_current_user),
) -> ApiResponse[list[KnowledgeDocResult]]:
    """查询当前租户的知识库文档列表。"""
    rows = list_knowledge_documents(session, current_user, q=q, category=category, status=status)
    return ApiResponse(data=[KnowledgeDocResult.model_validate(row) for row in rows])


@upload_file_router.post("/upload", response_model=ApiResponse[KnowledgeDocResult])
async def upload_file(
    session: Database,
    request: Request,
    file: Annotated[UploadFile, File(description="知识库文档")],
    title: Annotated[str, Form(min_length=1, max_length=60)],
    category: Annotated[KnowledgeCategory, Form()] = "order",
    status: Annotated[KnowledgeStatus, Form()] = "enabled",
    tags: Annotated[str, Form()] = "[]",
    current_user: User = Depends(get_current_user),
) -> ApiResponse[KnowledgeDocResult]:
    """上传知识库文档 -> 解码文本 -> 自动切片 -> 写入数据库。"""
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

    try:
        parsed_tags = json.loads(tags)
        if not isinstance(parsed_tags, list) or not all(isinstance(t, str) for t in parsed_tags):
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=422, detail="tags 必须是字符串数组") from None

    content = extract_text(raw_bytes, suffix)
    doc = create_knowledge_document(
        session,
        current_user,
        title=title.strip(),
        file_name=filename,
        file_size=len(raw_bytes),
        category=category,
        status=status,
        tags=[t.strip() for t in parsed_tags if t.strip()][:8],
        content=content,
        settings=request.app.state.settings,
    )
    return ApiResponse(data=KnowledgeDocResult.model_validate(doc), message="文档上传成功")


@upload_file_router.patch("/{doc_id}/status", response_model=ApiResponse[KnowledgeDocResult])
def patch_knowledge_status(
    doc_id: str,
    payload: KnowledgeStatusUpdate,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> ApiResponse[KnowledgeDocResult]:
    """启用或停用知识库文档"""
    doc = update_knowledge_status(session, current_user, doc_id, payload.status)
    return ApiResponse(
        data=KnowledgeDocResult.model_validate(doc),
        message="文档已启用" if doc.status == "enabled" else "文档已停用",
    )


@upload_file_router.delete("/{doc_id}", response_model=ApiResponse[None])
def remove_knowledge_document(
    doc_id: str, session: Database, current_user: User = Depends(get_current_user)
) -> ApiResponse[None]:
    delete_knowledge_document(session, current_user, doc_id)
    return ApiResponse(data=None, message="文档已删除")


@upload_file_router.post("/recall", response_model=ApiResponse[list[KnowledgeRecallItem]])
def recall_knowledge(
    payload: KnowledgeRecallInput,
    request: Request,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> ApiResponse[list[KnowledgeRecallItem]]:
    items = recall_knowledge_chunks(
        session, current_user, payload.query, payload.top_k, settings=request.app.state.settings
    )
    return ApiResponse(data=[KnowledgeRecallItem.model_validate(item) for item in items])
