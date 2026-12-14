"""对话会话与消息生命周期服务：服务端维护对话历史；一轮完成后才作为下一轮的模型上下文。

【模块作用】
- 管理 `Conversation`（会话主表）与 `ConversationMessage`（消息明细表）的完整状态流转：
  `begin_turn`（校验归属 + 抢并发锁 + 加载历史 + 写入本轮 user）
  -> `append_message`（流式过程中追加工具调用/工具结果）
  -> `complete_turn`（写入最终回答 + 批量置 complete + 释放锁）
  或 `fail_turn`（回滚脏事务 + 保留半截文本 + 置 failed/interrupted + 释放锁）。

【核心机制对比（类似方法 / 替代方案）】
1. 历史上下文存储方式：
   - 替代方案 A（无状态客户端传 history）：前端每次请求把全部聊天记录打包发给后端，后端省去查库，
     但前端可以篡改历史 assistant/tool 内容诱导模型越权，且换设备/刷新页面后容易丢失上下文。
   - 替代方案 B（Redis / LangChain Memory 内存缓存）：读写更快，但重启易丢或需要额外维护 Redis 与数据库的双写一致性。
   - 本项目方案（SQLite 服务端持久化）：以数据库为单一事实来源（Single Source of Truth），
     零外部中间件依赖，天然支持多端历史回放、完整工具调用审计和异常断点留痕。
2. 同一会话防并发写入机制：
   - 替代方案 A（数据库悲观锁 `SELECT ... FOR UPDATE`）：SQLite 不支持行级锁，长时间持有锁会直接阻塞整库其他请求。
   - 替代方案 B（Redis `SET NX EX` 分布式锁）：适合多机高并发部署，但需要引入 Redis 基础设施。
   - 本项目方案（数据库行级租约字段 `active_request_id` + 10 分钟超时抢占 CAS 更新）：
     在纯 SQLite 单机/轻量场景下，用一条原子条件 `UPDATE` 即可实现防连点冲突（409）且自带防崩溃死锁自愈能力。
"""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from ..models.conversation import Conversation, ConversationMessage
from ..models.user import User
from ..schemas.agent import AgentInput, AgentResult


@dataclass
class ChatTurn:
    """描述一次用户提问的完整生命周期上下文（仅在单次请求内存中流转）。

    【作用是什么】
    - 作为 `begin_turn -> stream_agent_answer -> complete_turn / fail_turn` 之间的统一状态句柄，
      免去在多层函数调用间来回传递 5 个散落参数。

    【字段说明】
    - conversation_id：所属会话主键 ID。
    - title：会话标题（新建会话时自动截取首句提问前 50 字符）。
    - request_id：本轮唯一请求号，用于把本轮产生的 user/system/assistant/tool 多条消息绑在一起，
      成功时批量改 complete，失败时批量改 interrupted/failed，并作为会话并发锁的持有凭证。
    - messages：已组装好的、可直接发给 OpenAI Chat Completions 接口的消息列表（含 system + 历史 + 本轮 user）。
    - finished：幂等标记，避免 complete_turn 已成功后，finally 里的 fail_turn 再次误修改状态。

    【类似的方法 / 替代方案】
    - 也可以用普通 `dict` 或 Pydantic `BaseModel`；
      `@dataclass` 属于 Python 标准库，既有静态类型提示与字段自动补全，又没有 Pydantic 运行时校验的额外开销，最适合内部领域值对象。
    """

    conversation_id: str
    title: str
    request_id: str
    messages: list[dict]
    finished: bool = False


