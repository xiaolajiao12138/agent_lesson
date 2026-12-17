"""轻量级知识库与 RAG 混合检索服务：负责文档解析、分块、向量化入库及多租户召回。

【模块作用】
- 提供完整的知识库数据流水线（Ingestion + Retrieval）：
  1. 文档解析（`extract_text`）：将 `.md/.txt/.pdf` 字节流还原为干净纯文本；
  2. 文本切块（`split_chunks`）：按空行分段 + 超长滑动窗口切块（带重叠上下文）；
  3. 向量化入库（`embed_texts` + `create_knowledge_document`）：调用 OpenAI 兼容 Embedding API 并在单事务中写入文档与切片；
  4. 文档管理（`list_knowledge_documents` / `update_knowledge_status` / `delete_knowledge_document`）：多租户 CRUD；
  5. 混合召回（`recall_knowledge_chunks`）：结合向量余弦相似度与中文 2-gram 关键词匹配进行排序召回，支持无向量优雅降级。

【核心技术对比（类似方法 / 替代方案）】
1. 向量存储与检索引擎：
   - 替代方案 A（专用向量数据库）：Milvus、Qdrant、Chroma、PostgreSQL `pgvector`（基于 HNSW / IVF 近似最近邻索引），
     适合十万至亿级切片的高并发检索。
   - 替代方案 B（全文搜索引擎）：Elasticsearch / OpenSearch 或 SQLite `FTS5` 配合 BM25 相关性打分。
   - 本项目方案（SQLite JSON 列存向量 + Python 内存精确余弦扫描 + 2-gram 词面融合）：
     零额外服务部署、开箱即用；对于学习型/中小团队的数百篇规则文档（数千切片），全量精确扫描仅需数毫秒，
     且整个 RAG 数学与工程细节完全透明可控。
"""

import logging
import math
import re
from datetime import datetime, timezone
from io import BytesIO
from uuid import uuid4

from fastapi import HTTPException
from pypdf import PdfReader
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session, sessionmaker

from ..core.config import Settings
from ..core.llm import create_openai_client
from ..models.knowledge import KnowledgeChunk, KnowledgeDocument
from ..models.user import User

logger = logging.getLogger(__name__)


