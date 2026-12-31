"""流式问答失败诊断。仅记录阶段、关联标识和安全的错误摘要。"""

import json
import logging
import traceback
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from pydantic import ValidationError

from ..core.config import BACKEND_DIR

logger = logging.getLogger(__name__)
if not logger.handlers:
    logger.addHandler(RotatingFileHandler(
        BACKEND_DIR / "agent-errors.log", maxBytes=5 * 1024 * 1024,
        backupCount=3, encoding="utf-8", delay=True,
    ))


class AgentTrace:
    """每个流单独持有，避免并发请求共享阶段或模型信息。"""

    def __init__(self, request, turn, stage: str):
        self.stage = stage
        self.reported = False
        self.fields = {
            "http_request_id": getattr(getattr(request, "state", None), "request_id", None),
            "request_id": getattr(turn, "request_id", None),
            "conversation_id": getattr(turn, "conversation_id", None),
            "draft_id": getattr(turn, "draft_id", None),
        }

    def report(self, event: str, exc: BaseException | None = None) -> None:
        self.reported = True
        record = dict(self.fields, time=datetime.now(timezone.utc).isoformat(),
                      stage=self.stage, event=event)
        if exc is not None:
            record["error_type"] = type(exc).__name__
            if self.stage == "answer_finish":
                finish = record.get("finish_reason")
                if finish != "stop":
                    record["detail"] = {
                        "length": "模型输出达到长度限制",
                        "content_filter": "模型返回内容过滤标记",
                        None: "未收到模型结束标记",
                    }.get(finish, "模型未正常结束正文")
                elif not record.get("raw_chars"):
                    record["detail"] = "模型返回空内容"
            # 不直接打印异常字符串：可能含原始输入、SQL 参数或供应商响应。
            record["stack"] = [
                f"{Path(f.filename).name}:{f.lineno}:{f.name}"
                for f in traceback.extract_tb(exc.__traceback__)
            ]
            if isinstance(exc, ValidationError):
                record["validation"] = [
                    {"type": e["type"], "field": e["loc"][0] if e["loc"] and
                     e["loc"][0] in ("route", "order_id", "message", "ticket") else None}
                    for e in exc.errors(include_input=False, include_context=False)[:5]
                ]
            elif isinstance(exc, (ValueError, PermissionError, RuntimeError)) and str(exc) in {
                "模型未返回有效答案", "未经核实的订单", "模型输出不允许包含工单数据",
                "工具参数未完整返回", "模型同时输出了答案与工具调用", "回答过长",
                "回答元信息过长", "回答正文过长", "问答模型未在限定轮次内完成回答",
                "订单不存在或无权访问", "断点恢复未生成有效的最终结果",
                "恢复指令与已持久化的业务决策记录不一致", "找不到待恢复的售后决策记录",
                "会话锁已失效，无法保存待确认售后草稿", "会话锁已变更，放弃过期的结果写入",
                "缺少有效的待确认售后草稿", "无效的断点恢复指令",
                "恢复指令与当前挂起草稿不匹配", "不支持的确认动作",
                "当前输入或上下文超出模型处理容量上限，请精简问题或新建对话后分步提问",
                "长期记忆读取失败", "记忆提取格式错误", "记忆数据库写入失败",
                "摘要生成失败", "上下文超出预算", "模型返回空摘要", "记忆归属校验失败",
                "回答暂停快照已丢失或不可恢复", "无法继续已停止或已完成的回答",
                "会话锁已失效，无法保存回答暂停快照", "用户主动暂停回答", "用户主动停止回答",
            }:
                record["reason"] = str(exc)
            if getattr(exc, "status_code", None):
                record["upstream_status"] = exc.status_code
            cause = exc.__cause__ or exc.__context__
            if cause:
                record["cause_type"] = type(cause).__name__
        logger.log(logging.ERROR if exc else logging.WARNING,
                   "%s", json.dumps(record, ensure_ascii=False))


def report_control_diagnostic(
    *,
    stage: str,
    event: str,
    conversation_id: str | None = None,
    request_id: str | None = None,
    reason: str | None = None,
) -> None:
    """记录暂停/继续/停止控制通道与快照对账的脱敏诊断事件（不含任何用户提问或回答正文）。"""
    record: dict = {
        "time": datetime.now(timezone.utc).isoformat(),
        "stage": stage,
        "event": event,
        "conversation_id": conversation_id,
        "request_id": request_id,
    }
    if reason:
        record["reason"] = reason
    logger.warning("%s", json.dumps(record, ensure_ascii=False))
