import uuid

from db.session import Base
from sqlalchemy import ForeignKey
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from db.models.accounts import Account
    from db.models.study_groups import StudyGroup
    from db.models.subjects import Subject


class AccountSubject(Base):
    """Маршрут: предмет из конкретного аккаунта попадает в группу.

    Ключ — «аккаунт + предмет»: один аккаунт обслуживает несколько групп,
    поэтому запрос к API делается один раз, а уроки раскладываются по
    маршрутам. Один и тот же предмет из разных аккаунтов может уходить
    в разные группы (подгруппы английского).
    """

    __tablename__ = "account_subjects"

    account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"),
        primary_key=True)
    subject_id: Mapped[int] = mapped_column(
        ForeignKey("subjects.id", ondelete="CASCADE"), primary_key=True)
    group_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("study_groups.id", ondelete="CASCADE"),
        nullable=False, index=True)

    account: Mapped["Account"] = relationship(back_populates="routes")
    subject: Mapped["Subject"] = relationship(back_populates="routes")
    group: Mapped["StudyGroup"] = relationship(back_populates="routes")
