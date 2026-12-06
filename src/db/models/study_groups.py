import uuid

from db.session import Base
from sqlalchemy import Boolean, ForeignKey, Text, UniqueConstraint, false
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from db.models.account_subjects import AccountSubject
    from db.models.classes import Class
    from db.models.group_textbooks import GroupTextbook
    from db.models.homeworks import Homework
    from db.models.schedule import Schedule
    from db.models.users import User

from db.models.associations import user_groups


class StudyGroup(Base):
    """Группа внутри класса: физмат, биохим, английский 1, общие уроки."""

    __tablename__ = "study_groups"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    class_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("classes.id", ondelete="CASCADE"),
        index=True)
    title: Mapped[str] = mapped_column(Text)
    # Метка взаимоисключающего выбора: группы с одинаковым slot нельзя
    # выбрать вместе (Английский 1 и 2). NULL — группа вне выбора.
    slot: Mapped[str | None] = mapped_column(Text, nullable=True)
    selectable: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false())

    class_: Mapped["Class"] = relationship(
        back_populates="groups", foreign_keys=[class_id])
    users: Mapped[list["User"]] = relationship(
        back_populates="groups", secondary=user_groups)
    schedules: Mapped[list["Schedule"]] = relationship(
        back_populates="group", passive_deletes=True)
    homeworks: Mapped[list["Homework"]] = relationship(
        back_populates="group", passive_deletes=True)
    textbooks: Mapped[list["GroupTextbook"]] = relationship(
        back_populates="group", cascade="all, delete-orphan")
    routes: Mapped[list["AccountSubject"]] = relationship(
        back_populates="group", passive_deletes=True)

    __table_args__ = (
        UniqueConstraint("class_id", "title", name="uq_study_group_title"),
    )
