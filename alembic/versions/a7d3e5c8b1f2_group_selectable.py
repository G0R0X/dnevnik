"""group selectable flag

study_groups.selectable — можно ли выбрать группу в настройках. Группа
создаётся закрытой и становится доступной, когда ей заполнили расписание,
учебники и маршруты. Существующие группы миграция открывает: они уже
работают.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "a7d3e5c8b1f2"
down_revision: Union[str, None] = "c8f2a5d7e3b1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "study_groups",
        sa.Column("selectable", sa.Boolean(), nullable=False,
                  server_default=sa.text("false")))
    op.execute("UPDATE study_groups SET selectable = true")


def downgrade() -> None:
    op.drop_column("study_groups", "selectable")
