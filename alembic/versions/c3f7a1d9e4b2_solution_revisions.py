"""solution revisions

Правки ответа по замечанию ученика: базовая строка в `homework_tasks.solution`
остаётся общей, а каждая перерешение — строка здесь. `answer` пустой, пока
модель не ответила: лимит правок считает и неудачные попытки.

Revision ID: c3f7a1d9e4b2
Revises: a7d3e5c8b1f2
Create Date: 2026-12-13 20:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "c3f7a1d9e4b2"
down_revision: Union[str, None] = "a7d3e5c8b1f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "solution_revisions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("comment", sa.Text(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True),
                  server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["homework_tasks.id"],
                                ondelete="CASCADE"),
    )
    op.create_index("ix_solution_revisions_task_id", "solution_revisions",
                    ["task_id"])
    op.create_index("ix_solution_revisions_user_task", "solution_revisions",
                    ["user_id", "task_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_solution_revisions_user_task",
                  table_name="solution_revisions")
    op.drop_index("ix_solution_revisions_task_id",
                  table_name="solution_revisions")
    op.drop_table("solution_revisions")
