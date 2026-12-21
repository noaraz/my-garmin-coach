"""add refreshtoken.grace_used_at — reuse grace window is single use

Revision ID: j5d6e7f8a901
Revises: i4c5d6e7f890
Create Date: 2026-12-21 00:00:00.000000
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "j5d6e7f8a901"
down_revision: Union[str, Sequence[str], None] = "i4c5d6e7f890"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Additive + nullable: the previous release ignores the column, so it is safe
    # while the Mini PC still runs old code against the migrated schema.
    with op.batch_alter_table("refreshtoken", schema=None) as batch_op:
        batch_op.add_column(sa.Column("grace_used_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("refreshtoken", schema=None) as batch_op:
        batch_op.drop_column("grace_used_at")
