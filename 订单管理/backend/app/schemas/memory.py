"""长期记忆、用户记忆设置、记忆管理工具调用与结构化会话摘要的 Pydantic v2 Schema 定义。

【设计原则】
1. 严格对齐项目真实业务枚举：
   - 订单状态仅允许 `pending_payment / paid / shipped / completed / cancelled`（对齐 `schemas/order.py`）；
   - 工单状态仅允许 `pending_review / approved / rejected`（对齐 `schemas/agent.py`）；
   - 排序与时间范围仅针对 `Order` 表真实存在的 `created_at` 与 `money` 字段。
2. 零信任身份隔离：所有入参 Schema 均开启 `extra="forbid"`，绝不接受客户端或大模型传入 `user_id`、`tenant_id`；
   归属身份一律由服务端登录上下文 `current_user` 决定。
3. 敏感隐私硬拦截：在 Schema 与服务层双重校验，拒绝包含密码、验证码、身份证、银行卡、Token、API Key 等敏感数据的内容。
"""

import re
from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

# =============================================================================
# 1. 受控记忆分类、业务键与合法枚举常量
# =============================================================================

MemoryType = Literal[
    "order_query_preference",
    "ticket_query_preference",
    "response_style",
    "display_format",
    "sort_preference",
    "common_filter",
]

MemoryKey = Literal[
    "order_default_status",
    "ticket_default_status",
    "response_style",
    "display_format",
    "order_sort",
    "order_time_range",
]

MemorySource = Literal["user_message", "manual"]

OrderStatusCode = Literal["pending_payment", "paid", "shipped", "completed", "cancelled"]
TicketStatusCode = Literal["pending_review", "approved", "rejected"]
ResponseStyleCode = Literal["concise", "detailed"]
DisplayFormatCode = Literal["list", "table"]
OrderSortCode = Literal["created_at_desc", "created_at_asc", "amount_desc", "amount_asc"]

MEMORY_TYPE_LABELS: dict[str, str] = {
    "order_query_preference": "订单查询偏好",
    "ticket_query_preference": "工单查询偏好",
    "response_style": "回复风格",
    "display_format": "展示方式",
    "sort_preference": "排序偏好",
    "common_filter": "常用查询条件",
}

MEMORY_SOURCE_LABELS: dict[str, str] = {
    "user_message": "对话自动提取",
    "manual": "手动设置",
}

# 每个 memory_key 与其归属 memory_type 的严格一对一映射表，防止类型与键错配
MEMORY_KEY_TO_TYPE: dict[str, MemoryType] = {
    "order_default_status": "order_query_preference",
    "ticket_default_status": "ticket_query_preference",
    "response_style": "response_style",
    "display_format": "display_format",
    "order_sort": "sort_preference",
    "order_time_range": "common_filter",
}

ORDER_STATUS_TEXT: dict[str, str] = {
    "pending_payment": "待付款",
    "paid": "待发货",
    "shipped": "已发货",
    "completed": "已完成",
    "cancelled": "已取消",
}

TICKET_STATUS_TEXT: dict[str, str] = {
    "pending_review": "待审批",
    "approved": "已通过",
    "rejected": "已驳回",
}

RESPONSE_STYLE_TEXT: dict[str, str] = {
    "concise": "尽量简洁地回答问题，减少多余解释",
    "detailed": "提供详细、完整的解释说明与步骤指引",
}

DISPLAY_FORMAT_TEXT: dict[str, str] = {
    "list": "多条记录优先使用条目列表展示",
    "table": "多条记录优先使用 Markdown 表格展示",
}

ORDER_SORT_TEXT: dict[str, str] = {
    "created_at_desc": "最新订单优先（按创建时间倒序）",
    "created_at_asc": "最早订单优先（按创建时间正序）",
    "amount_desc": "高金额订单优先（按金额从高到低）",
    "amount_asc": "低金额订单优先（按金额从低到高）",
}

ALLOWED_TIME_RANGE_DAYS = {7, 30, 90}

# 敏感隐私信息检测正则（拦截密码、Token、API Key、身份证号、银行卡号等进入长期记忆）
_SENSITIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:密码|口令|验证码|cvv|pin码|私钥|api[\s_-]*key|access[\s_-]*token|secret)", re.I),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{12,}\b", re.I),
    # 18位身份证号
    re.compile(r"\b[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx]\b"),
    # 13~19位银行卡号
    re.compile(r"\b\d{13,19}\b"),
)


def contains_sensitive_info(text: str) -> bool:
    """检测输入文本中是否包含密码、密钥、Token、身份证或银行卡等敏感信息。"""
    if not text:
        return False
    return any(pattern.search(text) is not None for pattern in _SENSITIVE_PATTERNS)


