"""订单管理路由模块：提供当前登录用户的订单分页查询、创建与状态/金额更新接口。

【模块作用】
- 作为订单业务 CRUD 的 HTTP 入口，供前端订单管理页直接操作。
- 所有读写操作均通过 `Depends(get_current_user)` 绑定当前登录用户，并强制按 `current_user.username`
  隔离数据归属，防止跨账号越权查看或篡改他人订单。

【设计风格与替代方案说明】
- 本模块采用 RPC 风格路由（`POST /order/list`、`/create`、`/update`），
  替代方案是标准 RESTful 风格（`GET /orders`、`POST /orders`、`PATCH /orders/{id}`）。
- 为什么当前这样写：前端统一走 POST + JSON 请求体传参，免去 GET 查询参数编码与多种 HTTP 动词适配，
  在企业内部后台管理系统及教学演示项目中非常常见。
"""

from datetime import datetime
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select

from ...db import Database
from ...models.order import Order
from ...models.user import User
from ...schemas.base import ApiResponse
from ...schemas.order import OrderInput, OrderResult, OrderUpdateInput
from .auth import get_current_user

order_router = APIRouter(prefix="/order", tags=["订单列表"])


@order_router.post("/list", response_model=ApiResponse[OrderResult])
def orderlist(
    payload: OrderInput,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> ApiResponse[OrderResult]:
    """通过 Token 确定当前账号，再按可选的订单号和状态筛选、分页。

    【作用是什么】
    - 校验分页边界，组合“所属账号 + 可选订单号 + 可选订单状态”动态查询条件，
      先统计符合条件的总条数 `total`，再拉取当前页订单列表并返回标准分页结构。

    【类似的方法 / 替代方案】
    1. 分页方式：这里用 `OFFSET / LIMIT` 传统页码分页，支持前端任意跳页（第 1、2、5 页），代码直观；
       当数据量达百万级产生深分页慢查询时，替代方案是游标分页（Keyset Pagination，如 `WHERE id > last_id LIMIT N`）。
    2. 参数校验：也可直接用 Pydantic `Field(ge=1, le=100)` 在 Schema 层拦截；这里在函数体内显式校验并自定义中文报错，便于教学阅读。
    3. 统计总数：替代方案是窗口函数 `func.count().over()` 单次查询同时返回列表与总数，但空页时不易取总数；
       用 `query.subquery()` 子查询统计最稳妥，能确保 count 条件与列表筛选条件 100% 一致，不会因为漏改一处 where 导致分页总数错乱。
    """
    if payload.page < 1:
        raise HTTPException(status_code=422, detail="页码必须大于等于1")
    if not 1 <= payload.page_size <= 100:
        raise HTTPException(status_code=422, detail="每页数量必须在1-100之间")
    # 将 1-based 页码换算为 SQL OFFSET 偏移量。
    offset = (payload.page - 1) * payload.page_size
    order_no = payload.order.strip()
    status_no = payload.status.strip()
    # 强制以当前登录账号为基准构造查询，从源头杜绝越权读取他人订单。
    query = select(Order).filter_by(username=current_user.username)
    if order_no:
        query = query.filter_by(order=order_no)
    if status_no:
        query = query.filter_by(status=status_no)
    # 把之前的按账号，订单号，状态筛选的查询作为子查询，func.count()统计这份查询有多少条数据session.scalar()执行SQL，取出统计数字
    total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    # 必须指定确定性排序（Order.id.asc()），否则数据库不保证翻页顺序稳定，可能出现跨页重复或漏数据。
    orders = session.scalars(
        query.order_by(Order.id.asc()).offset(offset).limit(payload.page_size)
    ).all()
    # 显式拼装返回字段字典（白名单输出），避免把不需要暴露的 ORM 内部状态直接传给响应体。
    records = [
        {
            "id": order.id,
            "order": order.order,
            "username": order.username,
            "role": order.role,
            "money": order.money,
            "status": order.status,
        }
        for order in orders
    ]
    return ApiResponse[OrderResult](
        data=OrderResult(
            item=records,
            total=total,
            page=payload.page,
            page_size=payload.page_size,
        )
    )


@order_router.post("/create", response_model=ApiResponse[None])
def create_order(
    payload: OrderInput, session: Database, current_user: User = Depends(get_current_user)
) -> ApiResponse[None]:
    """创建新订单：校验必填字段与订单号唯一性后写入默认待支付订单。

    【作用是什么】
    - 为当前登录用户新增一条状态初始化为 `pending_payment`（待支付）的订单记录。
    - 账号 `username` 与角色 `role` 直接取自 `current_user`，不信任前端传入的身份信息。

    【类似的方法 / 替代方案】
    1. 重复订单号防护：这里是先 `SELECT` 检查再 `INSERT`（Check-Then-Act），在单人低并发学习环境下简单明了；
       高并发生产场景下需在数据库 `order` 字段加唯一索引，并捕获 `IntegrityError`（可对比 `services/tickets.py` 的幂等写入写法）。
    2. 事务提交：此处使用显式 `session.commit()`，替代方案是用 `with session.begin():`（但注意前面 `get_current_user` 已隐式开启事务，
       直接 `session.commit()` 刚好复用并提交该事务）。
    """
    sub_order = payload.order.strip()
    sub_money = payload.money.strip()
    if not sub_order:
        raise HTTPException(status_code=422, detail="订单号不能为空")
    if not sub_money:
        raise HTTPException(status_code=422, detail="订单金额不能为空")
    # 检查订单号是否已存在
    validate_order = session.scalar(select(Order).filter_by(order=sub_order))
    if validate_order:
        # 注意：此处按当前项目接口约定以 HTTP 200 返回业务提示（更标准的 RESTful 替代做法是使用 HTTP 409 Conflict）。
        raise HTTPException(status_code=200, detail="订单号已存在")
    # 订单不存在，就新创建订单
    new_order = Order(
        id=uuid4().hex,
        order=sub_order,
        role=current_user.role,
        money=sub_money,
        status="pending_payment",
        username=current_user.username,
        created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )
    session.add(new_order)
    session.commit()
    return ApiResponse(
        data=None,
        message=f"订单 {sub_order} 创建成功",
    )


@order_router.post("/update", response_model=ApiResponse[None])
def update_order(
    payload: OrderUpdateInput, session: Database, current_user: User = Depends(get_current_user)
) -> ApiResponse[None]:
    """更新订单金额与状态（仅允许操作当前登录用户自己的订单）。

    【作用是什么】
    - 根据订单主键 `id` 和当前登录账号定位订单，校验金额非空后更新 `money` 与 `status` 并提交事务。

    【类似的方法 / 替代方案】
    1. ORM 脏检查更新（本函数采用）：先查出 ORM 对象再修改属性，`session.commit()` 时 SQLAlchemy 自动生成 `UPDATE` SQL，
       可读性强且顺带完成了“记录是否存在 & 是否属于本人”的校验。
    2. 显式 `update(Order).where(...)` 语句更新：少一次 `SELECT` 往返，适合批量更新或配合乐观锁 `version` 做并发控制
       （可对比 `services/tickets.py` 中的工单审批更新）。
    """
    update_id = payload.id.strip()
    update_money = payload.money.strip()
    if not update_money:
        raise HTTPException(status_code=422, detail="订单金额不能为空")
    # 检查订单号是否存在：必须同时带上 username=current_user.username，防止恶意用户通过遍历 id 修改他人订单。
    existing_order = session.scalar(
        select(Order).filter_by(id=update_id, username=current_user.username)
    )
    if not existing_order:
        # 按当前项目约定返回提示；标准 RESTful 替代方案为抛出 HTTP 404 Not Found。
        raise HTTPException(status_code=200, detail="订单号不存在")
    # 直接修改受 SQLAlchemy Session 追踪的 ORM 实例属性，commit 时自动刷盘持久化。
    existing_order.money = update_money
    existing_order.status = payload.status
    session.commit()
    return ApiResponse(
        data=None,
        message=f"订单 {update_id} 更新成功",
    )
