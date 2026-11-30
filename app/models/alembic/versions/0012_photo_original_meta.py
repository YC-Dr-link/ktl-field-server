"""photo original name and taken time (#40)

Revision ID: 0012_photo_original_meta
Revises: 0011_slot_values
Create Date: 2026-12-01 10:00:00
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0012_photo_original_meta"
down_revision: str | None = "0011_slot_values"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 모두 null 허용 — 예전 사진은 그대로 두고, 서버를 먼저 올려도 예전 화면과 함께 동작한다
    with op.batch_alter_table("photos") as batch:
        batch.add_column(sa.Column("original_name", sa.String(255), nullable=True))
        batch.add_column(sa.Column("taken_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("taken_at_kind", sa.String(16), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("photos") as batch:
        batch.drop_column("taken_at_kind")
        batch.drop_column("taken_at")
        batch.drop_column("original_name")
