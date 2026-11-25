"""Persist immutable mail plans and fenced partial delivery results."""

from alembic import op
import sqlalchemy as sa

revision = "f05a2d819c37"
down_revision = "e42b781c609d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "DeliveryPart",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("orderId", sa.Integer(), nullable=False),
        sa.Column("batchNumber", sa.Integer(), nullable=False),
        sa.Column("partNumber", sa.Integer(), nullable=False),
        sa.Column("partCount", sa.Integer(), nullable=False),
        sa.Column("ticketIds", sa.JSON(), nullable=False),
        sa.Column("messageId", sa.String(254), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("createdAt", sa.DateTime(), nullable=False),
        sa.Column("updatedAt", sa.DateTime(), nullable=False),
        sa.Column("runAfter", sa.DateTime(), nullable=False),
        sa.Column("state", sa.Enum("ready", "sending", "sent", "failed", "skipped", "superseded", native_enum=False,
                                    create_constraint=True, name="delivery_part_state"), server_default="ready", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("leaseToken", sa.String(36), nullable=True),
        sa.Column("leaseUntil", sa.DateTime(), nullable=True),
        sa.Column("sentAt", sa.DateTime(), nullable=True),
        sa.Column("sentTicketIds", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("completedAt", sa.DateTime(), nullable=True),
        sa.Column("lastErrorCode", sa.String(64), nullable=True),
        sa.CheckConstraint("batchNumber >= 1 AND partNumber >= 1 AND partNumber <= partCount AND attempts >= 0",
                           name=op.f("ck_DeliveryPart_delivery_part_values_valid")),
        sa.CheckConstraint("source IN ('initial', 'repack', 'resend')", name=op.f("ck_DeliveryPart_delivery_part_source_valid")),
        sa.CheckConstraint("(state = 'sending' AND leaseToken IS NOT NULL AND leaseUntil IS NOT NULL) OR "
                           "(state <> 'sending' AND leaseToken IS NULL AND leaseUntil IS NULL)",
                           name=op.f("ck_DeliveryPart_delivery_part_lease_valid")),
        sa.CheckConstraint("(state = 'sent' AND sentAt IS NOT NULL AND sentTicketIds IS NOT NULL) OR "
                           "(state <> 'sent' AND sentAt IS NULL AND sentTicketIds IS NULL)",
                           name=op.f("ck_DeliveryPart_delivery_part_sent_valid")),
        sa.CheckConstraint("(state IN ('sent', 'skipped', 'superseded') AND completedAt IS NOT NULL) OR "
                           "(state NOT IN ('sent', 'skipped', 'superseded') AND completedAt IS NULL)",
                           name=op.f("ck_DeliveryPart_delivery_part_completion_valid")),
        sa.ForeignKeyConstraint(["orderId"], ["Order.id"], name=op.f("fk_DeliveryPart_orderId_Order")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_DeliveryPart")),
        sa.UniqueConstraint("messageId", name=op.f("uq_DeliveryPart_messageId")),
        sa.UniqueConstraint("orderId", "batchNumber", "partNumber", name="uq_delivery_part_number"),
    )
    op.create_index("ix_delivery_part_ready", "DeliveryPart", ["orderId", "state", "runAfter"])


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT COUNT(*) FROM DeliveryPart")).scalar_one():
        raise RuntimeError("Mail delivery history cannot be discarded by downgrade")
    op.drop_index("ix_delivery_part_ready", table_name="DeliveryPart")
    op.drop_table("DeliveryPart")
