"""订单核心业务数据模型（映射表 `orders`）。

【作用是什么】
定义系统核心的订单持久化结构，记录订单主键、订单号、归属角色/账号、订单金额、流转状态与创建时间，
同时被订单增删改查接口、智能体查单工具以及工单外键 `tickets.order_id` 引用。

【类似的方法 / 替代方案】
1. 金融级金额存储：使用 `Numeric(10, 2)`（`Decimal`）或以“分”为单位的整型 `Integer` 存金额，
   用 `DateTime(timezone=True)` 存创建时间，并用 `ForeignKey("users.id")` 关联用户；
2. SQLAlchemy 1.x 旧写法：`id = Column(String, primary_key=True)`。

【为什么要用这个方法】
采用 SQLAlchemy 2.0 的 `Mapped[str]` + `mapped_column()` 精简建模：
- 订单号 `order` 使用字符串可完整保留前导零（如 `"00123"`）与字母前缀（如 `"NO-001"`）；
- `money` 与 `created_at` 以字符串存储简化了初期教学阶段的表单读写与展示转换（相比 `float` 至少不会引入二进制浮点精度丢位问题）；
- 为高频过滤列 `username` 建立索引（`index=True`），显著加速按客户账号查询自己订单的列表检索。
"""

from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base


class Order(Base):
    """订单实体 ORM 模型（映射表 `orders`）。

    【字段说明】
    - `id`：订单全局唯一主键（供路由更新及工单 `order_id` 外键关联）；
    - `order`：面向用户展示与查询的业务订单号；
    - `role`：下单/记录关联的角色标识；
    - `money`：订单金额文本（避免使用二进制 `float` 产生 `0.1 + 0.2 = 0.30000000000000004` 误差）；
    - `status`：订单流转状态（如待付款、待发货、已发货、已完成、已取消）；
    - `username`：归属用户名（已建索引，用于客户视角的数据权限隔离与快速查单）；
    - `created_at`：订单创建时间字符串。
    """

    __tablename__ = "orders"
    id: Mapped[str] = mapped_column(primary_key=True)
    order: Mapped[str] = mapped_column(String(16))
    role: Mapped[str] = mapped_column(String(32))
    money: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column()
    # 高频按登录用户过滤订单，建立普通索引避免全表扫描
    username: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[str] = mapped_column(String(32))
