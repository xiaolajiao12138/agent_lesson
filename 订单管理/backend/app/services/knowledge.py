import logging
import math
import re
from datetime import datetime, timezone
from io import BytesIO
from uuid import uuid4

from fastapi import HTTPException
from pypdf import PdfReader
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..core.llm import create_openai_client
from ..models.knowledge import KnowledgeChunk, KnowledgeDocument
from ..models.user import User

logger = logging.getLogger(__name__)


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
    if suffix == ".pdf":
        try:
            reader = PdfReader(BytesIO(raw_bytes))
            if reader.is_encrypted:
                raise HTTPException(status_code=422, detail="暂不支持加密的PDF文件")
            pages = [(page.extract_text() or "").strip() for page in reader.pages]
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(
                status_code=422, detail="PDF文件解析失败，请检查文件是否损坏"
            ) from None
        # 用双换行 \n\n拼接各页，刚好与split_chunks 按空行分段衔接，避免不同页的句子粘在一起
        text = "\n\n".join(part for part in pages if part).strip()
        if not text:
            raise HTTPException(
                status_code=422, detail="未能从PDF中提取到文本（可能是纯图片扫描件）"
            )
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
    settings: Settings | None = None,
) -> KnowledgeDocument:
    """在同一个数据库事务中保存文档主记录和所有切片记录
    为什么必须要放进同一个事务里一起commit：
    防止主文档表写成功了，切片表写一半报错，导致出现有文档但0切片的脏数据
    """
    now = datetime.now(timezone.utc)
    chunks = split_chunks(content)
    embed_inputs = [f"{title}\n{piece}" for piece in chunks]
    vectors = embed_texts(embed_inputs, settings)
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
    session.flush()
    for idx, (piece, vec) in enumerate(zip(chunks, vectors), start=1):
        session.add(
            KnowledgeChunk(
                document_id=doc.id,
                tenant_id=current_user.tenant_id,
                chunk_index=idx,
                content=piece,
                created_at=now,
                embedding=vec,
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
    doc = session.scalar(stmt)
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
    doc = session.scalar(stmt)
    if doc is None:
        raise HTTPException(status_code=404, detail="知识库文档不存在")
    session.execute(delete(KnowledgeChunk).where(KnowledgeChunk.document_id == doc.id))
    session.delete(doc)
    session.commit()


def _extract_query_token(query: str) -> set[str]:
    """把中文/英文问句拆成可匹配的词项集合
        为什么要加 2-gram(每相邻2个汉字切一组)
        中文句子没有空格，如果只用空格切词，“退款几天到账”会变成一整句
           文档里写的是“退款到账周期”，整句匹配会直接 0 命中；
    - 拆出“退款 / 款几 / 几天 / 天到 / 到账”等 2 字词后，无需装 jieba 也能稳定命中。
    """
    # 将要切割的去除空格和英文转成小写
    cleaned = query.strip().lower()
    parts = [p for p in re.split(r"[\s,，。？！?!、；;：:（）()【】\[\]\"']+", cleaned) if p]
    tokens: set[str] = set()
    for part in parts:
        if len(part) >= 2:
            tokens.add(part)
        for i in range(len(part) - 1):
            tokens.add(part[i : i + 2])
    return tokens


def recall_knowledge_chunks(
    session: Session,
    current_user: User,
    query: str,
    top_k: int = 5,
    settings: Settings | None = None,
    min_score: float = 0.25,
) -> list[dict]:
    tokens = _extract_query_token(query)
    if not tokens:
        return []
    query_vec = embed_texts([query.strip()], settings)[0]
    stmt = (
        select(KnowledgeChunk, KnowledgeDocument)
        .join(KnowledgeDocument, KnowledgeChunk.document_id == KnowledgeDocument.id)
        .where(
            KnowledgeDocument.tenant_id == current_user.tenant_id,
            KnowledgeDocument.status == "enabled",
        )
    )
    rows = session.execute(stmt).all()
    scored: list[dict] = []
    for chunk, doc in rows:
        tags_text = " ".join(doc.tags) if isinstance(doc.tags, list) else ""
        haystack = f"{doc.title}{tags_text}{chunk.content}".lower()
        keyword_score = sum(1 for token in tokens if token in haystack) / len(tokens)
        if query_vec and chunk.embedding:
            vec_score = cosine_similarity(query_vec, chunk.embedding)
            final_score = 0.7 * vec_score + 0.3 * keyword_score
        else:
            final_score = keyword_score
        if final_score < min_score:
            continue
        scored.append(
            {
                "doc_id": doc.id,
                "doc_title": doc.title,
                "chunk_index": chunk.chunk_index,
                "snippet": chunk.content,
                "score": round(min(1.0, final_score), 4),
            }
        )
    scored.sort(key=lambda item: item["score"], reverse=True)
    return scored[:top_k]


def embed_texts(texts: list[str], settings: Settings | None) -> list[list[float] | None]:
    """
    调用OpenAI兼容的Embedding接口，将一组文本转为向量数组
    两个关键设计点（不加会踩坑）
    1.为什么要按每批10条切分（batch_size = 10）
        -阿里云百炼 text-embedding-v3单次请求最多只允许传10条
        -不分批直接15段切片会立刻报400（batch size should not be large than 10）
    2.为什么未配置的key或调用失败时返回【None,...】而不是抛500
        -让系统可以优雅降级未关键词检索，不至于Embedding 接口抖动就把上传和客服问答整条链路拖挂
    """
    if not texts or settings is None or not settings.model_configured:
        return [None] * len(texts)
    client = create_openai_client(settings)
    vectors: list[list[float] | None] = []
    batch_size = 10
    try:
        for start in range(0, len(texts), batch_size):
            batch = texts[start : start + batch_size]
            resp = client.embeddings.create(model=settings.embedding_model, input=batch)
            orderd = sorted(resp.data, key=lambda item: item.index)
            vectors.extend([item.embedding for item in orderd])
    except Exception:
        logger.exception("生成文本向量失败，将降级为关键词检索")
        return [None] * len(texts)
    finally:
        client.close()
    return vectors


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """计算两个向量的余弦相似度（衡量两段文字语义有多接近，范围 -1 ~ 1）。

    为什么用余弦相似度：
    - 它只看两个向量在语义空间中的“方向夹角”，不受文本长短影响；
    - 值越接近 1 表示语义越相似（例如“上班晚到”和“迟到扣款”）。
    """
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    # 负值截断为 0，方便与 0~1 的关键词得分加权融合
    return max(0.0, dot / (norm_a * norm_b))
