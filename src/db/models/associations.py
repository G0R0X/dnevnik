"""Связующие таблицы многие-ко-многим.
"""

from sqlalchemy import Column, ForeignKey, Integer, Table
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


# Маршрутизация уроков: предмет из конкретного аккаунта попадает в группу.
# Один аккаунт обслуживает несколько групп, поэтому запрос к API делается
# один раз, а уроки раскладываются по маршрутам.
account_subjects = Table(
    "account_subjects",
    Base.metadata,
    Column("account_id", UUID(as_uuid=True),
           ForeignKey("accounts.id", ondelete="CASCADE"),
           primary_key=True),
    Column("subject_id", Integer,
           ForeignKey("subjects.id", ondelete="CASCADE"),
           primary_key=True),
    Column("group_id", UUID(as_uuid=True),
           ForeignKey("study_groups.id", ondelete="CASCADE"),
           nullable=False, index=True),
)
