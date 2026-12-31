"""配置初始化模块：分层加载环境变量与 `.env` 文件，复用学习仓库的大模型配置，绝不把 API Key 传给浏览器。

知识对应：环境变量、dataclass、Path、字典覆盖、布尔值解析。
优先级由低到高：学习仓库 .env → 项目 .env → backend/.env → 当前进程环境变量。

【作用是什么】
定义不可变配置对象 `Settings`、严格的布尔值解析函数 `parse_bool()`，以及基于当前文件位置锚定的
目录常量 `BACKEND_DIR` / `PROJECT_DIR`，统一管理应用名、调试开关、数据库路径、大模型密钥/模型名与 CORS 白名单。

【类似的方法 / 替代方案】
1. `pydantic-settings`（`BaseSettings`）：FastAPI 社区最常见的自动环境变量映射方案。
2. `python-dotenv` 的 `load_dotenv()` 直接污染全局 `os.environ`，再用 `os.getenv()` 分散读取。
3. YAML / TOML / JSON 配置文件（如 `Dynaconf`、`Hydra`）。

【为什么要用这个方法】
1. 使用标准库 `dataclass(frozen=True, slots=True)` + `dotenv_values()` 手动分层合并，无需引入
   `pydantic-settings` 额外依赖，且“多级 `.env` 逐层覆盖 + 系统环境变量最高优先级”的规则一目了然；
2. 相比 `load_dotenv()` 直接修改进程 `os.environ`，用局部字典 `values` 读取合并完全无全局副作用，
   在并发测试或重复调用 `Settings.from_env()` 时更加干净可控。
"""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy.engine import make_url

# 基于当前文件绝对路径向上回溯定位目录（config.py → core → app → backend）：
# 【作用是什么】计算 `backend/` 与项目根目录的稳定绝对路径。
# 【类似的方法】使用 `os.getcwd()` 相对当前工作目录拼路径，或用 `os.path.dirname(os.path.abspath(__file__))`。
# 【为什么要用这个方法】`Path(__file__).resolve().parents[2]` 跨平台（Windows/Linux）且不依赖命令从哪个目录启动，
# 彻底避免切换终端目录后找不到 `.env` 或 SQLite 文件的问题。
BACKEND_DIR = Path(__file__).resolve().parents[2]
PROJECT_DIR = BACKEND_DIR.parent


def parse_bool(value: str) -> bool:
    """将环境变量中的字符串严格解析为布尔值（显式解析；不能用 `bool('False')`，因为非空字符串总为 True）。

    【作用是什么】
    去除首尾空白并做大小写折叠后，仅接受 `true/1/yes/on` 为 `True`、`false/0/no/off` 为 `False`，
    遇到拼写错误（如 `"flase"`）立刻抛出 `ValueError` 快速失败（Fail-Fast）。

    【类似的方法 / 替代方案】
    - `value.lower() == "true"`（会悄悄把拼写错误当成 False，掩盖配置失误）；
    - 标准库旧版 `distutils.util.strtobool`（Python 3.12 已移除）；
    - `pydantic-settings` 内置的类型转换。

    【为什么要用这个方法】
    白名单双向校验既避免了 `bool("false") == True` 的经典 Python 陷阱，又能在运维/学习者把配置拼错时
    在启动阶段直接给出中文错误提示，防止静默降级带来隐藏问题。
    """
    # casefold() 比 lower() 更彻底，是 Unicode 场景下做忽略大小写比较的推荐做法
    normalized = value.strip().casefold()
    if normalized in {"true", "1", "yes", "on"}:
        return True
    if normalized in {"false", "0", "no", "off"}:
        return False
    raise ValueError("布尔配置只能使用 true/false、1/0、yes/no、on/off")


