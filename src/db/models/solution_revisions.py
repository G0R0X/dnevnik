from datetime import datetime

from db.session import Base
from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, Text, func
from sqlalchemy.orm import Mapped, mapped_column


class SolutionRevision(Base):

    __tablename__ = "solution_revisions"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("homework_tasks.id", ondelete="CASCADE"), index=True)
    # Telegram id: правки личные, а users.id — UUID и в кнопке его нет.
    user_id: Mapped[int] = mapped_column(BigInteger)
    comment: Mapped[str] = mapped_column(Text)
    answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now())

    __table_args__ = (Index("ix_solution_revisions_user_task",
                            "user_id", "task_id", "created_at"),)
