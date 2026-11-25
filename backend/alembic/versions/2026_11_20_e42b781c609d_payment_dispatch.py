"""Fence guest payment retries and preserve dispatch uncertainty."""

from alembic import op
import sqlalchemy as sa

revision = "e42b781c609d"
down_revision = "d870ac42e915"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("PaymentAttempt") as batch:
        batch.add_column(sa.Column("startRequestId", sa.String(36), nullable=True))
        batch.add_column(sa.Column("gatewayFingerprint", sa.LargeBinary(32).with_variant(sa.BINARY(32), "mysql"), nullable=True))
        batch.add_column(sa.Column("dispatchedAt", sa.DateTime(), nullable=True))
        batch.create_unique_constraint("uq_payment_attempt_request", ["orderId", "startRequestId"])
        batch.create_check_constraint(op.f("ck_PaymentAttempt_payment_attempt_intent_metadata"),
                                      "(startRequestId IS NULL AND gatewayFingerprint IS NULL AND dispatchedAt IS NULL) OR "
                                      "(startRequestId IS NOT NULL AND gatewayFingerprint IS NOT NULL)")


def downgrade() -> None:
    bind = op.get_bind()
    used = bind.execute(sa.text(
        "SELECT COUNT(*) FROM PaymentAttempt WHERE startRequestId IS NOT NULL OR gatewayFingerprint IS NOT NULL OR dispatchedAt IS NOT NULL"
    )).scalar_one()
    if used:
        raise RuntimeError("Payment dispatch history cannot be discarded by downgrade")
    with op.batch_alter_table("PaymentAttempt") as batch:
        batch.drop_constraint(op.f("ck_PaymentAttempt_payment_attempt_intent_metadata"), type_="check")
        batch.drop_constraint("uq_payment_attempt_request", type_="unique")
        batch.drop_column("dispatchedAt")
        batch.drop_column("gatewayFingerprint")
        batch.drop_column("startRequestId")
