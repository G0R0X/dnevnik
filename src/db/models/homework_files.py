from db.session import Base
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy import ForeignKey
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from db.models.homeworks import Homework


class HomeworkFile(Base):
    __tablename__ = "homework_files"

    id: Mapped[int] = mapped_column(primary_key=True)
    homework_id: Mapped[int] = mapped_column(
        ForeignKey("homeworks.id", ondelete="CASCADE"))
    url: Mapped[str]
    title: Mapped[str]

    homework: Mapped["Homework"] = relationship(
        back_populates="homework_files")
