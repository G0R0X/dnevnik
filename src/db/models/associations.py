"""Связующая таблица «ученик ↔ группа».

Таблица вынесена отдельно, потому что нужна и `User`, и `StudyGroup`:
держать её в одном из модулей — значит получить циклический импорт.
"""

from sqlalchemy import Column, ForeignKey, Table
from sqlalchemy.dialects.postgresql import UUID

from db.session import Base


# Ученик может состоять в нескольких группах (физмат + английский 1),
# и в одной группе — много учеников.
user_groups = Table(
    "user_groups",
    Base.metadata,
    Column("user_id", UUID(as_uuid=True),
           ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    Column("group_id", UUID(as_uuid=True),
           ForeignKey("study_groups.id", ondelete="CASCADE"),
           primary_key=True, index=True),
)
