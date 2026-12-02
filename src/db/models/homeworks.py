import uuid

from db.session import Base
from datetime import date
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy import ForeignKey
from sqlalchemy.dialects.postgresql import UUID
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from db.models.homework_files import HomeworkFile
    from db.models.homework_links import HomeworkLink
    from db.models.study_groups import StudyGroup
    from db.models.subjects import Subject


class Homework(Base):
    __tablename__ = "homeworks"

    id: Mapped[int] = mapped_column(primary_key=True)
    kiasuo_id: Mapped[int] = mapped_column(unique=True)
    subject_id: Mapped[int] = mapped_column(
        ForeignKey("subjects.id", ondelete="CASCADE"))
    # Группа, которой задано ДЗ. Одно ДЗ = один текст и один учебник,
    # поэтому группа одна; общее ДЗ из двух аккаунтов склеено по kiasuo_id.
    group_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("study_groups.id", ondelete="CASCADE"),
        index=True)
    text: Mapped[str]
    # Дата урока, к которому относится ДЗ (как в дневнике). Может быть NULL
    # у строк, загруженных до появления колонки.
    lesson_date: Mapped[date | None] = mapped_column(nullable=True)
    check_at: Mapped[date]

    homework_files: Mapped[list["HomeworkFile"]] = relationship(
        back_populates="homework", cascade="all, delete-orphan")
    homework_links: Mapped[list["HomeworkLink"]] = relationship(
        back_populates="homework", cascade="all, delete-orphan")
    subject: Mapped["Subject"] = relationship(back_populates="homeworks")
    group: Mapped["StudyGroup"] = relationship(back_populates="homeworks")
