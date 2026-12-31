"""上下文工程（Context Engineering）与短期记忆指代消解核心管理器。

【模块职责】
1. 6 级上下文优先级组装与动态 Token 预算裁剪（`build_budgeted_model_messages`）：
   - P1（最高，不可裁）：系统规则与权限提示词（`STREAM_SYSTEM_PROMPT` + `STREAM_FORMAT_RULE`）+ Tools Schema + 输出预留空间；
   - P2（不可裁）：当前用户明确指令（本轮 `user` 消息）；
   - P3（保配对，超长内容智能截断）：当前轮次已执行的工具调用及真实返回证据（`assistant(tool_calls)` + `tool`）；
   - P4（按整轮原子滑窗裁剪）：当前会话近期完整历史对话（`DialogueTurnUnit`）；
   - P5（按条数缩减）：当前生效的用户跨会话长期偏好（`active_memories`）；
   - P6（最先让路）：较早轮次的历史会话摘要（`summary_data`）。
2. 短期会话实体焦点追踪与售后订单指代消解（`resolve_after_sales_order_in_context`）：
   - 支持同一会话内跨多轮指代（“查所有订单” -> “第二笔什么状态” -> “这笔多少钱” -> “帮我给这笔订单申请售后”）；
   - 当用户名下存在多笔订单且当前上下文无法唯一定位目标订单时，确定性拦截盲猜并引导模型向用户追问确认；
   - 始终通过 `find_owned_order` 强制重验数据库本人及本租户归属，绝不因上下文压缩或摘要而放宽权限校验。
"""

import json
import re
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..models.order import Order
from ..models.user import User
from ..schemas.order import orderstatus
from .conversation_summary import (
    DialogueTurnUnit,
    format_summary_for_prompt,
    sanitize_paired_messages,
)
from .memory import format_memories_for_prompt
from .token_counter import (
    estimate_messages_tokens,
    estimate_tools_tokens,
    is_exact_tokenizer,
)

ORDER_STATUS_LABELS = {member.name: member.value for member in orderstatus}
ORDER_STATUS_LABELS.update({member.value: member.value for member in orderstatus})

_ORDINAL_PATTERNS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"第\s*[一1]\s*(?:笔|单|条|个)"), 0),
    (re.compile(r"第\s*[二2两]\s*(?:笔|单|条|个)"), 1),
    (re.compile(r"第\s*[三3]\s*(?:笔|单|条|个)"), 2),
    (re.compile(r"第\s*[四4]\s*(?:笔|单|条|个)"), 3),
    (re.compile(r"第\s*[五5]\s*(?:笔|单|条|个)"), 4),
    (re.compile(r"最后\s*[一1]?\s*(?:笔|单|条|个)"), -1),
)


class ContextBudgetExceededError(ValueError):
    """当裁剪掉所有可选历史、摘要与记忆后，最低必要上下文仍超出 Token 总预算时抛出的可解释异常。"""


@dataclass(slots=True)
class ContextBuildResult:
    """单轮模型请求前的上下文构建产物与 Token 预算审计报告。"""

    messages: list[dict[str, Any]]
    budget_report: dict[str, Any]


def _compact_oversized_tool_content(content: str, max_chars: int = 1600) -> str:
    """在不破坏 JSON 合法性与 `tool_call_id` 配对的前提下，对异常超长的单条工具返回内容做预算内安全截断。"""
    if len(content) <= max_chars:
        return content
    try:
        parsed = json.loads(content)
    except ValueError:
        return content[: max_chars - 40] + "...(内容超长已按上下文预算截断)"

    if isinstance(parsed, dict):
        compacted = dict(parsed)
        for list_key in ("matches", "orders", "tickets", "memories"):
            items = compacted.get(list_key)
            if isinstance(items, list) and items:
                trimmed_items = []
                for item in items[:5]:
                    if isinstance(item, dict):
                        small_item = {
                            k: (v[:240] + "…" if isinstance(v, str) and len(v) > 240 else v)
                            for k, v in item.items()
                        }
                        trimmed_items.append(small_item)
                    else:
                        trimmed_items.append(item)
                compacted[list_key] = trimmed_items
                compacted["truncated_for_budget"] = True
        dumped = json.dumps(compacted, ensure_ascii=False)
        if len(dumped) <= max_chars:
            return dumped
    return json.dumps(
        {
            "summary_excerpt": content[: max(200, max_chars - 120)],
            "truncated_for_budget": True,
        },
        ensure_ascii=False,
    )


