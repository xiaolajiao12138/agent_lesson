from datetime import datetime, timezone
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..models.knowledge import KnowledgeChunk, KnowledgeDocument
from ..models.user import User


def extract_text(raw_bytes: bytes, suffix: str) -> str:
    """将上传的文件字段转为纯文本
    为什么用utf-8-sig 而不是utf-8
    windows 记事本保存的文件常带 BOM头（\\ufeff）,utf-8-sig会自动去掉它
    不处理的话，第一段切片开头会多出一个不可见的字符，影响关键匹配
    """
    if suffix in {".md", ".markdown", ".txt"}:
        try:
            text = raw_bytes.decode("utf-8-sig").strip()
        except UnicodeDecodeError:
            raise HTTPException(status_code=422, detail="文本文件必须为UTF-8") from None
        if not text:
            raise HTTPException(status_code=422, detail="文档内容不能为空")
        return text
    raise HTTPException(status_code=422, detail=f"暂不支持解析{suffix}格式")


def split_chunks(text: str, max_chars: int = 300, overlap: int = 40) -> list[str]:
    """
    按空行分段，超长段落按滑动窗口切块
    为什么超长段落要加overlap
    如果一条规则刚好跨在300边界上，硬切会把上下文截断w：
    保留少量重叠能让前后两端都保留完整语境，提高RAG检索命中率，
    """
    paragraphs = [part.strip() for part in text.replace("\r\n", "\n").split("\n\n") if part.strip()]
    chunks: list[str] = []
    step = max(max_chars - overlap, 1)
    for para in paragraphs:
        if len(para) <= max_chars:
            chunks.append(para)
        else:
            for start in range(0, len(para), step):
                piece = para[start : start + max_chars].strip()
                if piece:
                    chunks.append(piece)
                if start + max_chars >= len(para):
                    break
    return chunks


def create_knowledge_document(
    session: Session,
    current_user: User,
    *,
    title: str,
    file_name: str,
    file_size: int,
    category: str,
    status: str,
    tags: list[str],
    content: str,
) -> KnowledgeDocument:
    """在同一个数据库事务中保存文档主记录和所有切片记录
    为什么必须要放进同一个事务里一起commit：
    防止主文档表写成功了，切片表写一半报错，导致出现有文档但0切片的脏数据
    """
    now = datetime.now(timezone.utc)
    chunks = split_chunks(content)
    doc = KnowledgeDocument(
        id=f"kb-{uuid4().hex[:12]}",
        tenant_id=current_user.tenant_id,
        title=title,
        file_name=file_name,
        file_size=file_size,
        category=category,
        status=status,
        chunk_count=len(chunks),
        updated_by=current_user.name,
        created_at=now,
        updated_at=now,
        tags=tags,
        content=content,
    )
    session.add(doc)
    for idx, piece in enumerate(chunks, start=1):
        session.add(
            KnowledgeChunk(
                document_id=doc.id,
                tenant_id=current_user.tenant_id,
                chunk_index=idx,
                content=piece,
                created_at=now,
            )
        )
    session.commit()
    session.refresh(doc)
    return doc


def list_knowledge_documents(
    session: Session,
    current_user: User,
    *,
    q: str | None = None,
    category: str | None = None,
    status: str | None = None,
) -> list[KnowledgeDocument]:
    stmt = select(KnowledgeDocument).where(KnowledgeDocument.tenant_id == current_user.tenant_id)
    if category:
        stmt = stmt.where(KnowledgeDocument.category == category)
    if status:
        stmt = stmt.where(KnowledgeDocument.status == status)
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                KnowledgeDocument.title.ilike(pattern),
                KnowledgeDocument.file_name.ilike(pattern),
                KnowledgeDocument.content.ilike(pattern),
            )
        )
    return list(session.scalars(stmt.order_by(KnowledgeDocument.updated_at.desc())).all())


def update_knowledge_status(
    session: Session, current_user: User, doc_id: str, status: str
) -> KnowledgeDocument:
    stmt = select(KnowledgeDocument).where(
        KnowledgeDocument.id == doc_id, KnowledgeDocument.tenant_id == current_user.tenant_id
    )
    doc = session.scalars(stmt)
    if doc is None:
        raise HTTPException(status_code=404, detail="知识库文档不存在")

    doc.status = status
    doc.updated_by = current_user.name
    doc.updated_at = datetime.now(timezone.utc)
    session.commit()
    session.refresh(doc)
    return doc


def delete_knowledge_document(session: Session, current_user: User, doc_id: str) -> None:
    """删除知识库文档，并由数据库外键级联删除其关联的所有切片"""
    stmt = select(KnowledgeDocument).where(
        KnowledgeDocument.id == doc_id, KnowledgeDocument.tenant_id == current_user.tenant_id
    )
    doc = session.scalars(stmt)
    if doc is None:
        raise HTTPException(status_code=404, detail="知识库文档不存在")

    session.delete(doc)
    session.commit()
