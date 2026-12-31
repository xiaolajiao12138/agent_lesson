"""用户长期偏好自动提取与本轮明确指令覆盖仲裁器。

【安全与业务边界（严格遵守 10 条提取铁律）】
1. 唯一输入源原则：本模块所有提取函数仅接收用户在聊天框输入的原始 `user_message`，
   严禁传入工具返回 JSON、知识库 RAG 切片或大模型生成文本，从架构根源阻断间接提示词注入（Indirect Prompt Injection）。
2. 明确长期授权门控：只有当用户显式表达“记住 / 以后默认 / 今后都 / 平时只关注 / 把...习惯改成”等长期意图时才提取；
   单次普通查询（如“查询待付款订单”）绝不自动推断为长期偏好。
3. 临时指令优先且不污染记忆：包含“这次 / 本轮 / 今天先 / 临时 / 暂时”的提问，作为本轮高优先级覆盖指令生效，
   绝不写入或覆盖原有长期记忆。
4. 敏感隐私零容忍：检测到密码、验证码、Token、API Key、身份证号、银行卡号等敏感数据时直接拒绝保存。
"""

import re
from dataclasses import dataclass
from typing import Any

from ..schemas.memory import contains_sensitive_info, validate_and_normalize_memory_payload

# 临时性/单次覆盖词：命中且无“把长期习惯改为”语义时，绝不落库为长期记忆
_TEMPORARY_CUE_RE = re.compile(
    r"(?:这一次|这次|本轮|本次|今天先|临时|暂时先?|先帮我查一[下次]|仅这[一]?次)"
)

# 长期记忆明确授权词：用户希望系统跨会话记住/设成默认习惯
_LONG_TERM_SAVE_CUE_RE = re.compile(
    r"(?:请?记住|帮我记一下|记下来|以后(?:我)?(?:查询|查|看|回答|回复|展示|默认)|"
    r"今后(?:都|默认)?|默认只?(?:给我|帮我)?(?:展示|显示|查询|查)|"
    r"平时只关注|把(?:我)?(?:之前|默认|原有)?.*?(?:习惯|偏好).*?(?:改[成|为]|换成|调整为)|"
    r"记住这个(?:习惯|偏好))"
)

# 删除/遗忘/查看记忆意图词：此类语句应交由查询或删除工具执行，不应误走“新增偏好”提取
_DELETE_OR_QUERY_MEMORY_CUE_RE = re.compile(
    r"(?:忘记|忘掉|删掉|删除|清除|清空|取消之前|移除).*?(?:记忆|习惯|偏好|默认)|"
    r"(?:记住了?(?:我)?(?:的)?哪些|有哪些(?:长期)?(?:记忆|习惯|偏好)|查看(?:我的)?记忆)"
)

# 全量覆盖词：本轮明确要求突破历史默认状态过滤，查看全部记录
_ORDER_ALL_OVERRIDE_RE = re.compile(
    r"(?:全部订单|所有(?:的)?订单|全量订单|包括已完成|包括已?取消|不限状态|所有状态)"
)
_TICKET_ALL_OVERRIDE_RE = re.compile(
    r"(?:全部工单|所有(?:的)?工单|全量工单|所有状态的?工单|不限状态)"
)

# 用户对“清空全部记忆”破坏性操作的明确确认话术
_CONFIRM_CLEAR_ALL_RE = re.compile(
    r"(?:确认|确定|是的?|同意|可以).*?(?:清空|删除|清除).*?(?:全部|所有).*?(?:记忆|习惯|偏好)|"
    r"^(?:确认清空|确定清空|确认删除全部记忆|确认清空全部记忆)[。！!]*$"
)

_ORDER_STATUS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:待付款|未付款|未支付)"), "pending_payment"),
    (re.compile(r"(?:待发货|已付款未发货)"), "paid"),
    (re.compile(r"(?:已发货|运输中|配送中)"), "shipped"),
    (re.compile(r"(?:已完成|已签收)"), "completed"),
    (re.compile(r"(?:已取消|取消的订单)"), "cancelled"),
)

