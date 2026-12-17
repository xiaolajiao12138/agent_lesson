"""RAG 知识库数据模型：文档主表（`KnowledgeDocument`）与文本切片向量表（`KnowledgeChunk`）。

【作用是什么】
为知识库管理后台和智能体检索增强生成（RAG）提供底层持久化结构：
- `KnowledgeDocument`：保存上传文档的元信息、全文内容、启停状态及切片总数；
- `KnowledgeChunk`：保存切分后的知识片段及其向量表示（`embedding`），并冗余 `tenant_id` 方便快速租户过滤。

【类似的方法 / 替代方案】
1. 专用向量数据库：Chroma、Milvus、Qdrant、Pinecone 或 PostgreSQL + `pgvector` 扩展；
2. 全文检索引擎：Elasticsearch / OpenSearch 或 SQLite FTS5 倒排索引。

【为什么要用这个方法】
在学习与中小体量企业知识库场景下，直接将切片与 `embedding`（浮点数组）存入 SQLite 的 `JSON` 列，
无需额外部署和维护独立向量数据库服务，零运维即可完整跑通“上传 → 切片 → 向量化 → 相似度召回 → 级联删除”
的全链路 RAG 流程；未来数据量增长到十万级切片以上时，只需替换检索层即可平滑迁移至 `pgvector` 或 Qdrant。
"""

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base


class KnowledgeDocument(Base):
    """知识库文档主表 ORM 模型（映射表 `knowledge_documents`）。

    【作用是什么】
    管理每篇业务规则/FAQ 文档的元数据、原文与上下线生命周期（`enabled` 启用可被召回，`draft` 草稿仅后台可见）。

    【字段与设计要点】
    - `tenant_id`、`status`、`updated_at` 均建立索引，支撑后台列表分页筛选以及检索时只查启用文档的高频查询；
    - `chunk_count` 为冗余计数字段，让列表页无需每次 `COUNT(*)` 关联切片表即可直接展示切分条数。
    """

    __tablename__ = "knowledge_documents"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # 租户隔离标识，确保不同店铺的知识库互不可见
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(String(100), nullable=False)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # 文件字节大小，用于前端展示与大小限制校验
    file_size: Mapped[int] = mapped_column(Integer)
    # 业务分类（如 order / after_sales / refund / shipping / ticket）
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    # 标签列表以 JSON 数组持久化，default=list 保证默认值为独立空列表
    tags: Mapped[str] = mapped_column(JSON, default=list)
    # 文档解析后的完整正文内容，支持后台预览及后续重新切分
    content: Mapped[str] = mapped_column(Text)
    # 启用状态（enabled/draft），建索引加速过滤仅启用的知识文档
    status: Mapped[str] = mapped_column(String(16), index=True, default="enabled")
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    # 文档后台索引状态：ready（已完成）/ processing（后台处理中）/ failed（失败）
    index_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="ready", server_default="ready"
    )
    # 后台解析/向量化失败时的错误原因；正常时为 None
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    updated_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class KnowledgeChunk(Base):
    """知识库文档切片与向量表 ORM 模型（映射表 `Knowledge_chunks`）。

    【作用是什么】
    存储从 `KnowledgeDocument` 拆解出的短文本块及对应的向量嵌入（`embedding`），供语义检索或关键词检索召回。

    【关键设计亮点】
    1. `ForeignKey("knowledge_documents.id", ondelete="CASCADE")`：
       配合 `db.py` 开启的 `PRAGMA foreign_keys=ON`，删除文档主记录时数据库会自动级联清理其名下所有切片，
       避免留下“孤儿切片”被智能体错误召回；
    2. `embedding: Mapped[list[float] | None]` 允许为 `None`：
       在未配置向量模型或向量生成失败降级为关键词检索时，切片依然可以正常入库保存，提升系统容错性；
    3. 冗余 `tenant_id` 并建索引：召回查询可以直接在切片表内按租户初筛，减少跨表扫描开销。
    """

    __tablename__ = "Knowledge_chunks"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    document_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_documents.id", ondelete="CASCADE"), index=True
    )
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    # 切片在原文档中的顺序编号（从 0 或 1 递增），便于召回结果定位上下文片段
    chunk_index: Mapped[int] = mapped_column(Integer)
    content: Mapped[str] = mapped_column(Text)
    # 文本向量（浮点数列表），以 JSON 形式存储；降级或尚未计算时为 None
    embedding: Mapped[list[float] | None] = mapped_column(JSON, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
