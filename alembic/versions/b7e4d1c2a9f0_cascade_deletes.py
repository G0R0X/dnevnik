"""cascade deletes

Внешние ключи получают ON DELETE CASCADE: удаление ДЗ чистит его файлы,
ссылки и задачи, удаление предмета — его уроки, ДЗ и учебники. Без этого
удаление падало бы на связанных строках.

Revision ID: b7e4d1c2a9f0
Revises: 9c1f4b7e2a30
Create Date: 2026-12-02 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "b7e4d1c2a9f0"
down_revision: Union[str, Sequence[str], None] = "9c1f4b7e2a30"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# Внешний ключ, которому нужен ON DELETE CASCADE: таблица, имя ограничения,
# дочерняя колонка и родительская таблица.
CASCADE_KEYS = (
    ("homeworks", "homeworks_subject_id_fkey", "subject_id", "subjects"),
    ("schedule", "schedule_subject_id_fkey", "subject_id", "subjects"),
    ("homework_files", "homework_files_homework_id_fkey", "homework_id",
     "homeworks"),
    ("homework_links", "homework_links_homework_id_fkey", "homework_id",
     "homeworks"),
    ("homework_tasks", "homework_tasks_homework_id_fkey", "homework_id",
     "homeworks"),
)


def _recreate_foreign_key(table: str, name: str, column: str,
                          parent: str, ondelete: str | None) -> None:
    op.drop_constraint(name, table, type_="foreignkey")
    op.create_foreign_key(name, table, parent, [column], ["id"],
                          ondelete=ondelete)


def upgrade() -> None:
    for table, name, column, parent in CASCADE_KEYS:
        _recreate_foreign_key(table, name, column, parent, "CASCADE")


def downgrade() -> None:
    for table, name, column, parent in CASCADE_KEYS:
        _recreate_foreign_key(table, name, column, parent, None)