_TICKET_STATUS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:待审批|待审核|审核中)"), "pending_review"),
    (re.compile(r"(?:已通过|审核通过|审批通过)"), "approved"),
    (re.compile(r"(?:已驳回|被驳回|已拒绝|审批拒绝)"), "rejected"),
)


@dataclass(frozen=True, slots=True)
class TurnDirectiveAnalysis:
    """单轮用户原始提问的意图与覆盖规则解析结果。"""

    is_temporary: bool
    has_long_term_save_intent: bool
    is_memory_delete_or_inspect: bool
    has_sensitive_info: bool
    override_order_all: bool
    override_ticket_all: bool
    explicit_order_status: str | None
    explicit_ticket_status: str | None
    confirmed_clear_all: bool


def _match_single_status(
    text: str, patterns: tuple[tuple[re.Pattern[str], str], ...]
) -> str | None:
    """仅当文本中唯一提及某一种状态时返回该状态枚举；同时提及多种状态（如“包括已完成和已取消”）时返回 None。"""
    matched = [code for pattern, code in patterns if pattern.search(text)]
    unique = list(dict.fromkeys(matched))
    return unique[0] if len(unique) == 1 else None


def analyze_user_directives(
    user_message: str,
    recent_messages: list[dict[str, Any]] | None = None,
) -> TurnDirectiveAnalysis:
    """解析本轮用户明确指令，用于仲裁“本轮明确要求 vs 跨会话长期记忆”的优先级。"""
    text = (user_message or "").strip()
    is_temp = bool(_TEMPORARY_CUE_RE.search(text))
    is_del_or_inspect = bool(_DELETE_OR_QUERY_MEMORY_CUE_RE.search(text))
    raw_save_cue = bool(_LONG_TERM_SAVE_CUE_RE.search(text))
    has_sensitive = contains_sensitive_info(text)

    # 若包含“这次/临时”则视为单次临时指令，禁止触发长期记忆保存
    has_save_intent = raw_save_cue and not is_temp and not is_del_or_inspect

    override_order_all = bool(_ORDER_ALL_OVERRIDE_RE.search(text))
    override_ticket_all = bool(_TICKET_ALL_OVERRIDE_RE.search(text))

    # 仅在非“设置/删除长期记忆”的普通查询语句中提取本轮显式单次状态过滤
    explicit_order_status: str | None = None
    explicit_ticket_status: str | None = None
    if not has_save_intent and not is_del_or_inspect:
        if "订单" in text and not override_order_all:
            explicit_order_status = _match_single_status(text, _ORDER_STATUS_PATTERNS)
        if "工单" in text and not override_ticket_all:
            explicit_ticket_status = _match_single_status(text, _TICKET_STATUS_PATTERNS)

    confirmed_clear = bool(_CONFIRM_CLEAR_ALL_RE.search(text))
    if not confirmed_clear and recent_messages and re.fullmatch(r"(?:确认|确定|是的|确认删除|确认清空)[。！!]*", text):
        # 检查上一条助手回复或工具结果是否正在等待“清空全部长期记忆”的二次确认
        for item in reversed(recent_messages[-4:]):
            content_str = str(item.get("content") or "")
            if "清空" in content_str and "记忆" in content_str and ("确认" in content_str or "requires_confirmation" in content_str):
                confirmed_clear = True
                break

    return TurnDirectiveAnalysis(
        is_temporary=is_temp,
        has_long_term_save_intent=has_save_intent,
        is_memory_delete_or_inspect=is_del_or_inspect,
        has_sensitive_info=has_sensitive,
        override_order_all=override_order_all,
        override_ticket_all=override_ticket_all,
        explicit_order_status=explicit_order_status,
        explicit_ticket_status=explicit_ticket_status,
        confirmed_clear_all=confirmed_clear,
    )


