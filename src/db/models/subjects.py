from db.session import Base
from sqlalchemy import Text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from schedule import Schedule
    from homeworks import Homework
    from group_textbooks import GroupTextbook


class Subject(Base):
    __tablename__ = "subjects"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Русское название для бота и промптов (совпадает с предметом в дневнике).
    name_ru: Mapped[str | None] = mapped_column(Text, nullable=True)

    schedules: Mapped[list["Schedule"]
                      ] = relationship(back_populates="subject")
    homeworks: Mapped[list["Homework"]] = relationship(
        back_populates="subject")
    group_textbooks: Mapped[list["GroupTextbook"]] = relationship(
        back_populates="subject")
