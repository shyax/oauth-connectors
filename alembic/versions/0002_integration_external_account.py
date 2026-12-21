"""add integrations.external_account_id

Existing Slack integrations have no recorded workspace, so they stop receiving
webhooks until the tenant reconnects.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-21 13:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: Union[str, None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("integrations", sa.Column("external_account_id", sa.String(255), nullable=True))
    op.create_index(
        "uq_integrations_active_external_account",
        "integrations",
        ["provider", "external_account_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )


def downgrade() -> None:
    op.drop_index("uq_integrations_active_external_account", table_name="integrations")
    op.drop_column("integrations", "external_account_id")
