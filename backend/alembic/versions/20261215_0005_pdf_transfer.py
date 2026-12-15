"""Reserve PDF reads against a shared monthly budget."""

import sqlalchemy as sa
from alembic import op

revision = "20261215_0005"
down_revision = "20261209_0004"


def upgrade() -> None:
    op.create_table(
        "pdf_transfer_usage",
        sa.Column("month_utc", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("reserved_bytes", sa.BigInteger, nullable=False),
        sa.CheckConstraint("reserved_bytes >= 0", name="positive_transfer"),
    )


def downgrade() -> None:
    op.drop_table("pdf_transfer_usage")
