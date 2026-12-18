"""离线导出 FastAPI OpenAPI 契约 JSON，供前端 openapi-typescript 自动生成 TypeScript 类型。

【作用是什么】
不启动 Uvicorn 服务器、不连接真实数据库，也不触发 `lifespan` 建表或初始化大模型客户端，
直接在内存中调用 `create_app(...).openapi()` 导出当前后端全部路由和 Pydantic Schema 契约。

【类似的方法 / 替代方案】
1. 启动本地后端服务后执行 `curl http://127.0.0.1:8001/openapi.json`（依赖端口、环境变量和数据库，难以直接塞进 CI）；
2. 在前端使用 `orval` / `openapi-generator` 连请求函数一起生成（适合从零新建前端，但对已有 Axios/SSE 封装侵入较重）。

【为什么要用这个方法】
1. 离线内存导出 0.5 秒完成、零外部依赖，天然适合后续接入 GitHub Actions CI 校验前后端契约是否漂移；
2. 输出时启用 `sort_keys=True` 与 `ensure_ascii=False`，保证键顺序确定且中文描述可读，避免无意义的 Git diff 抖动。
"""

import json
import sys
from pathlib import Path

# 将 backend/ 加入 sys.path，确保从项目根目录或任意目录运行都能导入 app 包
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402

# 统一导出到前端类型目录，方便 openapi-typescript 直接读取并纳入版本对比
OUTPUT_PATH = BACKEND_DIR.parent / "frontend" / "src" / "types" / "openapi.json"


def main() -> None:
    """构建内存 FastAPI 实例并导出标准化 OpenAPI 3.1 JSON 契约文件。"""
    app = create_app(Settings(database_url="sqlite:///:memory:"))
    schema = app.openapi()
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(
        json.dumps(schema, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(f"已导出 OpenAPI 契约: {OUTPUT_PATH}（共 {len(schema.get('paths', {}))} 个接口路径）")


if __name__ == "__main__":
    main()