def owned_conversation(session: Session, user: User, conversation_id: str) -> Conversation:
    """按会话 ID、当前用户 ID 与租户 ID 三重条件校验并返回归属会话。

    【作用是什么】
    - 统一的数据归属守门员（Ownership Guard），供历史详情查询和续聊 `begin_turn` 共用。

    【安全设计说明】
    - 故意把“会话不存在”和“会话属于他人/其他租户”统一抛出 `404` 而不是区分 404/403，
      避免攻击者通过状态码差异枚举探测出其他用户存在的 `conversation_id`。
    """
    row = session.scalars(
        select(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.user_id == user.id,
            Conversation.tenant_id == user.tenant_id,
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(404, "对话不存在或无权访问")
    return row


def saved_messages(session: Session, conversation_id: str) -> list[ConversationMessage]:
    """按写入先后顺序读取某会话下已落库的全部消息记录。

    【为什么按自增主键 `id` 排序而不是按 `created_at` 排序】
    - 同一轮对话里，新建会话时会连续批量写入 `system`、历史消息与 `user` 消息，它们的 `created_at` 往往完全相同；
      自增整型主键 `ConversationMessage.id` 单调严格递增，能 100% 保证消息顺序不发生抖动或颠倒。
    """
    return list(
        session.scalars(
            select(ConversationMessage)
            .where(ConversationMessage.conversation_id == conversation_id)
            .order_by(ConversationMessage.id)
        ).all()
    )


def append_message(
    session: Session,
    turn: ChatTurn,
    raw: dict,
    message: str | None = None,
    commit: bool = True,
) -> None:
    """向当前轮次追加一条 `pending` 状态的对话过程消息（如工具调用指令、工具返回结果或最终回答）。

    【作用是什么】
    - 将 OpenAI 原始消息字典存入 `content`（JSON 列，供后续还原模型上下文），
      同时将面向人类展示的纯文本存入 `message` 列，做到“模型协议格式”与“前端展示文本”解耦存储。

    【为什么提供 `commit: bool = True` 参数】
    - 工具调用中间步骤传 `commit=True`：每完成一步工具执行就立即落库，即使后续大模型超时崩溃也能留痕排查；
    - 终态收尾 `complete_turn` 中传 `commit=False`：把最终 assistant 写入与批量改 `complete`、释放锁合并到同一事务中原子提交。
    """
    session.add(
        ConversationMessage(
            conversation_id=turn.conversation_id,
            request_id=turn.request_id,
            role=raw["role"],
            message=message if message is not None else (raw.get("content") or ""),
            content=raw,
            status="pending",
            created_at=datetime.now(timezone.utc),
        )
    )
    if commit:
        session.commit()


def _format_assistant_json(route: str, order_id: str | None, message: str) -> str:
    """将助手最终回答封装为约定的结构化 JSON 字符串（`ensure_ascii=False` 保留直观中文，减少无效转义 Token）。"""
    return json.dumps(
        {"route": route, "order_id": order_id, "message": message},
        ensure_ascii=False,
    )


def _to_model_message(item: ConversationMessage) -> dict:
    """将数据库记录还原为发给大模型的消息；assistant 统一为标准 JSON 格式。

    【作用是什么】
    - 把落库的 `ConversationMessage` 转换为 OpenAI Chat Completions 合法的消息字典。
    - 对“最终文本回复类 assistant”重新封装为标准 JSON 字符串；对 `user`、`tool` 和带 `tool_calls` 的 `assistant`
      仅白名单提取 OpenAI 协议字段（`role/content/tool_calls/tool_call_id`），剔除内部元数据（如 `answer`/`error`）。

    【为什么要把历史 assistant 还原成 JSON 而不是直接发纯文本】
    - 大模型会强烈模仿上下文里历史 assistant 的输出风格（Few-shot 效应）。
    - 如果发给模型的历史全是纯文本，模型在后续轮次很容易忘记输出 JSON 对象，导致流式解析器报格式错误；
      而前端展示依然读 item.message（纯文本），互不冲突。
    """
    if item.role == "assistant" and not item.content.get("tool_calls"):
        answer = item.content.get("answer")
        route = answer.get("route", "answer") if isinstance(answer, dict) else "answer"
        order_id = answer.get("order_id") if isinstance(answer, dict) else None
        text = item.message or (item.content.get("content") or "")
        return {"role": "assistant", "content": _format_assistant_json(route, order_id, text)}
    return {
        key: value
        for key, value in item.content.items()
        if key in {"role", "content", "tool_calls", "tool_call_id"}
    }


def _normalize_client_history(history: list[dict]) -> list[dict]:
    """首次建会话时兼容客户端传入的 history，将纯文本 assistant 同样统一为 JSON。

    【作用是什么】
    - 当老版客户端或新开页面带着未入库的纯文本 `history` 首次发起对话时，
      补齐与 `_to_model_message` 一致的 JSON 风格，避免首轮历史破坏大模型的结构化输出稳定性。
    """
    normalized: list[dict] = []
    for item in history:
        if item.get("role") == "assistant":
            text = (item.get("content") or "").strip()
            if not text.startswith("{"):
                normalized.append(
                    {"role": "assistant", "content": _format_assistant_json("answer", None, text)}
                )
                continue
        normalized.append(item)
    return normalized


def begin_turn(session: Session, user: User, payload: AgentInput, prompt: str) -> ChatTurn:
    """开启一轮新对话：校验权限、抢占会话并发锁、加载历史上下文并落库本轮 user 消息。

    【作用是什么】
    - 续聊分支（带 `conversation_id`）：校验归属 -> 原子抢锁（失败抛 409）-> 清理遗留未完成消息 -> 加载历史已完成上下文。
    - 新建分支（无 `conversation_id`）：创建会话主记录并直接持有锁 -> 兼容客户端传入的初始 history -> 落库初始系统与历史消息。
    - 两个分支最终都会写入本轮 `pending` 态 `user` 消息并立刻 `session.commit()`。

    【为什么在进入流式大模型调用前必须立刻 `commit()`】
    - SQLite 同一时刻只允许一个写事务；如果在 `begin_turn` 里不提交而一直拖到流式生成结束后（耗时 5~30 秒）才提交，
      会导致整库写锁被长期占用，引发其他用户的登录、下单、查工单请求全部触发 `database is locked`。
    - 提前提交后，通过业务层的 `active_request_id` 逻辑锁保护当前会话，同时把数据库连接释放回可用状态。
    """
    now = datetime.now(timezone.utc)
    request_id = uuid4().hex
    if payload.conversation_id:
        row = owned_conversation(session, user, payload.conversation_id)
        # 为什么加 active_request_id 并发锁 + 10 分钟超时（stale_before）：
        # - 防止用户在模型还没答完时连点发送，导致同一会话两路并发写入、历史消息交错错乱（直接返回 409）。
        # - 加 10 分钟超时兜底：如果进程异常崩溃（kill -9）没来得及执行 finally 释放锁，
        #   不加超时的话该会话会永久死锁无法再提问。
        # - 采用 CAS 条件 UPDATE（WHERE active_request_id IS NULL OR updated_at < stale_before）
        #   而非“先查再改”，由数据库保证同一毫秒内两个并发请求只有一个 rowcount == 1。
        stale_before = now - timedelta(minutes=10)
        acquired = session.execute(
            update(Conversation)
            .where(
                Conversation.id == row.id,
                or_(
                    Conversation.active_request_id.is_(None), Conversation.updated_at < stale_before
                ),
            )
            .values(active_request_id=request_id, updated_at=now)
            # synchronize_session=False：跳过 SQLAlchemy 对当前 Session 内存对象图的同步开销，批量/条件更新更轻量。
            .execution_options(synchronize_session=False)
        ).rowcount
        if not acquired:
            raise HTTPException(409, "此对话正在回答中，请稍后再发送")
        # 把上一轮因异常崩溃遗留的 pending 消息标记为 interrupted，防止它们混入后续上下文。
        session.execute(
            update(ConversationMessage)
            .where(
                ConversationMessage.conversation_id == row.id,
                ConversationMessage.status == "pending",
            )
            .values(status="interrupted")
        )
        # 为什么只加载 status == "complete" 且 role != "system" 的历史消息：
        # - 过滤 failed/interrupted：失败残缺的半截对话不该污染下一轮模型理解；
        # - 过滤旧 system：避免重复堆叠每一轮的系统提示词和 STREAM_FORMAT_RULE，节省 Token 且防止旧规则干扰。
        previous = [
            _to_model_message(item)
            for item in saved_messages(session, row.id)
            if item.status == "complete" and item.role != "system"
        ]
    else:
        row = Conversation(
            id=uuid4().hex,
            user_id=user.id,
            tenant_id=user.tenant_id,
            # 将连续空白换行折叠为单空格并截取前 50 字符作为默认会话标题。
            title=" ".join(payload.message.split())[:50],
            created_at=now,
            updated_at=now,
            active_request_id=request_id,
        )
        session.add(row)
        # flush() 先把 INSERT 发给数据库使主表记录就绪（满足后续子表外键约束），但不提交事务，保证整段初始化原子性。
        session.flush()
        # 新页面首次接入时兼容旧 history；有会话 ID 后一律使用数据库历史。
        previous = _normalize_client_history([item.model_dump() for item in payload.history])
    turn = ChatTurn(
        row.id,
        row.title,
        request_id,
        [
            {"role": "system", "content": prompt},
            *previous,
            {"role": "user", "content": payload.message},
        ],
    )
    # 仅在首次建会话时，把初始 system 和兼容进来的历史消息作为 complete 记录存档，便于详情页完整审计。
    if not payload.conversation_id:
        for raw in turn.messages[:-1]:
            session.add(
                ConversationMessage(
                    conversation_id=row.id,
                    request_id=request_id,
                    role=raw["role"],
                    message=raw.get("content") or "",
                    content=raw,
                    status="complete",
                    created_at=now,
                )
            )
    # 本轮用户提问初始标记为 pending：只有整轮回答成功完成后才在 complete_turn 中与工具/助手消息一并转为 complete。
    session.add(
        ConversationMessage(
            conversation_id=row.id,
            request_id=request_id,
            role="user",
            message=payload.message,
            content={"role": "user", "content": payload.message},
            status="pending",
            created_at=now,
        )
    )
    session.commit()
    return turn


def complete_turn(session: Session, turn: ChatTurn, result: AgentResult) -> AgentResult:
    """本轮问答成功收尾：原子写入最终助手回答、批量转正本轮消息状态并释放会话并发锁。

    【作用是什么】
    - 补全 `AgentResult` 上的 `conversation_id` 与 `title` 供前端更新侧边栏；
    - 在**同一个数据库事务**中完成三件事：
      1. 写入最终 `assistant` 消息（`commit=False`）；
      2. 把本轮 `request_id` 下所有 `pending` 消息（user / tool_calls / tool / assistant）一次性改为 `complete`；
      3. 校验锁凭证后清空 `Conversation.active_request_id` 并更新 `updated_at`。
    - 任一步失败均不会部分生效，避免出现“消息已 complete 但锁没释放”的半成功脏状态。
    """
    enriched = result.model_copy(
        update={"conversation_id": turn.conversation_id, "title": turn.title}
    )
    # 顶层 content 可直接还原成模型的历史消息；展示字段留在 answer 中。
    append_message(
        session,
        turn,
        {
            "role": "assistant",
            "content": result.message,
            "answer": {"route": result.route, "order_id": result.order_id},
        },
        result.message,
        commit=False,
    )
    # 批量将本轮产生的所有 pending 态过程消息提升为 complete，此后它们才会进入下一轮上下文。
    session.execute(
        update(ConversationMessage)
        .where(
            ConversationMessage.request_id == turn.request_id,
            ConversationMessage.status == "pending",
        )
        .values(status="complete")
    )
    # 释放锁时必须同时校验 active_request_id == turn.request_id，防止本轮耗时超 10 分钟后误释放新请求的锁。
    session.execute(
        update(Conversation)
        .where(
            Conversation.id == turn.conversation_id,
            Conversation.active_request_id == turn.request_id,
        )
        .values(active_request_id=None, updated_at=datetime.now(timezone.utc))
    )
    session.commit()
    # 置位幂等标记，通知外层 finally 中的 fail_turn 无需再执行失败清理。
    turn.finished = True
    return enriched


def fail_turn(
    session: Session,
    turn: ChatTurn,
    text: str = "",
    reason: str = "回答未完成",
    status: str = "failed",
) -> None:
    """本轮异常或中断时的收尾：回滚脏事务、保留已生成的半截文本、释放会话并发锁。

    【作用是什么】
    - 当流式问答因模型报错（`status="failed"`）或前端主动断开连接（`status="interrupted"`）中止时调用：
      1. 幂等检查 `turn.finished`，防止重复收尾；
      2. 先回滚可能处于错误态的数据库事务；
      3. 将本轮未完成的 `pending` 消息统一改标为失败/中断状态，使它们不会污染下一轮上下文；
      4. 额外保存一条带 `error` 原因的半截 `assistant` 留痕记录，供历史查看与排障；
      5. 安全释放当前请求持有的会话锁。
    """
    if turn.finished:
        return
    # 为什么先 rollback：如果前一步数据库操作抛了异常，Session 可能处于失效状态，不回滚直接写库会再次报错导致锁释放失败。
    session.rollback()
    session.execute(
        update(ConversationMessage)
        .where(
            ConversationMessage.request_id == turn.request_id,
            ConversationMessage.status == "pending",
        )
        .values(status=status)
    )
    session.add(
        ConversationMessage(
            conversation_id=turn.conversation_id,
            request_id=turn.request_id,
            role="assistant",
            message=text,
            content={"role": "assistant", "content": text, "error": reason},
            status=status,
            created_at=datetime.now(timezone.utc),
        )
    )
    # 释放锁时必须同时校验 active_request_id == turn.request_id：
    # 防止超时后已被新请求接管的锁被旧请求误释放。
    session.execute(
        update(Conversation)
        .where(
            Conversation.id == turn.conversation_id,
            Conversation.active_request_id == turn.request_id,
        )
        .values(active_request_id=None, updated_at=datetime.now(timezone.utc))
    )
    session.commit()
    turn.finished = True