def build_budgeted_model_messages(
    *,
    system_prompt: str,
    format_rule: str,
    current_user_message: str,
    recent_turn_units: list[list[dict[str, Any]]] | list[DialogueTurnUnit],
    in_flight_round_messages: list[dict[str, Any]],
    active_memories: list[dict[str, Any]],
    memory_enabled: bool,
    summary_data: dict[str, Any] | None,
    tools_schema: list[dict[str, Any]] | None,
    settings: Settings,
) -> ContextBuildResult:
    """按照 6 级上下文优先级组装模型输入 `messages`，并在超出预算时由低优先级向高优先级逐级安全裁剪。"""
    max_tokens = max(256, settings.context_max_tokens)
    reserved_out = max(0, min(settings.context_reserved_output_tokens, max_tokens - 64))
    tools_tokens = estimate_tools_tokens(tools_schema)
    available_for_messages = max_tokens - reserved_out - tools_tokens

    normalized_units: list[list[dict[str, Any]]] = [
        list(u.messages) if isinstance(u, DialogueTurnUnit) else list(u)
        for u in recent_turn_units
    ]
    paired_in_flight = sanitize_paired_messages(list(in_flight_round_messages))

    mem_limit = settings.memory_max_items if memory_enabled else 0
    cur_memories = list(active_memories[: max(0, mem_limit)]) if mem_limit > 0 else []
    active_keys = {str(m.get("memory_key")) for m in cur_memories if m.get("memory_key")}

    cur_summary_text = (
        format_summary_for_prompt(
            summary_data,
            memory_enabled=memory_enabled,
            active_memory_keys=active_keys,
        )
        if summary_data
        else ""
    )

    def _assemble(
        summary_txt: str,
        mem_items: list[dict[str, Any]],
        hist_units: list[list[dict[str, Any]]],
        round_msgs: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        assembled: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        mem_txt = format_memories_for_prompt(mem_items, max_items=len(mem_items))
        if mem_txt:
            assembled.append({"role": "system", "content": mem_txt})
        if summary_txt:
            assembled.append({"role": "system", "content": summary_txt})
        for unit_msgs in hist_units:
            assembled.extend(unit_msgs)
        assembled.append({"role": "user", "content": current_user_message})
        assembled.append({"role": "system", "content": format_rule})
        assembled.extend(round_msgs)
        return assembled

    initial_messages = _assemble(cur_summary_text, cur_memories, normalized_units, paired_in_flight)
    tokens_before = estimate_messages_tokens(initial_messages) + tools_tokens + reserved_out

    trim_count = 0
    working_summary = cur_summary_text
    working_memories = list(cur_memories)
    working_units = list(normalized_units)
    working_in_flight = list(paired_in_flight)

    def _fits() -> bool:
        msgs = _assemble(working_summary, working_memories, working_units, working_in_flight)
        return estimate_messages_tokens(msgs) <= available_for_messages

    if not _fits():
        # 第一步：对本轮异常超长的单条工具返回结果做结构化瘦身（保持 P3 完整配对）
        compacted_any = False
        new_in_flight: list[dict[str, Any]] = []
        for msg in working_in_flight:
            if msg.get("role") == "tool" and isinstance(msg.get("content"), str) and len(msg["content"]) > 1600:
                new_in_flight.append({**msg, "content": _compact_oversized_tool_content(msg["content"], 1600)})
                compacted_any = True
            else:
                new_in_flight.append(msg)
        if compacted_any:
            working_in_flight = new_in_flight
            trim_count += 1

    # 第二步（裁剪 P6）：移除较早历史摘要块
    if not _fits() and working_summary:
        working_summary = ""
        trim_count += 1

    # 第三步（裁剪 P4）：按从旧到新整轮弹出近期历史对话单元（绝不拆散单轮工具配对）
    while not _fits() and working_units:
        working_units.pop(0)
        trim_count += 1

    # 第四步（裁剪 P5）：逐条缩减长期偏好记忆注入数量
    while not _fits() and working_memories:
        working_memories.pop()
        trim_count += 1

    # 第五步：若本轮工具结果仍然极长，做二级极限摘要压缩（480 字符）
    if not _fits() and working_in_flight:
        tighter_in_flight: list[dict[str, Any]] = []
        changed = False
        for msg in working_in_flight:
            if msg.get("role") == "tool" and isinstance(msg.get("content"), str) and len(msg["content"]) > 480:
                tighter_in_flight.append({**msg, "content": _compact_oversized_tool_content(msg["content"], 480)})
                changed = True
            else:
                tighter_in_flight.append(msg)
        if changed:
            working_in_flight = tighter_in_flight
            trim_count += 1

    final_messages = _assemble(working_summary, working_memories, working_units, working_in_flight)
    final_msg_tokens = estimate_messages_tokens(final_messages)
    tokens_after = final_msg_tokens + tools_tokens + reserved_out

    if final_msg_tokens > available_for_messages:
        raise ContextBudgetExceededError(
            "当前输入或上下文超出模型处理容量上限，请精简问题或新建对话后分步提问"
        )

    report = {
        "exact_tokenizer": is_exact_tokenizer(),
        "max_tokens": max_tokens,
        "reserved_output_tokens": reserved_out,
        "tools_tokens": tools_tokens,
        "tokens_before_trim": tokens_before,
        "tokens_after_trim": tokens_after,
        "trim_count": trim_count,
        "injected_memories": len(working_memories),
        "injected_recent_turns": len(working_units),
        "has_summary": bool(working_summary),
    }
    return ContextBuildResult(messages=final_messages, budget_report=report)


def _extract_recent_order_list_from_messages(
    messages: list[dict[str, Any]], owned_orders: list[Order]
) -> list[Order] | None:
    """从最近一次 `lookup_orders` 工具返回结果中提取向用户展示过的有序订单实体列表。"""
    owned_by_id = {o.id: o for o in owned_orders}
    for msg in reversed(messages):
        if msg.get("role") != "tool":
            continue
        try:
            data = json.loads(str(msg.get("content") or ""))
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("orders"), list):
            ordered: list[Order] = []
            for item in data["orders"]:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    matched = owned_by_id.get(item["id"])
                    if matched is not None:
                        ordered.append(matched)
            if ordered:
                return ordered
            break
    return None