@dataclass(frozen=True, slots=True)
class Settings:
    """后端全局不可变配置容器。

    【作用是什么】
    以强类型属性集中保存所有运行时配置。
    - `frozen=True`：实例化后禁止修改任何字段，确保配置在应用运行期间保持只读一致；
    - `slots=True`：禁用动态 `__dict__`，减少内存占用并防止误写不存在的属性名；
    - `openai_api_key` 设置 `repr=False`：避免打印 `Settings` 对象或写入日志时意外泄露密钥。

    【类似的方法 / 替代方案】
    - 普通 `dict` 字典存配置（缺少静态类型检查与 IDE 自动补全，键名易拼错）；
    - `pydantic_settings.BaseSettings`（功能更重，适合大型项目嵌套配置校验）；
    - `typing.NamedTuple`（同样不可变，但对 `repr=False` 等精细字段控制不如 `dataclass` 灵活）。

    【为什么要用这个方法】
    兼顾零额外依赖、不可变线程安全、字段脱敏与完整类型提示，非常适合在 `create_app(settings)` 中传递。
    """

    app_name: str = "订单管理 · 后端框架"
    debug: bool = False
    # 使用 as_posix() 转为正斜杠路径，确保在 Windows 下拼出的 SQLite URL 依然合法
    database_url: str = f"sqlite:///{(BACKEND_DIR / 'data/orders.db').as_posix()}"
    openai_api_key: str = field(default="", repr=False)
    openai_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    openai_model: str = "qwen-plus"
    model_timeout: float = 60.0
    embedding_model: str = "text-embedding-v3"
    # 使用不可变 tuple 而非 list，与 frozen=True 配合实现“深层只读”，防止外部调用 `.append()` 篡改白名单
    cors_origins: tuple[str, ...] = ("http://127.0.0.1:5174", "http://localhost:5174")
    jwt_secret: str = field(
        default="dev-only-order-management-jwt-secret-change-in-prod", repr=False
    )
    # 设置Access_token有效期，默认十五分钟
    access_token_ttl_seconds: int = 900
    # Refresh_Token有效期：默认七天用于无感续期
    refresh_token_ttl_seconds: int = 7 * 24 * 3600
    checkpoint_db_path: str = ""
    # ---- 第五阶段：长期记忆与上下文工程（Context Engineering）配置 ----
    # 单次模型请求允许的最大上下文 Token 总预算（含输入上下文 + 工具 Schema + 预留输出空间）
    context_max_tokens: int = 16000
    # 为模型回复与工具调用 JSON 预留的输出 Token 空间
    context_reserved_output_tokens: int = 2000
    # 触发早期历史对话自动增量摘要的上下文 Token 阈值
    context_summary_threshold: int = 10000
    # 触发压缩/摘要时，至少保留最近多少轮完整对话不参与摘要归档
    context_recent_turns: int = 6
    # 单次对话最多注入模型上下文的用户长期偏好记忆条数
    memory_max_items: int = 10
    # 全局长期记忆总开关（关闭后全局停止提取与注入长期记忆）
    memory_enabled: bool = True
    # 会话历史自动增量摘要总开关
    context_summary_enabled: bool = True

    @property
    def model_configured(self) -> bool:
        """检查大模型核心凭证与模型名是否配置齐全（只暴露布尔状态，不暴露密钥正文，也不会发起付费请求）。

        【作用是什么】
        供启动阶段 `lifespan()` 和状态检查接口判断当前环境是否具备调用真实大模型的条件。

        【类似的方法 / 替代方案】
        - 写成普通方法 `is_model_configured()`；
        - 在 `Settings.__post_init__` 中强校验未配置就直接报错终止启动。

        【为什么要用这个方法】
        作为 `@property` 衍生属性使用更自然，且允许在未配置 API Key 时依然正常启动订单、登录、工单等基础接口，
        仅在真正调用 AI 能力时再做提示或降级。
        """
        return bool(self.openai_api_key and self.openai_model)

    @property
    def resolved_checkpoint_path(self) -> str:
        if self.checkpoint_db_path.strip():
            raw = self.checkpoint_db_path.strip()
            if raw == ":memory:":
                return raw
            path = Path(raw)
            if not path.is_absolute():
                path = BACKEND_DIR / path
            path.parent.mkdir(parents=True, exist_ok=True)
            return str(path)
        url = make_url(self.database_url)
        if url.get_backend_name() == "sqlite":
            if not url.database or url.database == ":memory:":
                return ":memory:"
            db_path = Path(url.database)
            if not db_path.is_absolute():
                db_path = BACKEND_DIR / db_path
            db_path.parent.mkdir(parents=True, exist_ok=True)
            return str(db_path.with_name(f"{db_path.stem}.checkpoints.sqlite"))
        fallback = BACKEND_DIR / "data/agent_checkpoints.sqlite"
        fallback.parent.mkdir(parents=True, exist_ok=True)
        return str(fallback)

    @classmethod
    def from_env(cls) -> "Settings":
        """类方法工厂：按既定优先级从多级 `.env` 文件与系统环境变量组装 `Settings` 实例。

        【作用是什么】
        依次读取：1) 上级学习仓库 `.env` → 2) 当前项目 `.env` → 3) `backend/.env` → 4) 当前进程 `os.environ`，
        后者覆盖前者，再将字符串值解析为对应的布尔、浮点与元组字段后构造不可变 `Settings`。

        【类似的方法 / 替代方案】
        - 在 `__init__` 里直接读取 `os.environ`（会让单元测试构造自定义 `Settings(...)` 变得非常麻烦）；
        - 使用 `load_dotenv(override=True)` 依次写回系统环境变量（会污染当前进程环境）。

        【为什么要用这个方法】
        1. 把“数据模型定义”与“从环境变量加载”拆开，让测试代码可以直接 `Settings(database_url="sqlite:///:memory:")`；
        2. 支持三级 `.env` 逐层覆写，让学习者可以直接复用外层学习仓库里配好的 `DASHSCOPE_API_KEY`，
           又能在局部项目里按需覆盖个别配置，同时遵守“容器/命令行环境变量优先级最高”的 12-Factor 原则。
        """
        values: dict[str, str] = {}

        # 按“从外到内”顺序加载，内层文件覆盖外层文件；过滤掉值为 None 的空键定义
        for path in (PROJECT_DIR.parent / ".env", PROJECT_DIR / ".env", BACKEND_DIR / ".env"):
            if path.is_file():
                values.update(
                    {key: value for key, value in dotenv_values(path).items() if value is not None}
                )
        # 进程级真实环境变量具有最高优先级，便于 CI、Docker 或终端临时覆盖配置
        values.update(os.environ)
        # 构造一份默认实例作为兜底基线，避免默认值在类定义与 from_env 中重复硬编码导致不同步
        defaults = cls()
        return cls(
            app_name=values.get("ORDER_APP_NAME", defaults.app_name),
            debug=parse_bool(values.get("ORDER_DEBUG", "false")),
            database_url=values.get("ORDER_DATABASE_URL", defaults.database_url),
            openai_api_key=values.get("DASHSCOPE_API_KEY", ""),
            # 去掉 base_url 末尾多余斜杠，避免 SDK 拼接路径时出现双斜杠 //
            openai_base_url=values.get("DASHSCOPE_BASE_URL", defaults.openai_base_url).rstrip("/"),
            openai_model=values.get("QWEN_MODEL", defaults.openai_model),
            model_timeout=float(values.get("ORDER_MODEL_TIMEOUT", "60")),
            embedding_model=values.get("QWEN_EMBEDDING_MODEL", defaults.embedding_model),
            # 将逗号分隔的来源字符串清洗并转为不可变元组，忽略多余空白和空项
            cors_origins=tuple(
                origin.strip()
                for origin in values.get(
                    "ORDER_CORS_ORIGINS", ",".join(defaults.cors_origins)
                ).split(",")
                if origin.strip()
            ),
            jwt_secret=values.get("ORDER_JWT_SECRET", defaults.jwt_secret),
            access_token_ttl_seconds=int(
                values.get("ORDER_ACCESS_TOKEN_TTL_SECONDS", str(defaults.access_token_ttl_seconds))
            ),
            refresh_token_ttl_seconds=int(
                values.get(
                    "ORDER_REFRESH_TOKEN_TTL_SECONDS", str(defaults.refresh_token_ttl_seconds)
                )
            ),
            checkpoint_db_path=values.get("ORDER_CHECKPOINT_DB_PATH", defaults.checkpoint_db_path),
            context_max_tokens=int(
                values.get("ORDER_CONTEXT_MAX_TOKENS", str(defaults.context_max_tokens))
            ),
            context_reserved_output_tokens=int(
                values.get(
                    "ORDER_CONTEXT_RESERVED_OUTPUT_TOKENS",
                    str(defaults.context_reserved_output_tokens),
                )
            ),
            context_summary_threshold=int(
                values.get(
                    "ORDER_CONTEXT_SUMMARY_THRESHOLD",
                    str(defaults.context_summary_threshold),
                )
            ),
            context_recent_turns=int(
                values.get("ORDER_CONTEXT_RECENT_TURNS", str(defaults.context_recent_turns))
            ),
            memory_max_items=int(
                values.get("ORDER_MEMORY_MAX_ITEMS", str(defaults.memory_max_items))
            ),
            memory_enabled=parse_bool(
                values.get("ORDER_MEMORY_ENABLED", "true" if defaults.memory_enabled else "false")
            ),
            context_summary_enabled=parse_bool(
                values.get(
                    "ORDER_CONTEXT_SUMMARY_ENABLED",
                    "true" if defaults.context_summary_enabled else "false",
                )
            ),
        )