def extract_text(raw_bytes: bytes, suffix: str) -> str:
    """将上传的文件字节流转为纯文本。

    【作用是什么】
    - 根据已校验的文件后缀分别处理纯文本类（Markdown/TXT）与 PDF 文档，剔除无效空白与隐蔽 BOM 字符，
      若内容为空、编码错误、PDF 加密或属于纯扫描图片，则抛出 422 给出明确中文提示。

    【为什么用 utf-8-sig 而不是 utf-8】
    - Windows 记事本保存的文件常带 BOM 头（\\ufeff），utf-8-sig 会自动去掉它；
    - 不处理的话，第一段切片开头会多出一个不可见的字符，影响关键词匹配与向量语义。

    【类似的方法 / 替代方案】
    - 文本编码兼容：可用 `chardet` / `charset-normalizer` 自动探测 GBK/GB18030 等中文老编码；
      当前要求 UTF-8 能避免误识别导致的乱码入库。
    - PDF 解析：更复杂的表格/多栏排版或扫描件 PDF 可改用 `pdfplumber`、`PyMuPDF (fitz)`、`Unstructured` 或接入 OCR（PaddleOCR/矿工 MinerU）；
      `pypdf` 纯 Python 实现、无 C 扩展安装坑，且配合 `BytesIO` 全内存解析无需写临时文件，最适合轻量项目。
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
            # 用 BytesIO 把内存字节流伪装成文件对象传给 PdfReader，避免临时落盘和清理残留文件的麻烦。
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
        # 用双换行 \n\n 拼接各页，刚好与 split_chunks 按空行分段衔接，避免不同页的句子粘在一起。
        text = "\n\n".join(part for part in pages if part).strip()
        if not text:
            raise HTTPException(
                status_code=422, detail="未能从PDF中提取到文本（可能是纯图片扫描件）"
            )
        return text
    raise HTTPException(status_code=422, detail=f"暂不支持解析{suffix}格式")


def split_chunks(text: str, max_chars: int = 300, overlap: int = 40) -> list[str]:
    """按空行分段，超长段落按滑动窗口切块。

    【作用是什么】
    - 把一整篇长文档切分成语义相对独立、长度受控（默认 <= 300 字符）的检索切片，
      既能精准命中问题段落，又不会把整篇大文档塞给大模型导致上下文膨胀与注意力分散。

    【为什么超长段落要加 overlap（重叠窗口）】
    - 如果一条规则刚好跨在 300 字边界上，硬切会把上下文截断；
    - 保留少量重叠（40 字）能让前后两段切片都保留完整语境，显著提高 RAG 检索命中率。

    【类似的方法 / 替代方案】
    1. 递归字符切分器（如 LangChain `RecursiveCharacterTextSplitter`，依次按 `\\n\\n -> \\n -> 。 -> 空格` 切分）：
       对长句边界保护更细致，但需要引入额外框架依赖。
    2. 按 Markdown 标题层级（`# / ## / ###`）结构化切分或基于 Embedding 突变的语义分块（Semantic Chunking）：
       语义完整性最好，但实现复杂且语义分块需要额外消耗 Embedding 调用成本。
    3. 固定字符硬切（无空行感知、无重叠）：代码最短但极易把一条完整售后条款拦腰截断。
    - 当前“空行自然段优先 + 超长滑窗重叠”仅 20 行纯标准库代码，在效果与复杂度之间达到了最佳平衡。
    """
    # 先统一 Windows 的 \r\n 换行符为 \n，避免按 \n\n 拆段时失效。
    paragraphs = [part.strip() for part in text.replace("\r\n", "\n").split("\n\n") if part.strip()]
    chunks: list[str] = []
    # 每次窗口前进的步长 = 窗宽 - 重叠宽，并用 max(..., 1) 防止调用方误传 overlap >= max_chars 导致死循环。
    step = max(max_chars - overlap, 1)
    for para in paragraphs:
        if len(para) <= max_chars:
            chunks.append(para)
        else:
            for start in range(0, len(para), step):
                piece = para[start : start + max_chars].strip()
                if piece:
                    chunks.append(piece)
                # 一旦当前窗口已覆盖到段落末尾即提前退出，防止最后多切出一小段纯重叠的冗余碎片。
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
    """完成切片与向量化，并在同一个数据库事务中保存文档主记录和所有切片记录。

    【作用是什么】
    - 协调知识库文档入库的完整落盘流程：切片 -> 为每段切片拼接标题生成向量 -> 原子写入主表与切片子表。

    【为什么必须要放进同一个事务里一起 commit】
    - 防止主文档表写成功了，切片表写一半报错，导致出现“列表看得到文档但检索 0 切片”的脏数据。

    【工程细节说明】
    1. 为什么在 `session.add(doc)` 之前就先执行 `embed_texts`：
       外部 HTTP 请求耗时不可控，放到开启数据库写操作之前执行，可以避免长时间霸占 SQLite 写锁。
    2. 为什么向量化输入写成 `f"{title}\\n{piece}"`（上下文标题增强）：
       很多文档正文切片只写“7 天内可无理由申请”，没重复写“退换货政策”；拼上标题后向量能带上主题语义，大幅提升召回率。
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
    # 先 flush 使主文档行进入当前事务上下文（满足外键 document_id 引用），但暂不提交。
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
    # 主文档与全部切片在同一次 commit 中原子落盘。
    session.commit()
    session.refresh(doc)
    return doc