def infer_focused_order_from_dialogue(
    dialogue_messages: list[dict[str, Any]],
    owned_orders: list[Order],
) -> Order | None:
    """基于同一会话内的短期记忆上下文，推断用户与助手最近正在单笔聚焦讨论的唯一订单。

    典型多轮轨迹：
    1) 用户：“查询我的所有订单” -> 工具返回 [NO-001, NO-002]（此时多笔并列，尚无单一焦点）；
    2) 用户：“第二笔订单是什么状态？” -> 助手回答“订单 NO-002 状态为已发货”（此时焦点收敛到 NO-002）；
    3) 用户：“这笔订单多少钱？” -> 助手继续回答 NO-002 的金额（焦点仍为 NO-002）；
    4) 用户：“帮我给这笔订单申请售后” -> 本函数从步骤 2/3 收敛的单笔上下文识别出唯一焦点 `NO-002`！
    """
    if not owned_orders or not dialogue_messages:
        return None
    by_id = {o.id: o for o in owned_orders}

    # 从最近一条已完成的历史消息向前扫描，检查最近一轮对话是否已经唯一聚焦于某一笔订单
    for idx in range(len(dialogue_messages) - 1, -1, -1):
        msg = dialogue_messages[idx]
        role = msg.get("role")

        if role == "assistant" and not msg.get("tool_calls"):
            raw_content = str(msg.get("content") or "")
            # 1) 检查助手结构化 JSON 回复中是否携带了经核实的唯一 order_id
            try:
                parsed = json.loads(raw_content)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                ans_oid = parsed.get("order_id")
                if isinstance(ans_oid, str) and ans_oid in by_id:
                    return by_id[ans_oid]
                msg_body = str(parsed.get("message") or "")
            else:
                msg_body = raw_content

            # 2) 检查该条助手回复正文是否【唯一】提及了用户名下的某一个订单号（若同时罗列了多个订单号则说明是列表展示，不是单笔聚焦！）
            mentioned = [
                o for o in owned_orders if o.order.casefold() in msg_body.casefold()
            ]
            if len(mentioned) == 1:
                return mentioned[0]
            if len(mentioned) > 1:
                # 最近一轮助手刚并列展示了多笔订单，说明此时尚无唯一焦点！
                return None

        if role == "user":
            u_text = str(msg.get("content") or "")
            # 检查历史用户提问中是否明确点名了某个订单号，或使用了“第X笔”序号词
            u_mentioned = [
                o
                for o in owned_orders
                if o.order.casefold() in u_text.casefold() or o.id.casefold() in u_text.casefold()
            ]
            if len(u_mentioned) == 1:
                return u_mentioned[0]

            prior_orders = _extract_recent_order_list_from_messages(
                dialogue_messages[:idx], owned_orders
            ) or owned_orders
            for pattern, ord_idx in _ORDINAL_PATTERNS:
                if pattern.search(u_text):
                    if 0 <= ord_idx < len(prior_orders):
                        return prior_orders[ord_idx]
                    if ord_idx < 0 and len(prior_orders) >= abs(ord_idx):
                        return prior_orders[ord_idx]
    return None


