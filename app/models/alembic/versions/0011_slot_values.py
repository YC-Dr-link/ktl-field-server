"""photo-less slot values (#39)

Revision ID: 0011_slot_values
Revises: 0010_audit_log
Create Date: 2026-11-30 10:00:00
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0011_slot_values"
down_revision: str | None = "0010_audit_log"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "slot_values",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("case_id", sa.Integer(), sa.ForeignKey("cases.id"), nullable=False),
        sa.Column("unit_index", sa.Integer(), nullable=False),
        sa.Column("item_key", sa.String(32), nullable=False),
        sa.Column("values", sa.JSON(), nullable=False),
        sa.Column("updated_by", sa.String(64), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("case_id", "unit_index", "item_key", name="uq_slot_values_slot"),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_slot_values_case_id", "slot_values", ["case_id"])


def downgrade() -> None:
    op.drop_index("ix_slot_values_case_id", table_name="slot_values")
    op.drop_table("slot_values")
