import uuid
from datetime import datetime

from db.session import Base
from sqlalchemy import BigInteger, DateTime, ForeignKey, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from db.models.classes import Class
    from db.models.study_groups import StudyGroup

from db.models.associations import user_groups


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tg_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    # Класс выбирается один раз, группы — внутри него.
    class_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("classes.id", ondelete="SET NULL"),
        nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now())

    class_: Mapped["Class | None"] = relationship(back_populates="users")
    groups: Mapped[list["StudyGroup"]] = relationship(
        back_populates="users", secondary=user_groups)
