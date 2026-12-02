from db.session import Base
from sqlalchemy import Text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from db.models.account_subjects import AccountSubject
    from db.models.group_textbooks import GroupTextbook
    from db.models.homeworks import Homework
    from db.models.schedule import Schedule


class Subject(Base):
    __tablename__ = "subjects"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Русское название для бота и промптов (совпадает с предметом в дневнике).
    name_ru: Mapped[str | None] = mapped_column(Text, nullable=True)

    schedules: Mapped[list["Schedule"]] = relationship(
        back_populates="subject", passive_deletes=True)
    homeworks: Mapped[list["Homework"]] = relationship(
        back_populates="subject", passive_deletes=True)
    group_textbooks: Mapped[list["GroupTextbook"]] = relationship(
        back_populates="subject", passive_deletes=True)
    routes: Mapped[list["AccountSubject"]] = relationship(
        back_populates="subject", passive_deletes=True)
