"""Кэш загруженных страниц и вложений Telegram."""
from alembic import op
import sqlalchemy as sa

revision = "d1c9046b7f32"
down_revision = "c3f7a1d9e4b2"


def upgrade():
    op.create_table(
        "telegram_files",
        sa.Column("bot_id", sa.BigInteger(), primary_key=True),
        sa.Column("path", sa.Text(), primary_key=True),
        sa.Column("page", sa.Integer(), primary_key=True),
        sa.Column("modified_ns", sa.BigInteger(), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("file_id", sa.Text(), nullable=False),
    )


def downgrade():
    op.drop_table("telegram_files")
