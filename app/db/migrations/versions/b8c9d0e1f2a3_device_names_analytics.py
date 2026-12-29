"""Add external device names and hourly per-device node usage.

Revision ID: b8c9d0e1f2a3
Revises: f1a2b3c4d5e6, f1e2d3c4b5a6
"""

import sqlalchemy as sa
from alembic import op

revision = "b8c9d0e1f2a3"
down_revision = ("f1a2b3c4d5e6", "f1e2d3c4b5a6")
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nullable и без server_default: добавление не требует перезаписи user_devices.
    op.add_column("user_devices", sa.Column("name", sa.String(length=64), nullable=True))
    op.create_table(
        "node_device_usages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("device_id", sa.Integer(), nullable=False),
        sa.Column("node_id", sa.Integer(), nullable=True),
        sa.Column("used_traffic", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("last_seen_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["device_id"], ["user_devices.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["node_id"], ["nodes.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("created_at", "device_id", "node_id", name="uq_node_device_usage_hour"),
    )
    op.create_index(
        "ix_node_device_usage_device_created",
        "node_device_usages",
        ["device_id", "created_at"],
    )
    op.create_index("ix_node_device_usage_created", "node_device_usages", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_node_device_usage_created", table_name="node_device_usages")
    op.drop_index("ix_node_device_usage_device_created", table_name="node_device_usages")
    op.drop_table("node_device_usages")
    op.drop_column("user_devices", "name")