def extract_memories_from_user_message(user_message: str) -> list[dict[str, Any]]:
    """从单条真实用户输入中确定性提取结构化长期偏好列表。

    返回元素结构：
    `{"memory_type": ..., "memory_key": ..., "memory_value": {...}, "source": "user_message"}`
    若未明确授权长期记忆、属于临时指令、表达含糊或包含敏感隐私信息，安全返回空列表 `[]`。
    """
    text = (user_message or "").strip()
    if not text:
        return []

    directives = analyze_user_directives(text)
    if directives.has_sensitive_info or not directives.has_long_term_save_intent:
        return []

    candidates: list[tuple[str, dict[str, Any]]] = []

    # 1. 订单查询状态偏好（必须提到“订单”或明确为订单状态词，避免与工单混淆）
    if "工单" not in text or "订单" in text:
        order_status = _match_single_status(text, _ORDER_STATUS_PATTERNS)
        if order_status is not None and ("订单" in text or order_status in {"pending_payment", "paid", "shipped"}):
            candidates.append(("order_default_status", {"status": order_status}))

    # 2. 工单查询状态偏好
    if "工单" in text:
        ticket_status = _match_single_status(text, _TICKET_STATUS_PATTERNS)
        if ticket_status is not None:
            candidates.append(("ticket_default_status", {"status": ticket_status}))

    # 3. 回复风格偏好（简洁 vs 详细）
    concise_hit = bool(re.search(r"(?:简洁|简短|精简|言简意赅|不要解释太多|少说废话|直接给结论)", text))
    detailed_hit = bool(re.search(r"(?:详细|详尽|展开讲|细致一点|多解释)", text))
    if concise_hit and not detailed_hit:
        candidates.append(("response_style", {"style": "concise"}))
    elif detailed_hit and not concise_hit:
        candidates.append(("response_style", {"style": "detailed"}))

    # 4. 展示方式偏好（表格 vs 列表）
    table_hit = bool(re.search(r"(?:用?表格|按表格)", text))
    list_hit = bool(re.search(r"(?:用?列表|分点列表|条目列表)", text))
    if table_hit and not list_hit:
        candidates.append(("display_format", {"format": "table"}))
    elif list_hit and not table_hit:
        candidates.append(("display_format", {"format": "list"}))

    # 5. 排序偏好
    if re.search(r"(?:最新(?:的)?订单优先|按最新排序|按时间倒序|最近的排前面)", text):
        candidates.append(("order_sort", {"sort_by": "created_at_desc"}))
    elif re.search(r"(?:最早(?:的)?订单优先|按时间正序)", text):
        candidates.append(("order_sort", {"sort_by": "created_at_asc"}))
    elif re.search(r"(?:金额从高到低|大额订单优先|最贵的排前面)", text):
        candidates.append(("order_sort", {"sort_by": "amount_desc"}))
    elif re.search(r"(?:金额从低到高|小额订单优先)", text):
        candidates.append(("order_sort", {"sort_by": "amount_asc"}))

    # 6. 常用时间范围查询条件（最近 7 / 30 / 90 天）
    if re.search(r"(?:最近|近)\s*(?:七|7|一周)\s*天?(?:的)?订单", text):
        candidates.append(("order_time_range", {"days": 7}))
    elif re.search(r"(?:最近|近)\s*(?:三十|30|一个月)\s*天?(?:的)?订单", text):
        candidates.append(("order_time_range", {"days": 30}))
    elif re.search(r"(?:最近|近)\s*(?:九十|90|三个月)\s*天?(?:的)?订单", text):
        candidates.append(("order_time_range", {"days": 90}))

    extracted: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for key, val in candidates:
        if key in seen_keys:
            continue
        m_type, m_key, norm_val = validate_and_normalize_memory_payload(key, val)
        seen_keys.add(m_key)
        extracted.append(
            {
                "memory_type": m_type,
                "memory_key": m_key,
                "memory_value": norm_val,
                "source": "user_message",
            }
        )
    return extracted