def resolve_after_sales_order_in_context(
    session: Session,
    current_user: User,
    order_ref: str,
    current_user_message: str,
    history_and_round_messages: list[dict[str, Any]],
    find_owned_order_fn: Any,
) -> tuple[Order | None, dict[str, Any] | None]:
    """结合数据库本人归属校验与会话短期记忆上下文，核实售后草稿的目标订单并在歧义时主动追问。"""
    target: Order | None = find_owned_order_fn(session, current_user, order_ref)
    if target is None:
        return None, {"error": "订单不存在或无权访问，请先与用户核实正确的本人订单号"}

    owned_orders = list(
        session.scalars(
            select(Order)
            .join(User, User.username == Order.username)
            .where(
                Order.username == current_user.username,
                User.tenant_id == current_user.tenant_id,
            )
            .limit(11)
        ).all()
    )
    # 情况 A：用户名下总共不超过 1 笔订单，不存在多笔歧义，直接放行
    if len(owned_orders) <= 1:
        return target, None

    raw_msg = (current_user_message or "").strip()
    msg_lower = raw_msg.casefold()

    # 情况 B：用户本轮原话直接指明了目标订单号或订单 ID
    if target.order.casefold() in msg_lower or target.id.casefold() in msg_lower:
        return target, None

    # 情况 C：用户本轮提到了唯一匹配的订单状态标签或唯一金额
    target_label = ORDER_STATUS_LABELS.get(target.status, "")
    if (
        target_label
        and target_label in raw_msg
        and sum(1 for o in owned_orders if ORDER_STATUS_LABELS.get(o.status, "") == target_label)
        == 1
    ):
        return target, None
    if (
        target.money
        and target.money in raw_msg
        and sum(1 for o in owned_orders if o.money == target.money) == 1
    ):
        return target, None

    # 情况 D：用户本轮使用了明确序号（如“第二笔订单申请售后”）且与展示顺序一致
    recent_displayed = (
        _extract_recent_order_list_from_messages(history_and_round_messages, owned_orders)
        or owned_orders
    )
    for pattern, ord_idx in _ORDINAL_PATTERNS:
        if pattern.search(raw_msg):
            matched_ord = None
            if 0 <= ord_idx < len(recent_displayed):
                matched_ord = recent_displayed[ord_idx]
            elif ord_idx < 0 and len(recent_displayed) >= abs(ord_idx):
                matched_ord = recent_displayed[ord_idx]
            if matched_ord is not None and matched_ord.id == target.id:
                return target, None

    # 情况 E：通过当前会话前序轮次的短期记忆推断出用户正在聚焦讨论该唯一订单（如第2轮问了第二笔状态、第3轮问多少钱、第4轮说给这笔申请售后）
    # 注意：排除本轮刚刚新追加的当前 user 消息本身，查看前序历史轮次是否已锁定唯一焦点
    prior_history = list(history_and_round_messages)
    # 剥离本轮刚发起的 prepare_after_sales_ticket assistant 调用与本轮 user 提问
    while prior_history and (
        prior_history[-1].get("role") == "system"
        or (prior_history[-1].get("role") == "assistant" and prior_history[-1].get("tool_calls"))
    ):
        prior_history.pop()
    if prior_history and prior_history[-1].get("role") == "user":
        prior_history.pop()

    focused_order = infer_focused_order_from_dialogue(prior_history, owned_orders)
    if focused_order is not None and focused_order.id == target.id:
        return target, None

    # 无法从本轮提问或短期上下文中唯一定位目标订单：拦截盲猜，要求模型主动列出候选单号向用户追问
    return None, {
        "requires_clarification": True,
        "error": (
            "当前用户名下存在多笔订单，且上下文无法唯一定位用户指代的是哪一笔订单，禁止盲目默认选择第一条。"
            "请向用户列出以下候选订单（订单号、状态、金额），主动追问确认需要为哪一笔订单申请售后。"
        ),
        "candidate_orders": [
            {
                "order_no": o.order,
                "amount": o.money,
                "status_label": ORDER_STATUS_LABELS.get(o.status, "未知状态"),
            }
            for o in recent_displayed[:10]
        ],
    }
