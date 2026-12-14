"""AI 工具调用参数（DashorderArgs）的纯单元测试。

- **作用是什么**：
  专门验证大模型发起 `lookup_orders` 工具调用时，后端用于校验入参的 Pydantic 模型
  `DashorderArgs` 是否能正确处理可选字段、字符串清洗（去首尾空格、保留前导零）以及
  拒绝空串、超长字符串、错误类型和多余未声明字段（防止模型幻觉或注入越权字段如 `username`）。
- **类似的方法 / 替代方案**：
  1. 通过完整 HTTP 接口（`TestClient`）或调用工具执行层间接测试参数校验。
  2. 使用 Python 标准库 `unittest.TestCase` 配合 `subTest()` 编写多个断言。
  3. 使用属性测试库 `Hypothesis` 自动生成大量边界字符串进行模糊测试。
- **为什么要用这个方法**：
  模型入参校验属于纯内存、无 I/O 的逻辑。直接用 `pytest` 对 Pydantic 模型做单元测试，
  毫秒级即可跑完，不依赖数据库或 FastAPI 启动；搭配 `@pytest.mark.parametrize` 可以把
  各类非法入参集中列举成数据表，既简洁又能清晰看到每一种攻击/边界用例的独立执行结果。
"""

import pytest
from pydantic import ValidationError

from app.schemas.agent import DashorderArgs


def test_order_reference_is_optional_and_preserves_leading_zeroes():
    """验证订单号参数是可选的，且在去除首尾空白时保留前导零。

    - **作用是什么**：
      确认 `order_ref` 缺省或显式传 `None` 时均合法（表示查询当前用户的订单列表），
      并且传入带空格的前导零字符串（如 `"  000123  "`）时只做 `strip`，不会被误转成整数 `123`。
    - **类似的方法 / 替代方案**：
      拆分为三个独立测试函数，或使用 `@pytest.mark.parametrize` 逐一验证合法输入。
    - **为什么要用这个方法**：
      这三个正向断言极短且高度关联，放在同一个函数中可读性最高；保留前导零是订单号业务中
      极易踩坑的细节（一旦按数字解析就会查不到真实订单）。
    """
    assert DashorderArgs().order_ref is None
    assert DashorderArgs(order_ref=None).order_ref is None
    assert DashorderArgs(order_ref="  000123  ").order_ref == "000123"


# 使用 pytest 参数化一次性覆盖 7 类非法参数场景：
# 1. 空字符串与纯空格字符串（避免把无效空白当成查询条件）；
# 2. 超过最大长度（65 字符）的异常输入；
# 3. 错误数据类型（整数、列表而非字符串）；
# 4. 夹带未定义字段（如试图伪造 username 越权查他人订单，或误传对话 message）。
@pytest.mark.parametrize(
    "data",
    [
        {"order_ref": ""},
        {"order_ref": "   "},
        {"order_ref": "a" * 65},
        {"order_ref": 123},
        {"order_ref": ["NO-001"]},
        {"order_ref": None, "username": "other-user"},
        {"message": "帮我查询订单"},
    ],
)
def test_invalid_tool_arguments_are_rejected(data):
    """验证所有非法或包含越权多余字段的工具参数都会触发 Pydantic ValidationError。

    - **作用是什么**：
      确保模型输出畸形参数、超长字符串、错误类型或额外字段时，在进入数据库查询前就被
      严格模式（如 `extra="forbid"`）拦截，抛出 `ValidationError`。
    - **类似的方法 / 替代方案**：
      1. 写 7 个独立的 `test_xxx` 函数（代码冗长且重复）。
      2. 在单个函数里用 `for` 循环遍历 `data` 列表并 `with pytest.raises(...)`（一旦中途某条失败，
         后续用例不会继续运行，且报告中只显示 1 条测试）。
    - **为什么要用这个方法**：
      `@pytest.mark.parametrize` 会把每组 `data` 展开成独立的测试用例，失败时能精确指出是
      哪一组输入没被拦截，同时保持测试代码紧凑易维护。
    """
    with pytest.raises(ValidationError):
        DashorderArgs.model_validate(data)
