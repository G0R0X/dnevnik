import uuid

from db.session import Base
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy import ForeignKey, Index, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from db.models.study_groups import StudyGroup
    from db.models.subjects import Subject


class Schedule(Base):
    __tablename__ = "schedule"

    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("study_groups.id", ondelete="CASCADE"))
    weekday: Mapped[int]
    lesson_number: Mapped[int]
    subject_id: Mapped[int] = mapped_column(
        ForeignKey("subjects.id", ondelete="CASCADE"))

    subject: Mapped["Subject"] = relationship(back_populates="schedules")
    group: Mapped["StudyGroup"] = relationship(back_populates="schedules")
    __table_args__ = (
        UniqueConstraint("group_id", "weekday", "lesson_number",
                         name="uq_schedule_group_lesson"),
        Index("ix_schedule_group_weekday", "group_id", "weekday"),
    )
