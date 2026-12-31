"""活跃流式问答运行控制通道（Run Control Channel）。

【核心职责】
1. 解决“模型思考期间尚未返回首个 Token，或流式 chunk 长时间阻塞时也能立即响应用户暂停/停止请求”的技术难点：
   - 为每一次活跃的流式问答或继续回答轮次（按 `(conversation_id, request_id)` 唯一标识）注册内存控制器 `ActiveRunController`；
   - 提供 `await_with_control(coro, controller)` 协程竞速器：通过 `asyncio.wait(..., return_when=FIRST_COMPLETED)`
     同时监听上游模型协程与控制信号事件 `signal_event`。一旦 `/api/agent/answer/pause` 或 `/stop` 置位信号，
     0ms 立即唤醒并主动 `cancel()` 上游任务、释放连接，绝不傻等下一个 Token 或无限占用连接。
2. 严格归属与轮次校验：
   - 控制信号投递前必须核验 `tenant_id`、`user_id`、`conversation_id` 与 `request_id` 四元组完全匹配，
     杜绝跨用户或旧轮次迟到请求误打断新轮次。
"""

import asyncio
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any, Literal


class RunControlInterrupted(Exception):
    """当正在等待的上游协程（如首字思考或慢速 chunk 读取）被用户主动暂停或停止信号打断时抛出。"""

    def __init__(self, action: Literal["pause", "stop"]) -> None:
        super().__init__(f"run interrupted by user {action}")
        self.action = action


@dataclass
class ActiveRunController:
    """单次活跃流式问答轮次的内存控制句柄。"""

    tenant_id: str
    user_id: str
    conversation_id: str
    request_id: str
    lock_id: str
    pause_version: int = 1
    mode: Literal["running", "pausing", "stopping"] = "running"
    signal_event: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def pause_requested(self) -> bool:
        return self.mode == "pausing"

    @property
    def stop_requested(self) -> bool:
        return self.mode == "stopping"

    def request_pause(self) -> bool:
        """请求安全暂停：若已在停止中则停止优先；否则置为 pausing 并唤醒等待协程。"""
        if self.mode == "stopping":
            return False
        self.mode = "pausing"
        self.signal_event.set()
        return True

    def request_stop(self) -> None:
        """请求立即停止本轮回答（优先级高于暂停）。"""
        self.mode = "stopping"
        self.signal_event.set()


# 进程内活跃流注册表：(conversation_id, request_id) -> ActiveRunController
_ACTIVE_CONTROLLERS: dict[tuple[str, str], ActiveRunController] = {}


def register_run_controller(
    *,
    tenant_id: str,
    user_id: str,
    conversation_id: str,
    request_id: str,
    lock_id: str,
    pause_version: int = 1,
) -> ActiveRunController:
    """在流式生成启动时注册本轮控制器。"""
    ctrl = ActiveRunController(
        tenant_id=tenant_id,
        user_id=user_id,
        conversation_id=conversation_id,
        request_id=request_id,
        lock_id=lock_id,
        pause_version=pause_version,
    )
    _ACTIVE_CONTROLLERS[(conversation_id, request_id)] = ctrl
    return ctrl


def get_owned_run_controller(
    *,
    tenant_id: str,
    user_id: str,
    conversation_id: str,
    request_id: str,
) -> ActiveRunController | None:
    """按租户、用户、会话与请求编号四重匹配查找当前活跃控制器。"""
    ctrl = _ACTIVE_CONTROLLERS.get((conversation_id, request_id))
    if ctrl is None:
        return None
    if ctrl.tenant_id != tenant_id or ctrl.user_id != user_id:
        return None
    return ctrl


def unregister_run_controller(ctrl: ActiveRunController | None) -> None:
    """在流退出 finally 阶段安全注销本人控制器（仅当注册表仍指向同一实例时移除）。"""
    if ctrl is None:
        return
    key = (ctrl.conversation_id, ctrl.request_id)
    if _ACTIVE_CONTROLLERS.get(key) is ctrl:
        _ACTIVE_CONTROLLERS.pop(key, None)


async def await_with_control(
    coro: Coroutine[Any, Any, Any],
    controller: ActiveRunController | None,
) -> Any:
    """在监听用户暂停/停止控制信号的同时等待异步操作（如创建模型流或拉取下一个 chunk）。

    一旦控制信号触发，立即取消挂起中的上游任务并等待其清理退出，随后抛出 `RunControlInterrupted`。
    """
    if controller is None:
        return await coro
    if controller.stop_requested:
        coro.close()
        raise RunControlInterrupted("stop")
    if controller.pause_requested:
        coro.close()
        raise RunControlInterrupted("pause")

    work_task = asyncio.create_task(coro)
    sig_task = asyncio.create_task(controller.signal_event.wait())
    try:
        done, _pending = await asyncio.wait(
            {work_task, sig_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if work_task in done:
            return work_task.result()

        # 控制信号先触发：主动取消阻塞中的上游请求任务并等待其收尾释放底层 socket
        work_task.cancel()
        try:
            await work_task
        except (asyncio.CancelledError, Exception):
            pass
        action: Literal["pause", "stop"] = (
            "stop" if controller.stop_requested else "pause"
        )
        raise RunControlInterrupted(action)
    finally:
        if not sig_task.done():
            sig_task.cancel()
            try:
                await sig_task
            except asyncio.CancelledError:
                pass
        if not work_task.done():
            work_task.cancel()
            try:
                await work_task
            except (asyncio.CancelledError, Exception):
                pass
