"""订单管理后端框架顶层包标识模块（业务接口由学习者自行实现）。

【作用是什么】
将 `backend/app` 目录声明为一个标准的 Python 常规包（Regular Package），使得
`uvicorn app.main:create_app --factory` 以及包内的相对导入（如 `from .core.config import Settings`）
能够被 Python 解释器稳定识别与解析。

【类似的方法 / 替代方案】
1. 隐式命名空间包（Implicit Namespace Package，PEP 420）：不放置 `__init__.py`，依靠解释器自动扫描目录。
2. 门面导出型 `__init__.py`：在此文件里集中 `from .main import create_app` 并定义 `__all__`，对外暴露统一入口。

【为什么要用这个方法】
1. 相比 PEP 420 隐式命名空间包，显式保留 `__init__.py` 能让 pytest、mypy、IDE 自动补全以及打包工具
   明确识别包边界，避免测试目录下同名模块引发导入歧义。
2. 相比门面导出型写法，保持精简不提前导入 `main` 或 `db`，可以避免“只导入 `app.core.config` 却意外触发
   数据库引擎或 FastAPI 应用加载”的导入副作用与循环依赖问题。
"""
