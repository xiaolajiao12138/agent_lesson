"""真实 OpenAI 兼容客户端工厂模块：封装异步/同步 SDK 初始化，仅创建客户端，不替你实现问答接口。

知识对应：SDK 初始化、配置依赖、异步资源清理。
客户端不会伪造模型回答，也不会在启动时自动调用收费接口。

【作用是什么】
基于统一配置 `Settings` 构建指向阿里云百炼（DashScope OpenAI 兼容端点）或任意 OpenAI 兼容服务的
`AsyncOpenAI` / `OpenAI` 客户端实例，并集中管理超时与重试参数。

【类似的方法 / 替代方案】
1. 使用 `httpx.AsyncClient` / `requests` 手写 HTTP POST 请求与 SSE 流式分片解析；
2. 使用阿里云专属 `dashscope` SDK；
3. 使用 LangChain / LlamaIndex / LiteLLM 等上层大模型编排框架。

【为什么要用这个方法】
1. OpenAI 协议已是事实行业标准，使用官方 `openai` SDK 既能原生对接通义千问（DashScope 兼容模式），
   未来切换到 DeepSeek、OpenAI、vLLM 或 Ollama 时也只需改配置，无需重写业务代码；
2. 相比手写 `httpx`，官方 SDK 内置了流式响应解析、工具调用结构化对象、重试与连接池管理，更稳健也更易学习。
"""
from openai import AsyncOpenAI, OpenAI

from .config import Settings


def _client_options(settings: Settings) -> dict:
    """内部辅助函数：校验大模型配置并生成同步/异步客户端共享的初始化参数字典。

    【作用是什么】
    统一把 `api_key`、`base_url`、`timeout` 与 `max_retries=1` 收口在一处，
    并在缺少必要环境变量时抛出明确的 `RuntimeError`。

    【类似的方法 / 替代方案】
    - 在 `create_async_openai_client` 和 `create_openai_client` 里各写一遍校验与参数拼装；
    - 不传 `api_key`，依赖 `openai` SDK 隐式读取系统环境变量 `OPENAI_API_KEY`。

    【为什么要用这个方法】
    1. 避免两套工厂参数漂移，同时本项目使用的是 `DASHSCOPE_API_KEY` 而非 `OPENAI_API_KEY`，
       必须显式从 `Settings` 注入；
    2. 显式设置 `max_retries=1`（SDK 默认为 2），在大模型偶发抖动时允许自动重试一次，
       同时防止连续多次重试导致前端 SSE 请求长时间挂起或重复计费风险增大。
    """
    if not settings.model_configured:
        raise RuntimeError("请配置 DASHSCOPE_API_KEY 和 QWEN_MODEL")
    return dict(api_key=settings.openai_api_key, base_url=settings.openai_base_url,
                timeout=settings.model_timeout, max_retries=1)


def create_async_openai_client(settings: Settings) -> AsyncOpenAI:
    """创建异步 OpenAI 兼容客户端（供 FastAPI `async def` 路由与 SSE 流式问答使用）。

    【作用是什么】
    返回基于 `httpx.AsyncClient` 的异步客户端：调用模型时需要 `await`，
    应用关闭时在 `lifespan` 中调用 `await client.close()` 释放底层连接池。

    【类似的方法 / 替代方案】
    - 在 `async def` 路由里直接用同步 `OpenAI` 客户端；
    - 每次请求临时 `async with AsyncOpenAI(...)` 新建并销毁客户端。

    【为什么要用这个方法】
    1. 大模型对话与流式输出耗时通常在数秒到数十秒，使用 `AsyncOpenAI` 可以在等待网络 I/O 时让出事件循环，
       不会阻塞同一进程里的其他并发 HTTP 请求；
    2. 在应用级复用同一个客户端实例，能够复用 TCP/TLS 长连接，显著降低首字延迟（TTFT）。
    """
    return AsyncOpenAI(**_client_options(settings))


def create_openai_client(settings: Settings) -> OpenAI:
    """创建同步 OpenAI 兼容客户端（供命令行脚本、一次性批量任务或同步单测使用）。

    【作用是什么】
    返回阻塞式 `OpenAI` 客户端；注意不要在 `async def` 接口中直接执行同步网络请求，否则会卡死整个事件循环。

    【类似的方法 / 替代方案】
    - 脚本中也使用 `AsyncOpenAI` 并包一层 `asyncio.run(...)`。

    【为什么要用这个方法】
    编写离线数据处理、Embedding 批量导入或快速验证脚本时，同步客户端无需引入事件循环样板代码，
    写法更直接，且与异步版本共享 `_client_options` 保持配置完全一致。
    """
    return OpenAI(**_client_options(settings))
