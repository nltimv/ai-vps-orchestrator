"""Each GPU size endpoint's share of the RunPod account's worker limit.

Revision ID: 0011
Revises: 0010
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("gpu_endpoints", sa.Column("max_workers", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("gpu_endpoints", "max_workers")
