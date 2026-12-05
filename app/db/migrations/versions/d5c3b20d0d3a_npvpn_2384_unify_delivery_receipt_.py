"""NPVPN-2384: join delivery receipts with the local BS/UUID migration head."""

from alembic import op  # noqa: F401
import sqlalchemy as sa  # noqa: F401

revision = "d5c3b20d0d3a"
down_revision = ("8dd089ab1cce", "c0d1e2f3a4b5")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
