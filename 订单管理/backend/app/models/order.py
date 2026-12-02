from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[str] = mapped_column(primary_key=True)
    order: Mapped[str] = mapped_column(String(16))
    role: Mapped[str] = mapped_column(String(32))
    money: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column()
    username: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[str] = mapped_column(String(32))
