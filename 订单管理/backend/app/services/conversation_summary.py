"""会话早期历史自动增量摘要服务（Conversation Summary Memory）。

【核心设计要点】
1. 原始记录零破坏：所有原始聊天消息完整保留在 `agent_messages` 表中，前端上翻历史不受任何影响；
   摘要独立保存在 `agent_conversation_summaries` 表，仅在组装大模型上下文时替代 `id <= last_message_id` 的早期消息。
2. 增量边界 `last_message_id`：
   - 每次摘要记录已覆盖到的最后一条 `ConversationMessage.id`；
   - 后续对话再次触发阈值时，只需将“上次结构化摘要 + `last_message_id` 之后新增的早期完整对话轮次”发给模型做增量合并，
     避免 100 轮对话时每次全量重扫全部历史，把摘要成本锁定在 O(新增轮次)。
3. 严保 Tool Calling 配对完整性：
   - 以 `DialogueTurnUnit`（一轮完整的 `user -> [assistant(tool_calls) -> tool...] -> assistant`）为最小切分原子，
     绝不把某次 `assistant(tool_calls)` 和它的 `tool` 观察结果劈成两半，也绝不把未完成/失败/中断或挂起中的 HITL 草稿轮次塞进摘要。
4. 防已遗忘偏好复活：
   - 当用户删除或修改了某项长期记忆后，历史摘要中的 `user_constraints` 若仍残留旧默认偏好字样，
     在读取与注入时会自动清洗并附加优先级警示，彻底杜绝旧摘要“借尸还魂”恢复已删除偏好。
5. 失败优雅降级：
   - 若调用大模型生成摘要超时、报错或返回非法 JSON，自动记录 `AgentTrace` 并切换至本地确定性实体摘要器兜底，
     绝不阻塞用户当前的正常业务问答。
"""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..core.config import Settings
from ..models.conversation import Conversation, ConversationMessage
from ..models.memory import ConversationSummaryRecord
from ..models.user import User
from ..schemas.memory import StructuredConversationSummary, SummaryEntity
from .token_counter import estimate_messages_tokens, estimate_text_tokens, estimate_tools_tokens

_ORDER_NO_RE = re.compile(r"\b(?:NO|ORD|ORDER)-[A-Za-z0-9_-]+\b")
_TICKET_CODE_RE = re.compile(r"\bTKT-[A-Za-z0-9_-]+\b")
_PREFERENCE_CONSTRAINT_RE = re.compile(
    r"(?:默认(?:只)?(?:查询|显示|展示)|以后(?:查询|回答)|回复风格|尽量简洁|详细解释)"
)


@dataclass(slots=True)
class DialogueTurnUnit:
    """语义完整的单轮历史对话原子单元（保证 `assistant(tool_calls)` 与 `tool` 绝不被拆散）。"""

    first_message_id: int
    last_message_id: int
    messages: list[dict[str, Any]]
    user_text: str


def _to_clean_openai_msg(item: ConversationMessage) -> dict[str, Any]:
    """将单条 `complete` 状态的数据库消息还原为干净的 OpenAI 消息字典。"""
    if item.role == "assistant" and not (item.content or {}).get("tool_calls"):
        answer = (item.content or {}).get("answer")
        route = answer.get("route", "answer") if isinstance(answer, dict) else "answer"
        order_id = answer.get("order_id") if isinstance(answer, dict) else None
        text = item.message or ((item.content or {}).get("content") or "")
        return {
            "role": "assistant",
            "content": json.dumps(
                {"route": route, "order_id": order_id, "message": text},
                ensure_ascii=False,
            ),
        }
    return {
        key: value
        for key, value in (item.content or {}).items()
        if key in {"role", "content", "tool_calls", "tool_call_id"}
    }


