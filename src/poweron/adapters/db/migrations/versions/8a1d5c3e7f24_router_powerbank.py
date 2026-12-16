"""router on a powerbank

Revision ID: 8a1d5c3e7f24
Revises: 6f1c3a9e2b74
Create Date: 2026-12-16 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "8a1d5c3e7f24"
down_revision: str | Sequence[str] | None = "6f1c3a9e2b74"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "subscriptions",
        sa.Column("watch_router", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("subscriptions", sa.Column("on_powerbank_since", sa.DateTime(timezone=True)))


def downgrade() -> None:
    with op.batch_alter_table("subscriptions") as batch:
        batch.drop_column("on_powerbank_since")
        batch.drop_column("watch_router")
