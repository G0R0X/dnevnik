"""classes, accounts, study groups and per-group textbooks

Появляются три уровня:

- accounts — аккаунты Киасуо с токенами и diary_id (источники данных);
- classes — классы («11 Б»), из которых ученик выбирает группы;
- study_groups — группы класса (физмат, биохим, английский 1, общие).

account_subjects задаёт маршрут: предмет из аккаунта попадает в группу.
Один аккаунт обслуживает несколько групп, поэтому синк делает один запрос
к API и раскладывает уроки по маршрутам.

Учебник теперь принадлежит паре «группа + предмет» (group_textbooks):
у подгрупп английского разные учебники. Поэтому subjects.textbook_path
и subjects.name (слаг, дублировавший name_ru) удаляются.

Существующие данные привязываются к одной группе, созданной из .env.

Revision ID: 9c1f4b7e2a30
Revises: 8d4e7a1c9b20
Create Date: 2026-11-24 22:30:00.000000

"""
import os
import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "9c1f4b7e2a30"
down_revision: Union[str, Sequence[str], None] = "8d4e7a1c9b20"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "classes",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("title"),
    )

    op.create_table(
        "accounts",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("diary_id", sa.BigInteger(), nullable=True),
        sa.Column("access_token", sa.Text(), nullable=True),
        sa.Column("refresh_token", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("diary_id"),
    )

    op.create_table(
        "study_groups",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("class_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["class_id"], ["classes.id"],
                                ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("class_id", "title", name="uq_study_group_title"),
    )
    op.create_index("ix_study_groups_class_id", "study_groups", ["class_id"])

    op.create_table(
        "users",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tg_id", sa.BigInteger(), nullable=False),
        sa.Column("class_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True),
                  server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["class_id"], ["classes.id"],
                                ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_users_tg_id", "users", ["tg_id"], unique=True)
    op.create_index("ix_users_class_id", "users", ["class_id"])

    op.create_table(
        "user_groups",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("group_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"],
                                ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["group_id"], ["study_groups.id"],
                                ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "group_id"),
    )
    op.create_index("ix_user_groups_group_id", "user_groups", ["group_id"])

    op.create_table(
        "account_subjects",
        sa.Column("account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("subject_id", sa.Integer(), nullable=False),
        sa.Column("group_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"],
                                ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["subject_id"], ["subjects.id"],
                                ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["group_id"], ["study_groups.id"],
                                ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("account_id", "subject_id"),
    )
    op.create_index("ix_account_subjects_group_id", "account_subjects",
                    ["group_id"])

    op.create_table(
        "group_textbooks",
        sa.Column("group_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("subject_id", sa.Integer(), nullable=False),
        sa.Column("textbook_path", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["group_id"], ["study_groups.id"],
                                ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["subject_id"], ["subjects.id"],
                                ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("group_id", "subject_id"),
    )

    # Расписание: добавляем группу и привязываем старые строки к группе,
    # созданной из текущего .env. Миграция идёт после сида, поэтому строки
    # на чистой базе уже есть.
    op.add_column(
        "schedule",
        sa.Column("group_id", postgresql.UUID(as_uuid=True), nullable=True),
    )

    bind = op.get_bind()
    diary_id = (os.getenv("DIARY_ID") or "").strip()
    class_id = uuid.uuid4()
    account_id = uuid.uuid4()
    group_id = uuid.uuid4()

    bind.execute(
        sa.text("INSERT INTO classes (id, title) VALUES (:id, :title)"),
        {"id": class_id,
         "title": os.getenv("CLASS_TITLE") or "Основной класс"},
    )
    bind.execute(
        sa.text(
            "INSERT INTO accounts "
            "(id, title, diary_id, access_token, refresh_token) "
            "VALUES (:id, :title, :diary_id, :access, :refresh)"
        ),
        {
            "id": account_id,
            "title": os.getenv("ACCOUNT_TITLE") or "Основной аккаунт",
            "diary_id": int(diary_id) if diary_id.isdigit() else None,
            "access": os.getenv("ACCESS_TOKEN") or None,
            "refresh": os.getenv("REFRESH_TOKEN") or None,
        },
    )
    bind.execute(
        sa.text(
            "INSERT INTO study_groups (id, class_id, title) "
            "VALUES (:id, :class_id, :title)"
        ),
        {"id": group_id, "class_id": class_id, "title": "Основная группа"},
    )
    # Старое поведение: все предметы аккаунта идут в одну группу.
    bind.execute(
        sa.text(
            "INSERT INTO account_subjects (account_id, subject_id, group_id) "
            "SELECT :a, id, :g FROM subjects"
        ),
        {"a": account_id, "g": group_id},
    )

    bind.execute(
        sa.text("UPDATE schedule SET group_id = :g WHERE group_id IS NULL"),
        {"g": group_id},
    )

    # ДЗ принадлежит одной группе. Одно и то же ДЗ из двух аккаунтов
    # склеено по kiasuo_id, поэтому связь 1:N, а не M:N.
    op.add_column(
        "homeworks",
        sa.Column("group_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    bind.execute(
        sa.text("UPDATE homeworks SET group_id = :g WHERE group_id IS NULL"),
        {"g": group_id},
    )
    op.alter_column("homeworks", "group_id", nullable=False)
    op.create_foreign_key("fk_homeworks_group", "homeworks", "study_groups",
                          ["group_id"], ["id"], ondelete="CASCADE")
    op.create_index("ix_homeworks_group_id", "homeworks", ["group_id"])

    op.alter_column("schedule", "group_id", nullable=False)
    op.drop_constraint("schedule_weekday_lesson_number_key", "schedule",
                       type_="unique")
    op.create_foreign_key("fk_schedule_group", "schedule", "study_groups",
                          ["group_id"], ["id"], ondelete="CASCADE")
    op.create_unique_constraint("uq_schedule_group_lesson", "schedule",
                                ["group_id", "weekday", "lesson_number"])
    op.create_index("ix_schedule_group_weekday", "schedule",
                    ["group_id", "weekday"])

    # Учебники: старые пути предмета становятся учебниками основной группы.
    bind.execute(
        sa.text(
            "INSERT INTO group_textbooks (group_id, subject_id, textbook_path) "
            "SELECT :g, id, textbook_path FROM subjects "
            "WHERE textbook_path IS NOT NULL"
        ),
        {"g": group_id},
    )
    bind.execute(
        sa.text("UPDATE subjects SET name_ru = name WHERE name_ru IS NULL")
    )
    op.drop_column("subjects", "textbook_path")
    op.drop_column("subjects", "name")


def downgrade() -> None:
    # Возвращаем слаг и путь к учебнику. name заполняем из name_ru (значения
    # отличаются, но колонка NOT NULL и старый код без неё не работает),
    # textbook_path — из учебника первой группы.
    op.add_column("subjects", sa.Column("name", sa.String(), nullable=True))
    op.execute("UPDATE subjects SET name = COALESCE(name_ru, 'subject_' || id)")
    op.alter_column("subjects", "name", nullable=False)
    op.add_column("subjects",
                  sa.Column("textbook_path", sa.String(), nullable=True))
    op.execute(
        "UPDATE subjects s SET textbook_path = gt.textbook_path "
        "FROM group_textbooks gt "
        "WHERE gt.subject_id = s.id AND gt.group_id = "
        "(SELECT id FROM study_groups ORDER BY title LIMIT 1)"
    )

    op.drop_index("ix_schedule_group_weekday", table_name="schedule")
    op.drop_constraint("uq_schedule_group_lesson", "schedule",
                       type_="unique")
    op.drop_constraint("fk_schedule_group", "schedule", type_="foreignkey")
    op.create_unique_constraint("schedule_weekday_lesson_number_key",
                                "schedule", ["weekday", "lesson_number"])
    op.drop_column("schedule", "group_id")

    op.drop_index("ix_homeworks_group_id", table_name="homeworks")
    op.drop_constraint("fk_homeworks_group", "homeworks", type_="foreignkey")
    op.drop_column("homeworks", "group_id")

    op.drop_table("group_textbooks")
    op.drop_index("ix_account_subjects_group_id",
                  table_name="account_subjects")
    op.drop_table("account_subjects")
    op.drop_index("ix_user_groups_group_id", table_name="user_groups")
    op.drop_table("user_groups")
    op.drop_index("ix_users_class_id", table_name="users")
    op.drop_index("ix_users_tg_id", table_name="users")
    op.drop_table("users")
    op.drop_index("ix_study_groups_class_id", table_name="study_groups")
    op.drop_table("study_groups")
    op.drop_table("accounts")
    op.drop_table("classes")
