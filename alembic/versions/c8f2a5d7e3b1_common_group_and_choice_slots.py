"""common group and choice slots

classes.common_group_id — группа общих предметов класса: её видят все
ученики, выбирать её не нужно. Нужна потому, что урок, ДЗ и учебник всегда
принадлежат группе, и общим предметам тоже нужен владелец.

study_groups.slot — метка взаимоисключающего выбора: группы с одинаковым
slot нельзя выбрать вместе («Английский 1» и «Английский 2»). NULL — группа
вне выбора. Проверка при выборе — сравнение строк, без анализа расписания.

В существующей БД класс с единственной группой делает её общей: раньше
ученик должен был выбрать эту группу вручную, теперь она включается сама.

Revision ID: c8f2a5d7e3b1
Revises: b7e4d1c2a9f0
Create Date: 2026-12-05 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "c8f2a5d7e3b1"
down_revision: Union[str, Sequence[str], None] = "b7e4d1c2a9f0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("study_groups", sa.Column("slot", sa.Text(), nullable=True))
    op.add_column(
        "classes",
        sa.Column("common_group_id", postgresql.UUID(as_uuid=True),
                  nullable=True))
    op.create_foreign_key(
        "fk_classes_common_group", "classes", "study_groups",
        ["common_group_id"], ["id"], ondelete="SET NULL")
    op.execute("""
        UPDATE classes c
        SET common_group_id = (
            SELECT g.id FROM study_groups g WHERE g.class_id = c.id
        )
        WHERE (
            SELECT count(*) FROM study_groups g WHERE g.class_id = c.id
        ) = 1
    """)


def downgrade() -> None:
    op.drop_constraint("fk_classes_common_group", "classes", type_="foreignkey")
    op.drop_column("classes", "common_group_id")
    op.drop_column("study_groups", "slot")
