import uuid

from db.session import Base
from sqlalchemy import Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from db.models.study_groups import StudyGroup
    from db.models.users import User


class Class(Base):
    """Класс: общий список групп, из которого ученик выбирает свои."""

    __tablename__ = "classes"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(Text, unique=True)

    groups: Mapped[list["StudyGroup"]] = relationship(
        back_populates="class_", passive_deletes=True)
    users: Mapped[list["User"]] = relationship(back_populates="class_")