def validate_and_normalize_memory_payload(
    memory_key: str,
    memory_value: dict[str, Any],
    memory_type: str | None = None,
) -> tuple[MemoryType, MemoryKey, dict[str, Any]]:
    """严格校验并归一化 `(memory_type, memory_key, memory_value)` 三元组。

    - 确保 `memory_key` 在受控白名单内，且 `memory_type` 与之严格匹配；
    - 确保 `memory_value` 只包含合法枚举值、无多余夹带字段、且不含任何敏感隐私信息；
    - 校验不通过一律抛出 `ValueError`。
    """
    if memory_key not in MEMORY_KEY_TO_TYPE:
        raise ValueError(f"不支持的记忆业务键: {memory_key}")
    expected_type = MEMORY_KEY_TO_TYPE[memory_key]
    if memory_type is not None and memory_type != expected_type:
        raise ValueError(f"记忆类型 {memory_type} 与记忆键 {memory_key} 不匹配（应为 {expected_type}）")
    if not isinstance(memory_value, dict):
        raise ValueError("memory_value 必须是结构化字典")

    raw_str = str(memory_value)
    if contains_sensitive_info(raw_str):
        raise ValueError("禁止在长期记忆中保存密码、密钥、身份证或银行卡等敏感信息")

    if memory_key == "order_default_status":
        status = memory_value.get("status")
        if set(memory_value.keys()) != {"status"} or status not in ORDER_STATUS_TEXT:
            raise ValueError("订单查询偏好的 status 仅支持 pending_payment/paid/shipped/completed/cancelled")
        return expected_type, "order_default_status", {"status": status}

    if memory_key == "ticket_default_status":
        status = memory_value.get("status")
        if set(memory_value.keys()) != {"status"} or status not in TICKET_STATUS_TEXT:
            raise ValueError("工单查询偏好的 status 仅支持 pending_review/approved/rejected")
        return expected_type, "ticket_default_status", {"status": status}

    if memory_key == "response_style":
        style = memory_value.get("style")
        if set(memory_value.keys()) != {"style"} or style not in RESPONSE_STYLE_TEXT:
            raise ValueError("回复风格偏好的 style 仅支持 concise 或 detailed")
        return expected_type, "response_style", {"style": style}

    if memory_key == "display_format":
        fmt = memory_value.get("format")
        if set(memory_value.keys()) != {"format"} or fmt not in DISPLAY_FORMAT_TEXT:
            raise ValueError("展示方式偏好的 format 仅支持 list 或 table")
        return expected_type, "display_format", {"format": fmt}

    if memory_key == "order_sort":
        sort_by = memory_value.get("sort_by")
        if set(memory_value.keys()) != {"sort_by"} or sort_by not in ORDER_SORT_TEXT:
            raise ValueError(
                "排序偏好的 sort_by 仅支持 created_at_desc/created_at_asc/amount_desc/amount_asc"
            )
        return expected_type, "order_sort", {"sort_by": sort_by}

    if memory_key == "order_time_range":
        days = memory_value.get("days")
        if (
            set(memory_value.keys()) != {"days"}
            or isinstance(days, bool)
            or not isinstance(days, int)
            or days not in ALLOWED_TIME_RANGE_DAYS
        ):
            raise ValueError("常用查询条件的 days 仅支持 7、30 或 90 天")
        return expected_type, "order_time_range", {"days": days}

    raise ValueError(f"未处理的记忆键: {memory_key}")


def format_memory_display(memory_key: str, memory_value: dict[str, Any]) -> str:
    """将结构化记忆键值对转换为面向前端展示和提示词注入的清晰中文描述。"""
    if memory_key == "order_default_status":
        label = ORDER_STATUS_TEXT.get(str(memory_value.get("status")), "指定状态")
        return f"默认查询{label}订单"
    if memory_key == "ticket_default_status":
        label = TICKET_STATUS_TEXT.get(str(memory_value.get("status")), "指定状态")
        return f"默认查询{label}工单"
    if memory_key == "response_style":
        return RESPONSE_STYLE_TEXT.get(str(memory_value.get("style")), "自定义回复风格")
    if memory_key == "display_format":
        return DISPLAY_FORMAT_TEXT.get(str(memory_value.get("format")), "自定义展示方式")
    if memory_key == "order_sort":
        return ORDER_SORT_TEXT.get(str(memory_value.get("sort_by")), "自定义订单排序")
    if memory_key == "order_time_range":
        days = memory_value.get("days", 7)
        return f"默认查询最近 {days} 天的订单"
    return str(memory_value)


# =============================================================================
# 2. REST API 请求与响应 Schema（供前端记忆管理中心与 OpenAPI 类型生成使用）
# =============================================================================


class UserMemoryItem(BaseModel):
    """单条长期记忆对外响应视图。"""

    model_config = ConfigDict(from_attributes=True)

    id: str
    memory_type: MemoryType
    memory_type_label: str
    memory_key: MemoryKey
    memory_value: dict[str, Any]
    display_text: str
    source: MemorySource
    source_label: str
    source_conversation_id: str | None = None
    version: int
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def restore_utc(cls, value: datetime) -> datetime:
        """为 SQLite 读取的无时区时间补回 UTC 标记。"""
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class MemoryOverviewResult(BaseModel):
    """记忆管理中心首页聚合响应（开关状态 + 已保存记忆列表）。"""

    memory_enabled: bool
    items: list[UserMemoryItem]


