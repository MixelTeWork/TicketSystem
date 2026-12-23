"""Track the cumulative refund checked by the operator."""

from alembic import op
import sqlalchemy as sa

revision = "c498a3d8e907"
down_revision = "f7c0e8a62914"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("PaymentAttempt", sa.Column("reviewedRefundKopecks", sa.BigInteger(), nullable=False, server_default="0"))


def downgrade() -> None:
    reviewed = op.get_bind().scalar(sa.text("SELECT 1 FROM `PaymentAttempt` WHERE `reviewedRefundKopecks` > 0 LIMIT 1"))
    if reviewed:
        raise RuntimeError("Cannot discard operator refund reviews")
    op.drop_column("PaymentAttempt", "reviewedRefundKopecks")
