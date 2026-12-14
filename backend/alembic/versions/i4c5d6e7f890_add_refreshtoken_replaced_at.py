"""add refreshtoken.replaced_at + replaced_by_id for rotation reuse grace window

Revision ID: i4c5d6e7f890
Revises: h3b4c5d6e789
Create Date: 2026-12-14 00:00:00.000000
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "i4c5d6e7f890"
down_revision: Union[str, Sequence[str], None] = "h3b4c5d6e789"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("refreshtoken", schema=None) as batch_op:
        batch_op.add_column(sa.Column("replaced_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("replaced_by_id", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("refreshtoken", schema=None) as batch_op:
        batch_op.drop_column("replaced_by_id")
        batch_op.drop_column("replaced_at")