class MemorySettingInput(BaseModel):
    """更新用户长期记忆功能开启/关闭状态的入参。"""

    model_config = ConfigDict(extra="forbid")
    memory_enabled: bool


class MemorySettingResult(BaseModel):
    """用户长期记忆开关更新响应。"""

    memory_enabled: bool
    updated_at: datetime

    @field_validator("updated_at")
    @classmethod
    def restore_utc(cls, value: datetime) -> datetime:
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class MemoryCreateInput(BaseModel):
    """前端记忆管理中心新增（或按同业务键幂等保存）单条长期记忆的入参。"""

    model_config = ConfigDict(extra="forbid")

    memory_type: MemoryType | None = None
    memory_key: MemoryKey
    memory_value: dict[str, Any]

    @model_validator(mode="after")
    def check_payload(self) -> "MemoryCreateInput":
        m_type, m_key, norm_val = validate_and_normalize_memory_payload(
            self.memory_key, self.memory_value, self.memory_type
        )
        self.memory_type = m_type
        self.memory_key = m_key
        self.memory_value = norm_val
        return self


class MemoryUpdateInput(BaseModel):
    """前端记忆管理中心编辑已有长期记忆的入参（携带 version 乐观锁防并发覆盖）。"""

    model_config = ConfigDict(extra="forbid")

    memory_value: dict[str, Any]
    version: int = Field(ge=1, description="当前记忆版本号（乐观锁校验）")


class MemoryClearResult(BaseModel):
    """清空全部长期记忆的响应。"""

    deleted_count: int


# =============================================================================
# 3. 大模型 Function Calling 记忆管理工具入参 Schema
# =============================================================================


class SaveUserMemoryToolArgs(BaseModel):
    """保存用户长期偏好记忆的工具入参（仅在用户本轮明确要求记住长期习惯时调用）。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    memory_key: MemoryKey = Field(
        description=(
            "记忆业务键枚举：订单默认状态=order_default_status，工单默认状态=ticket_default_status，"
            "回复风格=response_style，展示方式=display_format，订单排序=order_sort，订单时间范围=order_time_range。"
        )
    )
    memory_value: dict[str, Any] = Field(
        description=(
            "与 memory_key 对应的结构化字典："
            "order_default_status -> {'status': 'pending_payment'|'paid'|'shipped'|'completed'|'cancelled'}；"
            "ticket_default_status -> {'status': 'pending_review'|'approved'|'rejected'}；"
            "response_style -> {'style': 'concise'|'detailed'}；"
            "display_format -> {'format': 'list'|'table'}；"
            "order_sort -> {'sort_by': 'created_at_desc'|'created_at_asc'|'amount_desc'|'amount_asc'}；"
            "order_time_range -> {'days': 7|30|90}。"
        )
    )


class SearchUserMemoriesToolArgs(BaseModel):
    """查询当前登录用户已保存的长期记忆列表的工具入参。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    memory_type: MemoryType | None = Field(
        default=None,
        description="可选记忆类型过滤；查询全部已记住的习惯时传 null。",
    )


class UpdateUserMemoryToolArgs(BaseModel):
    """更新用户已保存的某项长期偏好记忆的工具入参。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    memory_key: MemoryKey = Field(description="要修改的记忆业务键枚举。")
    memory_value: dict[str, Any] = Field(description="修改后的结构化记忆值字典。")


class DeleteUserMemoryToolArgs(BaseModel):
    """删除用户指定长期记忆或清空全部记忆的工具入参。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    memory_key: MemoryKey | None = Field(
        default=None,
        description="要删除的单条记忆业务键；仅当 delete_all=true 时可为 null。",
    )
    delete_all: bool = Field(
        default=False,
        description="是否清空当前用户的全部长期记忆（破坏性操作，需用户明确确认）。",
    )
    confirmed: bool = Field(
        default=False,
        description="当 delete_all=true 时，仅在用户已明确确认清空全部记忆后才可设为 true；首次请求清空时设为 false 先向用户确认。",
    )


# =============================================================================
# 4. 会话增量摘要结构化 Schema
# =============================================================================


class SummaryEntity(BaseModel):
    """会话摘要中保留的关键业务实体引用（如订单号、工单编号）。"""

    model_config = ConfigDict(extra="forbid")

    type: Literal["order", "ticket", "other"] = "order"
    reference: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class StructuredConversationSummary(BaseModel):
    """大模型或降级提取器生成的会话早期历史结构化摘要。"""

    model_config = ConfigDict(extra="forbid")

    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1200)]
    important_entities: list[SummaryEntity] = Field(default_factory=list, max_length=20)
    pending_questions: list[str] = Field(default_factory=list, max_length=10)
    user_constraints: list[str] = Field(default_factory=list, max_length=10)