def sanitize_paired_messages(raw_messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """清洗消息序列，确保每一条含 `tool_calls` 的 `assistant` 消息都紧跟完整配对的 `tool` 结果消息。

    - 丢弃缺少配对 `tool` 结果的残缺 `assistant(tool_calls)`；
    - 丢弃没有前置 `assistant(tool_calls)` 声明的孤儿 `tool` 消息；
    - 避免脏历史或异常中断残留导致大模型接口返回 HTTP 400 协议错误。
    """
    cleaned: list[dict[str, Any]] = []
    idx = 0
    total = len(raw_messages)
    while idx < total:
        msg = raw_messages[idx]
        role = msg.get("role")
        if role == "assistant" and msg.get("tool_calls"):
            calls = msg.get("tool_calls") or []
            expected_ids = [
                str(c.get("id"))
                for c in calls
                if isinstance(c, dict) and c.get("id")
            ]
            if not expected_ids:
                idx += 1
                continue
            lookahead = idx + 1
            collected_tools: list[dict[str, Any]] = []
            found_ids: set[str] = set()
            while lookahead < total and raw_messages[lookahead].get("role") == "tool":
                t_msg = raw_messages[lookahead]
                tc_id = str(t_msg.get("tool_call_id") or "")
                if tc_id in expected_ids:
                    collected_tools.append(t_msg)
                    found_ids.add(tc_id)
                lookahead += 1
            # 只有所有 tool_call_id 全部收齐配对时，才把这组工具调用纳入干净上下文
            if all(eid in found_ids for eid in expected_ids):
                cleaned.append(msg)
                cleaned.extend(collected_tools)
            idx = lookahead
            continue

        if role == "tool":
            # 孤儿 tool 消息直接跳过
            idx += 1
            continue

        cleaned.append(msg)
        idx += 1
    return cleaned


def build_complete_turn_units(
    records: list[ConversationMessage],
    after_message_id: int = 0,
) -> list[DialogueTurnUnit]:
    """将数据库历史记录（仅采纳 `status == 'complete'` 且 `id > after_message_id`）聚合为完整对话轮次单元列表。"""
    eligible = [
        r
        for r in records
        if r.status == "complete" and r.role != "system" and r.id > after_message_id
    ]
    if not eligible:
        return []

    raw_groups: list[list[ConversationMessage]] = []
    current_group: list[ConversationMessage] = []
    for rec in eligible:
        if rec.role == "user":
            if current_group:
                raw_groups.append(current_group)
            current_group = [rec]
        else:
            if current_group:
                current_group.append(rec)
    if current_group:
        raw_groups.append(current_group)

    units: list[DialogueTurnUnit] = []
    for group in raw_groups:
        # 完整的一轮历史对话必须以最终 assistant 回答闭合，防止未完成/半途挂起轮次混入摘要
        has_closing_assistant = any(
            r.role == "assistant" and not (r.content or {}).get("tool_calls") for r in group
        )
        if not has_closing_assistant:
            continue
        converted = sanitize_paired_messages([_to_clean_openai_msg(r) for r in group])
        if not converted or converted[0].get("role") != "user":
            continue
        units.append(
            DialogueTurnUnit(
                first_message_id=group[0].id,
                last_message_id=group[-1].id,
                messages=converted,
                user_text=group[0].message or "",
            )
        )
    return units


def get_conversation_summary(
    session: Session,
    current_user: User,
    conversation_id: str,
) -> ConversationSummaryRecord | None:
    """按租户、用户与会话 ID 三重归属校验读取已持久化的会话增量摘要。"""
    return session.scalars(
        select(ConversationSummaryRecord).where(
            ConversationSummaryRecord.conversation_id == conversation_id,
            ConversationSummaryRecord.tenant_id == current_user.tenant_id,
            ConversationSummaryRecord.user_id == current_user.id,
        )
    ).one_or_none()


def sanitize_summary_dict(
    summary_data: dict[str, Any],
    *,
    memory_enabled: bool = True,
    active_memory_keys: set[str] | None = None,
) -> dict[str, Any]:
    """清洗摘要数据：当长期记忆已关闭或相关记忆键已被删除时，剥离摘要里可能残留的历史长期偏好约束。"""
    cleaned = {
        "summary": str(summary_data.get("summary") or "").strip(),
        "important_entities": list(summary_data.get("important_entities") or []),
        "pending_questions": list(summary_data.get("pending_questions") or []),
        "user_constraints": list(summary_data.get("user_constraints") or []),
    }
    if not memory_enabled or not active_memory_keys:
        cleaned["user_constraints"] = [
            c
            for c in cleaned["user_constraints"]
            if not _PREFERENCE_CONSTRAINT_RE.search(str(c))
        ]
    return cleaned


def format_summary_for_prompt(
    summary_data: dict[str, Any],
    *,
    memory_enabled: bool = True,
    active_memory_keys: set[str] | None = None,
) -> str:
    """将结构化会话摘要渲染为带事实边界保护的系统提示文本。"""
    safe = sanitize_summary_dict(
        summary_data,
        memory_enabled=memory_enabled,
        active_memory_keys=active_memory_keys,
    )
    summary_text = safe.get("summary")
    if not summary_text:
        return ""

    parts = [
        "【当前会话早期历史对话摘要】",
        "注意：以下仅为本会话较早轮次的背景摘要。订单状态、金额、退款与工单审批状态可能随时变化，涉及实时状态必须重新调用工具核实，不得直接把历史摘要当作最新状态；用户的长期习惯仅以【当前生效的用户个人长期记忆偏好】为准，摘要中未在当前长期记忆列出的旧偏好一律不得生效。",
        f"- 历史背景摘要：{summary_text}",
    ]
    entities = safe.get("important_entities") or []
    if entities:
        ent_texts = [
            f"{e.get('type', 'entity')}:{e.get('reference')}"
            for e in entities
            if isinstance(e, dict) and e.get("reference")
        ]
        if ent_texts:
            parts.append(f"- 曾提及的关键单号/实体：{', '.join(ent_texts)}")
    pending = [str(q).strip() for q in (safe.get("pending_questions") or []) if str(q).strip()]
    if pending:
        parts.append(f"- 历史跟进事项：{'；'.join(pending[:5])}")
    constraints = [str(c).strip() for c in (safe.get("user_constraints") or []) if str(c).strip()]
    if constraints:
        parts.append(f"- 本会话内诉求说明：{'；'.join(constraints[:5])}")
    return "\n".join(parts)


def _build_deterministic_fallback_summary(
    previous_summary: dict[str, Any] | None,
    units_to_archive: list[DialogueTurnUnit],
) -> StructuredConversationSummary:
    """当大模型摘要请求失败或返回格式异常时的本地确定性降级摘要器（保证 100% 合法结构且不篡改业务单号）。"""
    prev_text = str((previous_summary or {}).get("summary") or "").strip()
    existing_entities: dict[tuple[str, str], SummaryEntity] = {}
    for item in (previous_summary or {}).get("important_entities") or []:
        if isinstance(item, dict) and item.get("reference"):
            t = item.get("type") if item.get("type") in {"order", "ticket", "other"} else "other"
            ref = str(item["reference"]).strip()[:64]
            if ref:
                existing_entities[(t, ref)] = SummaryEntity(type=t, reference=ref)

    topics: list[str] = []
    for unit in units_to_archive:
        u_clean = " ".join(unit.user_text.split())[:60]
        if u_clean:
            topics.append(u_clean)
        joined_blob = json.dumps(unit.messages, ensure_ascii=False)
        for ono in _ORDER_NO_RE.findall(joined_blob):
            existing_entities[("order", ono)] = SummaryEntity(type="order", reference=ono[:64])
        for tcode in _TICKET_CODE_RE.findall(joined_blob):
            existing_entities[("ticket", tcode)] = SummaryEntity(
                type="ticket", reference=tcode[:64]
            )

    recent_topics = "；".join(topics[-6:])
    if prev_text and recent_topics:
        merged_text = f"{prev_text} 后续讨论了：{recent_topics}。"
    elif recent_topics:
        merged_text = f"用户此前在本会话中依次咨询了：{recent_topics}。"
    else:
        merged_text = prev_text or "用户此前进行了多轮订单与客服咨询。"

    return StructuredConversationSummary(
        summary=merged_text[:1150],
        important_entities=list(existing_entities.values())[:20],
        pending_questions=list((previous_summary or {}).get("pending_questions") or [])[:5],
        user_constraints=[],
    )


async def _request_llm_summary(
    llm_client: Any,
    model_name: str,
    previous_summary: dict[str, Any] | None,
    units_to_archive: list[DialogueTurnUnit],
) -> StructuredConversationSummary:
    """调用大模型将旧摘要与新增早期对话轮次增量合并为 `StructuredConversationSummary`。"""
    dialogue_lines: list[str] = []
    for idx, unit in enumerate(units_to_archive, start=1):
        for msg in unit.messages:
            role = msg.get("role")
            if role == "user":
                dialogue_lines.append(f"[轮次{idx}-用户] {str(msg.get('content') or '')[:300]}")
            elif role == "tool":
                dialogue_lines.append(f"[轮次{idx}-工具结果] {str(msg.get('content') or '')[:300]}")
            elif role == "assistant" and not msg.get("tool_calls"):
                dialogue_lines.append(f"[轮次{idx}-助手] {str(msg.get('content') or '')[:300]}")

    prev_json = (
        json.dumps(previous_summary, ensure_ascii=False) if previous_summary else "无（首次生成摘要）"
    )
    prompt_messages = [
        {
            "role": "system",
            "content": (
                "你是严谨的客服会话摘要器。请基于【已有摘要】与【新增早期对话】生成增量合并后的 JSON 摘要。"
                "严格遵守：1. 严禁编造或篡改任何订单号、金额、工单号和状态；"
                "2. 不要将用户的跨会话长期默认查询习惯写入 user_constraints；"
                '3. 仅输出合法 JSON 对象，格式为 {"summary":"简要事实摘要","important_entities":[{"type":"order"|"ticket"|"other","reference":"单号"}],"pending_questions":[],"user_constraints":[]}。'
            ),
        },
        {
            "role": "user",
            "content": f"【已有摘要】\n{prev_json}\n\n【新增早期对话】\n" + "\n".join(dialogue_lines),
        },
    ]

    stream = await llm_client.chat.completions.create(
        model=model_name,
        messages=prompt_messages,
        response_format={"type": "json_object"},
        stream=True,
    )
    chunks: list[str] = []
    async with stream:
        async for chunk in stream:
            if not getattr(chunk, "choices", None):
                continue
            delta = chunk.choices[0].delta
            if getattr(delta, "content", None):
                chunks.append(delta.content)

    raw_text = "".join(chunks).strip()
    if not raw_text:
        raise ValueError("模型返回空摘要")
    return StructuredConversationSummary.model_validate_json(raw_text)


def save_conversation_summary(
    session: Session,
    current_user: User,
    conversation_id: str,
    structured: StructuredConversationSummary,
    new_last_message_id: int,
) -> ConversationSummaryRecord:
    """持久化或按乐观锁增量推进会话摘要记录（仅当 `new_last_message_id` 前进时更新，防并发回退）。"""
    conv = session.get(Conversation, conversation_id)
    if conv is None or conv.user_id != current_user.id or conv.tenant_id != current_user.tenant_id:
        raise PermissionError("记忆归属校验失败")

    summary_dict = structured.model_dump(mode="json")
    rendered_text = format_summary_for_prompt(summary_dict)
    est_tokens = estimate_text_tokens(rendered_text)
    now = datetime.now(timezone.utc)

    for _attempt in range(3):
        existing = session.scalars(
            select(ConversationSummaryRecord).where(
                ConversationSummaryRecord.conversation_id == conversation_id,
                ConversationSummaryRecord.tenant_id == current_user.tenant_id,
                ConversationSummaryRecord.user_id == current_user.id,
            )
        ).one_or_none()

        if existing is not None:
            # 并发/重入保护：若其他请求已推进到相同或更新的消息边界，直接返回最新记录，绝不倒退
            if existing.last_message_id >= new_last_message_id:
                return existing
            expected_ver = existing.version
            updated = session.execute(
                update(ConversationSummaryRecord)
                .where(
                    ConversationSummaryRecord.id == existing.id,
                    ConversationSummaryRecord.version == expected_ver,
                )
                .values(
                    summary=summary_dict,
                    last_message_id=new_last_message_id,
                    token_count=est_tokens,
                    version=expected_ver + 1,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            ).rowcount
            if updated == 1:
                session.commit()
                session.expire_all()
                refreshed = session.get(ConversationSummaryRecord, existing.id)
                assert refreshed is not None
                return refreshed
            session.rollback()
            continue

        record = ConversationSummaryRecord(
            id=uuid4().hex,
            tenant_id=current_user.tenant_id,
            user_id=current_user.id,
            conversation_id=conversation_id,
            summary=summary_dict,
            last_message_id=new_last_message_id,
            token_count=est_tokens,
            version=1,
            created_at=now,
            updated_at=now,
        )
        try:
            session.add(record)
            session.commit()
            return record
        except IntegrityError:
            session.rollback()
            continue

    existing_final = get_conversation_summary(session, current_user, conversation_id)
    if existing_final is not None:
        return existing_final
    raise RuntimeError("摘要保存并发冲突")


async def maybe_summarize_conversation_history(
    *,
    session: Session,
    current_user: User,
    conversation_id: str | None,
    history_records: list[ConversationMessage],
    system_prompt: str,
    format_rule: str,
    user_message: str,
    memory_prompt: str,
    tools_schema: list[dict[str, Any]] | None,
    settings: Settings,
    llm_client: Any,
    trace: Any | None = None,
    has_pending_draft: bool = False,
) -> tuple[dict[str, Any] | None, int, list[DialogueTurnUnit], bool]:
    """按 Token 阈值判断是否需要对较早历史轮次做增量摘要。

    返回值：`(summary_dict, summary_last_message_id, remaining_recent_turn_units, did_summarize)`
    """
    existing_rec: ConversationSummaryRecord | None = None
    if conversation_id:
        existing_rec = await run_in_threadpool(
            get_conversation_summary, session, current_user, conversation_id
        )

    base_last_id = existing_rec.last_message_id if existing_rec is not None else 0
    existing_summary = dict(existing_rec.summary) if existing_rec is not None else None
    post_summary_units = build_complete_turn_units(history_records, after_message_id=base_last_id)

    # 未开启自动摘要、无持久化会话 ID、处于挂起 HITL 草稿状态或轮次数不足保留窗口时，直接返回现有状态
    keep_turns = max(1, settings.context_recent_turns)
    if (
        not settings.context_summary_enabled
        or not conversation_id
        or has_pending_draft
        or len(post_summary_units) <= keep_turns
    ):
        return existing_summary, base_last_id, post_summary_units, False

    # 估算压缩前完整输入 + 工具定义 + 输出预留的总 Token，仅在达到或超过 context_summary_threshold 时才触发
    candidate_msgs: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    if memory_prompt:
        candidate_msgs.append({"role": "system", "content": memory_prompt})
    if existing_summary:
        candidate_msgs.append(
            {"role": "system", "content": format_summary_for_prompt(existing_summary)}
        )
    for unit in post_summary_units:
        candidate_msgs.extend(unit.messages)
    candidate_msgs.append({"role": "user", "content": user_message})
    candidate_msgs.append({"role": "system", "content": format_rule})

    estimated_total = (
        estimate_messages_tokens(candidate_msgs)
        + estimate_tools_tokens(tools_schema)
        + max(0, settings.context_reserved_output_tokens)
    )
    if estimated_total < settings.context_summary_threshold:
        return existing_summary, base_last_id, post_summary_units, False

    units_to_archive = post_summary_units[:-keep_turns]
    kept_recent_units = post_summary_units[-keep_turns:]
    new_boundary_id = units_to_archive[-1].last_message_id

    if trace is not None:
        trace.stage = "summary_generate"
    try:
        if llm_client is None:
            raise RuntimeError("模型客户端不可用")
        structured = await _request_llm_summary(
            llm_client,
            settings.openai_model,
            existing_summary,
            units_to_archive,
        )
    except Exception as exc:
        if trace is not None:
            trace.stage = "summary_generate"
            trace.report("summary_generate_fallback", exc)
            # 摘要已走降级恢复，重置 reported 标记以免影响本轮正常对话结束判断
            trace.reported = False
        structured = _build_deterministic_fallback_summary(existing_summary, units_to_archive)

    if trace is not None:
        trace.stage = "summary_save"
    try:
        saved_rec = await run_in_threadpool(
            save_conversation_summary,
            session,
            current_user,
            conversation_id,
            structured,
            new_boundary_id,
        )
        return dict(saved_rec.summary), saved_rec.last_message_id, kept_recent_units, True
    except Exception as exc:
        if trace is not None:
            trace.stage = "summary_save"
            trace.report("summary_save_fallback", exc)
            trace.reported = False
        # 即使数据库持久化摘要失败，内存里也使用刚生成的摘要完成本轮压缩降级
        return structured.model_dump(mode="json"), new_boundary_id, kept_recent_units, True
