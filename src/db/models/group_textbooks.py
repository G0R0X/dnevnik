import uuid

from db.session import Base
from sqlalchemy import ForeignKey, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from db.models.study_groups import StudyGroup
    from db.models.subjects import Subject


class GroupTextbook(Base):
    """Учебник предмета в конкретной группе.

    У подгрупп английского бывают разные учебники, поэтому путь хранится
    на паре «группа + предмет».
    """

    __tablename__ = "group_textbooks"

    group_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("study_groups.id", ondelete="CASCADE"),
        primary_key=True)
    subject_id: Mapped[int] = mapped_column(
        ForeignKey("subjects.id", ondelete="CASCADE"), primary_key=True)
    textbook_path: Mapped[str] = mapped_column(Text)

    group: Mapped["StudyGroup"] = relationship(back_populates="textbooks")
    subject: Mapped["Subject"] = relationship(back_populates="group_textbooks")
