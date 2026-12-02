import uuid

from db.session import Base
from sqlalchemy import BigInteger, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from db.models.account_subjects import AccountSubject


class Account(Base):
    """Источник данных: аккаунт Киасуо со своим дневником и токенами."""

    __tablename__ = "accounts"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(Text)
    diary_id: Mapped[int | None] = mapped_column(
        BigInteger, unique=True, nullable=True)  # NULL, пока аккаунт не привязан к дневнику.
    access_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    refresh_token: Mapped[str | None] = mapped_column(Text, nullable=True)

    routes: Mapped[list["AccountSubject"]] = relationship(
        back_populates="account", passive_deletes=True)
