from sqlalchemy import JSON
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base


class Agent(Base):
    __tablename__ = "agents"
    message: Mapped[str] = mapped_column(primary_key=True)
    history: Mapped[list[str | None]] = mapped_column(
        JSON,
    )
