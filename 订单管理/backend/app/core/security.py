"""第 3 课待办清单（密码安全与认证闭环）—— 回家后亲手完成：

【本课要实现的 3 个核心功能】
1. 密码加盐慢哈希存储：
   - 使用 PBKDF2-SHA256 + 随机盐（secrets.token_hex）加密密码，消灭数据库明文存储，防彩虹表与暴力破解。
2. 存量明文零停机平滑升级（Lazy Migration）：
   - 兼容老数据库里已有的明文密码；老账号首次登录成功时，在登录事务里顺手把数据库明文自动替换为哈希密文。
3. 服务端真登出（Token 吊销）：
   - 新增登出接口清空数据库里的 access_token，让已退出的旧令牌在服务端立刻失效。

【晚上动手步骤 CheckList】
- [ ] 第 1 步（本文件 `backend/app/core/security.py`）：
      1) 检查第 19 行 `stored.startswith(f"{_ALGORITHM}")`，建议在末尾补上 `$` 改为 `f"{_ALGORITHM}$"`，
         防止普通明文恰好以算法名开头造成误判；
      2) 检查常量名拼写（如 `_ITERATTIONS` 可整理为 `_ITERATIONS`）。

- [ ] 第 2 步（改造 `backend/app/api/routes/auth.py`）：
      1) 导入 `hash_password, verify_password`；
      2) 升级 `POST /auth/login`：
         - 用 `ok, needs_upgrade = verify_password(payload.password, user.password)` 替换原来的明文比对；
         - `not ok` 时抛出 `HTTPException(status_code=401, detail="账号或密码错误")`；
         - `ok` 且 `needs_upgrade` 为 `True` 时，执行 `user.password = hash_password(payload.password)` 自动升级旧明文；
      3) 新增 `POST /auth/logout` 接口（`response_model=ApiResponse[None]`）：
         - 注入 `session: Database` 和 `current_user: User = Depends(get_current_user)`；
         - 将 `current_user.access_token = None` 并 `session.commit()`，返回 `ApiResponse(data=None)`。

- [ ] 第 3 步（改造 `backend/app/main.py`）：
      - 在 `lifespan` 初始化默认演示账号 `customer` 和 `admin` 时，
        导入 `hash_password`，把两处 `password="123456"` 改为 `password=hash_password("123456")`。

- [ ] 第 4 步（新建单元测试 `backend/tests/test_auth_security.py` 并运行 pytest 验收）：
      1) 随机盐校验：同一密码连续两次 `hash_password("123456")` 密文不同，且 `verify_password` 均返回 `(True, False)`；
         顺便验证中文错误密码不会抛 TypeError；
      2) 平滑升级校验：插入一条旧明文账号，先输错密码确认 401 且库里未改，再输对登录成功后查库确认已自动变成 `pbkdf2_sha256$...`；
      3) 登出吊销校验：登录后调 `POST /api/auth/logout` 返回 200，再拿原 Token 调 `GET /api/auth/me` 返回 401；
      4) 顺手把 `backend/app/services/agent_stream.py` 订单降级文案的半角 `|` 改成全角 `｜`，跑通全量 `pytest` 全绿！
"""

import hashlib
import hmac
import secrets

# 算法标识与迭代次数常量（以后升级迭代次数也不会破坏旧密文校验，因为次数存在密文里）
_ALGORITHM = "pbkdf2_sha256"
_ITERATTIONS = 200_000


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), _ITERATTIONS
    ).hex()
    return f"{_ALGORITHM}${_ITERATTIONS}${salt}${digest}"


def verify_password(password: str, stored: str) -> tuple[bool, bool]:
    if stored.startswith(f"{_ALGORITHM}"):
        try:
            _, iter_str, salt, expected_digest = stored.split("$")
            iterations = int(iter_str)
        except ValueError:
            return False, False
        actual_digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations
        ).hex()
        # 为什么用hmac.compare-digest而不是 ==
        # 普通 == 遇到第一个不同字符就提前返回，攻击者可通过微秒级耗时差猜数据（时序攻击）
        # compare_digest固定比较全部字节，耗时恒定
        matched = hmac.compare_digest(actual_digest, expected_digest)
        return matched, False
    matched = hmac.compare_digest(password.encode("utf-8"), stored.encode("utf-8"))
    return matched, matched