def create_pending_knowledge_document(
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
    now = datetime.now(timezone.utc)
    doc = KnowledgeDocument(
        id=f"kb-{uuid4().hex[:12]}",
        tenant_id=current_user.tenant_id,
        title=title,
        file_name=file_name,
        file_size=file_size,
        category=category,
        status=status,
        chunk_count=0,
        index_status="processing",
        error_message=None,
        updated_by=current_user.name,
        created_at=now,
        updated_at=now,
        tags=tags,
        content=content,
    )
    session.add(doc)
    session.commit()
    session.refresh(doc)
    return doc


def process_knowledge_document_index(
    session_factory: sessionmaker[Session], doc_id: str, settings: Settings | None = None
) -> None:
    with session_factory() as session:
        doc = session.get(KnowledgeDocument, doc_id)
        if doc is None:
            return
        title = doc.title
        content = doc.content
        tenant_id = doc.tenant_id
    try:
        chunks = split_chunks(content)
        ember_inputs = [f"{title}\n{piece}" for piece in chunks]
        verctors = embed_texts(ember_inputs, settings)
        with session_factory() as session:
            doc = session.get(KnowledgeDocument, doc_id)
            if doc is None:
                return
            now = datetime.now(timezone.utc)
            session.execute(delete(KnowledgeChunk).where(KnowledgeChunk.document_id == doc.id))
            for idx, (piece, vec) in enumerate(zip(chunks, verctors), start=1):
                session.add(
                    KnowledgeChunk(
                        document_id=doc.id,
                        tenant_id=tenant_id,
                        chunk_index=idx,
                        content=piece,
                        created_at=now,
                        embedding=vec,
                    )
                )
            doc.chunk_count = len(chunks)
            doc.index_status = "ready"
            doc.error_message = None
            doc.updated_at = now
            session.commit()
    except Exception as exc:
        logger.exception("后台构建知识库索引失败 doc_id = %s", doc_id)
        with session_factory() as session:
            doc = session.get(KnowledgeDocument, doc_id)
            if doc is not None:
                doc.index_status = "failed"
                doc.error_message = str(exc)[:500]
                doc.updated_at = datetime.now(timezone.utc)
                session.commit()


def get_knowledge_document(session: Session, current_user: User, doc_id: str) -> KnowledgeDocument:
    stmt = select(KnowledgeDocument).where(
        KnowledgeDocument.id == doc_id, KnowledgeDocument.tenant_id == current_user.tenant_id
    )
    doc = session.scalar(stmt)
    if doc is None:
        raise HTTPException(status_code=404, detail="知识库文档不存在")
    return doc


def list_knowledge_documents(
    session: Session,
    current_user: User,
    *,
    q: str | None = None,
    category: str | None = None,
    status: str | None = None,
) -> list[KnowledgeDocument]:
    """按租户隔离并支持分类、状态及标题/文件名/正文模糊搜索的文档列表查询。

    【类似的方法 / 替代方案】
    - 这里用 SQL `ILIKE '%keyword%'` 做管理后台列表搜索，简单直接、无需建倒排索引；
    - 当文档数量上万、全文模糊匹配变慢时，可切换为 SQLite FTS5 全文表或 Elasticsearch。
    """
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
    """更新指定知识库文档的启用/停用状态，并记录操作人与更新时间。

    【作用是什么】
    - 严格按 `id + tenant_id` 双条件定位文档，防止跨租户修改；修改后立即影响 `recall_knowledge_chunks` 的检索可见性。
    """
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
    """删除知识库文档，并同步清理其关联的所有切片。

    【为什么除了外键级联外还显式执行 `delete(KnowledgeChunk)`】
    - SQLite 默认关闭外键级联（除非每个连接都显式执行 `PRAGMA foreign_keys = ON`）；
    - 在同一事务内先手动批量删除子表切片再删除主文档，可以 100% 跨数据库保证不会遗留孤儿切片（Orphan Chunks）。
    """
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
    """把中文/英文问句拆成可匹配的词项集合（整词 + 字符级 2-gram）。

    【作用是什么】
    - 为混合检索的“关键词分支”生成去重后的词项集合，同时保留完整片段与相邻 2 字滑动片段。

    【为什么要加 2-gram（每相邻 2 个汉字切一组）】
    - 中文句子没有空格，如果只用空格切词，“退款几天到账”会变成一整句；
    - 文档里写的是“退款到账周期”，整句匹配会直接 0 命中；
    - 拆出“退款 / 款几 / 几天 / 天到 / 到账”等 2 字词后，无需装 jieba 也能稳定命中核心词汇。

    【类似的方法 / 替代方案】
    1. 词典/统计分词（如 `jieba`、`pkuseg`、`hanlp`）：切词更符合人类语义、噪音词更少，但需引入第三方词典库并维护业务专有词表（如订单术语）；
    2. BM25 / TF-IDF 逆文档频率加权：能自动压低“的/了/怎么”等高频停用词权重，适合大语料库；
    - 本方案零依赖、对中文新词与口语错别字容忍度高，与语义向量互补效果极佳。
    """
    # 将要切割的文本去除首尾空格并将英文统一转小写，实现大小写不敏感匹配。
    cleaned = query.strip().lower()
    # 按中英文常见标点与空白符号切分成连续子串。
    parts = [p for p in re.split(r"[\s,，。？！?!、；;：:（）()【】\[\]\"']+", cleaned) if p]
    tokens: set[str] = set()
    for part in parts:
        if len(part) >= 2:
            tokens.add(part)
        # 提取相邻 2 字符（Bigram）加入集合。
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
    """多租户知识库混合检索（Hybrid Search）：融合向量语义相似度与 2-gram 关键词命中率返回 Top-K 切片。

    【作用是什么】
    - 仅在当前用户所属租户且状态为 `enabled` 的知识库切片中检索，过滤掉低于 `min_score`（0.25）的弱相关噪声，
      按综合得分倒序返回最相关的 `top_k` 条切片，供智能客服 RAG 工具或召回测试页使用。

    【类似的方法 / 替代方案】
    1. 纯向量检索（Dense Retrieval）：擅长理解同义改写（如“晚到扣钱”命中“迟到处罚”），但对专有名词、订单码、缩写精确匹配较弱；
    2. 纯关键词检索（Sparse / BM25）：精确字面命中强，但换个说法就查不到；
    3. 倒排秩融合（RRF, Reciprocal Rank Fusion）+ 交叉编码器精排（Cross-Encoder Rerank，如 BGE-Reranker）：
       工业级大知识库精度最高，但需要多一次模型推理延迟和额外算力成本。

    【为什么要用当前线性加权混合检索（0.7 * 向量 + 0.3 * 关键词）】
    - 兼顾语义理解（占 70% 主导）与字面精确命中（占 30% 补强），且两个分支得分都归一化在 `[0, 1]` 区间内，
      公式直观好调参；当未配置 Embedding Key 或接口异常时还能无缝自动降级为纯关键词检索，保证系统高可用。
    """
    tokens = _extract_query_token(query)
    if not tokens:
        return []
    # 将用户提问转为查询向量；若未配置模型或接口异常会返回 None，下方会自动走关键词降级分支。
    query_vec = embed_texts([query.strip()], settings)[0]
    # 联表读取当前租户下所有已启用文档的切片（行级多租户隔离 + 停用文档不可见）。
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
        # 将标题、标签与切片正文拼成统一检索面（haystack），提升标题和标签关键词的命中机会。
        haystack = f"{doc.title}{tags_text}{chunk.content}".lower()
        keyword_score = sum(1 for token in tokens if token in haystack) / len(tokens)
        if query_vec and chunk.embedding:
            vec_score = cosine_similarity(query_vec, chunk.embedding)
            final_score = 0.7 * vec_score + 0.3 * keyword_score
        else:
            # 降级路径：没有向量时直接使用关键词覆盖率打分。
            final_score = keyword_score
        # 过滤低分噪声，避免把毫不相干的文档塞进大模型上下文引发幻觉。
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
    """调用 OpenAI 兼容的 Embedding 接口，将一组文本批量转为浮点向量数组。

    【作用是什么】
    - 为文档入库切片或用户提问生成稠密语义向量，返回与 `texts` 等长且顺序严格对应的向量列表。

    【两个关键设计点（不加会踩坑）】
    1. 为什么要按每批 10 条切分（`batch_size = 10`）：
       - 阿里云百炼 `text-embedding-v3` 单次请求最多只允许传 10 条；
       - 不分批直接传 15 段切片会立刻报 400（`batch size should not be large than 10`）。
    2. 为什么未配置 Key 或调用失败时返回 `[None, ...]` 而不是抛 500：
       - 让系统可以优雅降级为关键词检索，不至于 Embedding 接口抖动就把文档上传和客服问答整条链路拖挂。

    【类似的方法 / 替代方案】
    - 也可以使用本地开源向量模型（如 `sentence-transformers` 加载 BGE-small-zh），零 API 费用且数据不出内网，
      但本地安装 PyTorch 体积庞大（数 GB）且纯 CPU 推理较慢；本学习项目调用云端 OpenAI 兼容 API 最轻巧省环境。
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
            # 按响应项的 index 显式排序，防御部分兼容服务商不保证返回数组顺序与请求顺序一致的问题。
            orderd = sorted(resp.data, key=lambda item: item.index)
            vectors.extend([item.embedding for item in orderd])
    except Exception:
        logger.exception("生成文本向量失败，将降级为关键词检索")
        return [None] * len(texts)
    finally:
        # 无论成功还是降级退出，都显式关闭底层 httpx 连接池，避免短生命周期客户端堆积造成套接字泄漏。
        client.close()
    return vectors


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """计算两个向量的余弦相似度（衡量两段文字语义有多接近，原始范围 -1 ~ 1，输出截断至 0 ~ 1）。

    【为什么用余弦相似度】
    - 数学定义为 `dot(A, B) / (||A|| * ||B||)`，它只看两个向量在语义空间中的“方向夹角”，不受文本长短影响；
    - 值越接近 1 表示语义越相似（例如“上班晚到”和“迟到扣款”）。

    【类似的方法 / 替代方案】
    - 欧氏距离（L2 Distance）与点积（Dot Product）：若向量已单位归一化（L2 norm = 1），点积等价于余弦相似度且更快；
      这里完整计算分母范数，对任意未归一化的 Embedding 模型都通用，且使用纯 Python 标准库 `math` 无需安装 `numpy`。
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
