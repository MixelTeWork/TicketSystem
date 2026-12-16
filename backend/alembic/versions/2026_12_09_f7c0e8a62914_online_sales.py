"""Add closed-by-default online sales and immutable purchasing history."""

from alembic import op
import sqlalchemy as sa

revision = "f7c0e8a62914"
down_revision = "b9d20f7a6c31"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "PromoCode",
        sa.Column("eventId", sa.Integer(), nullable=False),
        sa.Column("code", sa.String(length=64), nullable=False),
        sa.Column("normalizedCode", sa.String(length=64), nullable=False),
        sa.Column("codeHash", sa.LargeBinary(length=32).with_variant(sa.BINARY(length=32), "mysql"), nullable=False),
        sa.Column("kind", sa.String(length=8), nullable=False),
        sa.Column("value", sa.Integer(), nullable=False),
        sa.Column("maxUses", sa.Integer(), nullable=False),
        sa.Column("expiresAt", sa.DateTime(), nullable=True),
        sa.Column("createdAt", sa.DateTime(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default="1", nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.CheckConstraint(
            "(kind = 'percent' AND value BETWEEN 1 AND 100) OR (kind = 'fixed' AND value BETWEEN 1 AND 2147483647)",
            name=op.f("ck_PromoCode_promo_discount_valid"),
        ),
        sa.CheckConstraint("maxUses >= 0 AND version >= 1", name=op.f("ck_PromoCode_promo_limits_valid")),
        sa.ForeignKeyConstraint(["eventId"], ["Event.id"], name=op.f("fk_PromoCode_eventId_Event")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_PromoCode")),
        sa.UniqueConstraint("id", name=op.f("uq_PromoCode_id")),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_table(
        "Sale",
        sa.Column("eventId", sa.Integer(), nullable=False),
        sa.Column("sellerId", sa.Integer(), nullable=False),
        sa.Column("publicKey", sa.String(length=32), nullable=False),
        sa.Column("createdAt", sa.DateTime(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("catalogVersion", sa.BigInteger(), server_default="1", nullable=False),
        sa.Column("publishedVersion", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("catalogFingerprint", sa.String(64), nullable=True),
        sa.Column("catalogFingerprintVersion", sa.BigInteger(), nullable=True),
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.CheckConstraint("catalogVersion >= 1", name=op.f("ck_Sale_sale_catalog_version_positive")),
        sa.CheckConstraint("publishedVersion >= 0 AND publishedVersion <= catalogVersion", name=op.f("ck_Sale_sale_published_version_valid")),
        sa.ForeignKeyConstraint(["eventId"], ["Event.id"], name=op.f("fk_Sale_eventId_Event")),
        sa.ForeignKeyConstraint(["sellerId"], ["User.id"], name=op.f("fk_Sale_sellerId_User")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_Sale")),
        sa.UniqueConstraint("eventId", name=op.f("uq_Sale_eventId")),
        sa.UniqueConstraint("id", name=op.f("uq_Sale_id")),
        sa.UniqueConstraint("publicKey", name=op.f("uq_Sale_publicKey")),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_table(
        "Order",
        sa.Column("saleId", sa.Integer(), nullable=False),
        sa.Column("publicRef", sa.String(length=36), nullable=False),
        sa.Column("requestId", sa.String(length=36), nullable=False),
        sa.Column("requestHash", sa.String(length=64), nullable=False),
        sa.Column("accessTokenHash", sa.LargeBinary(length=32).with_variant(sa.BINARY(length=32), "mysql"), nullable=False),
        sa.Column("buyerEmail", sa.String(length=254), nullable=False),
        sa.Column("total", sa.BigInteger(), nullable=False),
        sa.Column("createdAt", sa.DateTime(), nullable=False),
        sa.Column("expiresAt", sa.DateTime(), nullable=False),
        sa.Column("accessExpiresAt", sa.DateTime(), nullable=False),
        sa.Column("currency", sa.String(length=3), server_default="RUB", nullable=False),
        sa.Column(
            "reservationState",
            sa.Enum("held", "consumed", "released", name="order_reservation_state", native_enum=False, create_constraint=True),
            server_default="held",
            nullable=False,
        ),
        sa.Column(
            "paymentState",
            sa.Enum(
                "not_started",
                "registering",
                "pending",
                "unknown",
                "paid",
                "closed",
                "manual_review",
                name="order_payment_state",
                native_enum=False,
                create_constraint=True,
            ),
            server_default="not_started",
            nullable=False,
        ),
        sa.Column(
            "fulfillmentState",
            sa.Enum("pending", "issued", "manual_review", name="order_fulfillment_state", native_enum=False, create_constraint=True),
            server_default="pending",
            nullable=False,
        ),
        sa.Column(
            "deliveryState",
            sa.Enum("pending", "partial", "sent", "failed", name="order_delivery_state", native_enum=False, create_constraint=True),
            server_default="pending",
            nullable=False,
        ),
        sa.Column("paidAt", sa.DateTime(), nullable=True),
        sa.Column("issuedAt", sa.DateTime(), nullable=True),
        sa.Column("attentionCode", sa.String(length=64), nullable=True),
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.CheckConstraint("currency = 'RUB'", name=op.f("ck_Order_order_ruble_currency")),
        sa.CheckConstraint("expiresAt > createdAt AND accessExpiresAt > createdAt", name=op.f("ck_Order_order_expiry_valid")),
        sa.CheckConstraint("total >= 1 AND total <= 92233720368547758", name=op.f("ck_Order_order_total_valid")),
        sa.ForeignKeyConstraint(["saleId"], ["Sale.id"], name=op.f("fk_Order_saleId_Sale")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_Order")),
        sa.UniqueConstraint("id", name=op.f("uq_Order_id")),
        sa.UniqueConstraint("publicRef", name=op.f("uq_Order_publicRef")),
        sa.UniqueConstraint("saleId", "requestId", name="uq_order_sale_request"),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_unicode_ci",
    )
    with op.batch_alter_table("Order", schema=None) as batch_op:
        batch_op.create_index("ix_order_reservation_expiry", ["reservationState", "expiresAt"], unique=False)

    op.create_table(
        "PromoCodeAlias",
        sa.Column("eventId", sa.Integer(), nullable=False),
        sa.Column("promoCodeId", sa.Integer(), nullable=False),
        sa.Column("normalizedCode", sa.String(length=64), nullable=False),
        sa.Column("codeHash", sa.LargeBinary(length=32).with_variant(sa.BINARY(length=32), "mysql"), nullable=False),
        sa.Column("visualHash", sa.LargeBinary(32).with_variant(sa.BINARY(32), "mysql"), nullable=False),
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.ForeignKeyConstraint(["eventId"], ["Event.id"], name=op.f("fk_PromoCodeAlias_eventId_Event")),
        sa.ForeignKeyConstraint(["promoCodeId"], ["PromoCode.id"], name=op.f("fk_PromoCodeAlias_promoCodeId_PromoCode")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_PromoCodeAlias")),
        sa.UniqueConstraint("eventId", "codeHash", name="uq_promo_alias_event_hash"),
        sa.UniqueConstraint("id", name=op.f("uq_PromoCodeAlias_id")),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index("ix_promo_alias_visual", "PromoCodeAlias", ["eventId", "visualHash"])
    op.create_table(
        "OrderItem",
        sa.Column("orderId", sa.Integer(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("clientItemId", sa.String(length=64).with_variant(sa.String(length=64, collation="utf8mb4_bin"), "mysql"), nullable=False),
        sa.Column("typeId", sa.Integer(), nullable=False),
        sa.Column("typeName", sa.String(length=64), nullable=False),
        sa.Column("eventDate", sa.Date(), nullable=False),
        sa.Column("dayOffsets", sa.JSON(), nullable=False),
        sa.Column("personName", sa.String(length=256), nullable=False),
        sa.Column("personLink", sa.String(length=256), nullable=False),
        sa.Column("basePrice", sa.BigInteger(), nullable=False),
        sa.Column("discountAmount", sa.BigInteger(), nullable=False),
        sa.Column("finalPrice", sa.BigInteger(), nullable=False),
        sa.Column("promoCodeId", sa.Integer(), nullable=True),
        sa.Column("promoCode", sa.String(length=64), nullable=True),
        sa.Column("promoKind", sa.String(length=8), nullable=True),
        sa.Column("promoValue", sa.Integer(), nullable=True),
        sa.Column("promoVersion", sa.Integer(), nullable=True),
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.CheckConstraint(
            "(discountAmount = 0 AND promoCodeId IS NULL AND promoCode IS NULL AND promoKind IS NULL AND "
            "promoValue IS NULL AND promoVersion IS NULL) OR (discountAmount > 0 AND promoCodeId IS NOT NULL "
            "AND promoCode IS NOT NULL AND promoKind IS NOT NULL AND promoValue IS NOT NULL AND promoVersion "
            "IS NOT NULL AND ((promoKind = 'percent' AND promoValue BETWEEN 1 AND 100) OR (promoKind = "
            "'fixed' AND promoValue > 0)) AND promoVersion >= 1)",
            name=op.f("ck_OrderItem_order_item_promo_snapshot"),
        ),
        sa.CheckConstraint("basePrice - discountAmount = finalPrice", name=op.f("ck_OrderItem_order_item_money_matches")),
        sa.CheckConstraint(
            "basePrice >= 1 AND basePrice <= 2147483647 AND discountAmount >= 0 AND finalPrice >= 1",
            name=op.f("ck_OrderItem_order_item_money_positive"),
        ),
        sa.CheckConstraint("position >= 1", name=op.f("ck_OrderItem_order_item_position_positive")),
        sa.ForeignKeyConstraint(["orderId"], ["Order.id"], name=op.f("fk_OrderItem_orderId_Order")),
        sa.ForeignKeyConstraint(["promoCodeId"], ["PromoCode.id"], name=op.f("fk_OrderItem_promoCodeId_PromoCode")),
        sa.ForeignKeyConstraint(["typeId"], ["TicketType.id"], name=op.f("fk_OrderItem_typeId_TicketType")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_OrderItem")),
        sa.UniqueConstraint("id", name=op.f("uq_OrderItem_id")),
        sa.UniqueConstraint("orderId", "clientItemId", name="uq_order_item_client"),
        sa.UniqueConstraint("orderId", "position", name="uq_order_item_position"),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_unicode_ci",
    )
    with op.batch_alter_table("OrderItem", schema=None) as batch_op:
        batch_op.create_index("ix_order_item_promo", ["promoCodeId", "orderId"], unique=False)
        batch_op.create_index("ix_order_item_type", ["typeId", "orderId"], unique=False)

    op.create_table(
        "PaymentAttempt",
        sa.Column("orderId", sa.Integer(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("merchantOrderId", sa.String(length=64), nullable=False),
        sa.Column("expectedAmountKopecks", sa.BigInteger(), nullable=False),
        sa.Column("createdAt", sa.DateTime(), nullable=False),
        sa.Column("currency", sa.String(length=3), server_default="RUB", nullable=False),
        sa.Column(
            "state",
            sa.Enum(
                "not_started",
                "registering",
                "pending",
                "unknown",
                "paid",
                "closed",
                "manual_review",
                name="payment_attempt_state",
                native_enum=False,
                create_constraint=True,
            ),
            server_default="registering",
            nullable=False,
        ),
        sa.Column("activeSlot", sa.Integer(), nullable=True),
        sa.Column("bankOrderId", sa.String(length=128).with_variant(sa.String(length=128, collation="utf8mb4_bin"), "mysql"), nullable=True),
        sa.Column("paymentUrl", sa.String(length=2048), nullable=True),
        sa.Column("paidAmountKopecks", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("refundedAmountKopecks", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("checkedAt", sa.DateTime(), nullable=True),
        sa.Column("errorCode", sa.String(length=64), nullable=True),
        sa.Column("startRequestId", sa.String(36), nullable=False),
        sa.Column("gatewayFingerprint", sa.LargeBinary(32).with_variant(sa.BINARY(32), "mysql"), nullable=False),
        sa.Column("dispatchedAt", sa.DateTime(), nullable=True),
        sa.Column("observationState", sa.String(16), nullable=True),
        sa.Column("observationReason", sa.String(64), nullable=True),
        sa.Column("observationVersion", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("disputed", sa.Boolean(), server_default=sa.text("0"), nullable=False),
        sa.Column("providerOrderStatus", sa.Integer(), nullable=True),
        sa.Column("providerActionCode", sa.Integer(), nullable=True),
        sa.Column("providerPaymentState", sa.String(32), nullable=True),
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.CheckConstraint(
            "(state IN ('registering', 'pending', 'unknown', 'manual_review') AND activeSlot IS NOT NULL AND "
            "activeSlot = 1) OR (state IN ('paid', 'closed') AND activeSlot IS NULL)",
            name=op.f("ck_PaymentAttempt_payment_attempt_active_state"),
        ),
        sa.CheckConstraint(
            "paidAmountKopecks >= 0 AND refundedAmountKopecks >= 0 AND refundedAmountKopecks <= paidAmountKopecks",
            name=op.f("ck_PaymentAttempt_payment_attempt_facts_valid"),
        ),
        sa.CheckConstraint("currency = 'RUB'", name=op.f("ck_PaymentAttempt_payment_attempt_currency")),
        sa.CheckConstraint("state <> 'not_started'", name=op.f("ck_PaymentAttempt_payment_attempt_started")),
        sa.CheckConstraint("activeSlot IS NULL OR activeSlot = 1", name=op.f("ck_PaymentAttempt_payment_attempt_slot_valid")),
        sa.CheckConstraint(
            "expectedAmountKopecks >= 100 AND expectedAmountKopecks % 100 = 0", name=op.f("ck_PaymentAttempt_payment_attempt_amount_positive")
        ),
        sa.CheckConstraint("number >= 1", name=op.f("ck_PaymentAttempt_payment_attempt_number_positive")),
        sa.ForeignKeyConstraint(["orderId"], ["Order.id"], name=op.f("fk_PaymentAttempt_orderId_Order")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_PaymentAttempt")),
        sa.UniqueConstraint("bankOrderId", name=op.f("uq_PaymentAttempt_bankOrderId")),
        sa.UniqueConstraint("id", name=op.f("uq_PaymentAttempt_id")),
        sa.UniqueConstraint("merchantOrderId", name=op.f("uq_PaymentAttempt_merchantOrderId")),
        sa.UniqueConstraint("orderId", "activeSlot", name="uq_payment_attempt_active"),
        sa.UniqueConstraint("orderId", "number", name="uq_payment_attempt_number"),
        sa.UniqueConstraint("orderId", "startRequestId", name="uq_payment_attempt_request"),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_unicode_ci",
    )
    with op.batch_alter_table("PaymentAttempt", schema=None) as batch_op:
        batch_op.create_index("ix_payment_attempt_reconcile", ["state", "checkedAt"], unique=False)

    with op.batch_alter_table("Ticket", schema=None) as batch_op:
        batch_op.add_column(sa.Column("orderItemId", sa.Integer(), nullable=True))
        batch_op.alter_column("createdById", existing_type=sa.INTEGER(), nullable=True)
        batch_op.create_unique_constraint(batch_op.f("uq_Ticket_orderItemId"), ["orderItemId"])
        batch_op.create_foreign_key(batch_op.f("fk_Ticket_orderItemId_OrderItem"), "OrderItem", ["orderItemId"], ["id"])

    with op.batch_alter_table("TicketType", schema=None) as batch_op:
        batch_op.add_column(sa.Column("onlineSaleEnabled", sa.Boolean(), server_default="0", nullable=False))

    _create_worker_tables()
    op.create_index("ix_log_record_history", "Log", ["tableName", "recordId", "id"])


def _create_worker_tables() -> None:
    op.create_table(
        "BackgroundJob",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("kind", sa.Enum(
            "publish_catalog", "expire_order", "reconcile_payment", "issue_order", "deliver_order",
            native_enum=False, create_constraint=True, name="background_job_kind",
        ), nullable=False),
        sa.Column("referenceId", sa.Integer(), nullable=False),
        sa.Column("dedupeKey", sa.String(64), nullable=False),
        sa.Column("runAfter", sa.DateTime(), nullable=False),
        sa.Column("createdAt", sa.DateTime(), nullable=False),
        sa.Column("updatedAt", sa.DateTime(), nullable=False),
        sa.Column(
            "state",
            sa.Enum("ready", "leased", "done", "failed", native_enum=False, create_constraint=True, name="background_job_state"),
            nullable=False, server_default="ready",
        ),
        sa.Column("generation", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("leaseToken", sa.String(36), nullable=True),
        sa.Column("leaseUntil", sa.DateTime(), nullable=True),
        sa.Column("claimedGeneration", sa.Integer(), nullable=True),
        sa.Column("lastErrorCode", sa.String(64), nullable=True),
        sa.Column("lastStartedAt", sa.DateTime(), nullable=True),
        sa.Column("lastFinishedAt", sa.DateTime(), nullable=True),
        sa.Column("lastDurationMs", sa.BigInteger(), nullable=True),
        sa.CheckConstraint("referenceId >= 1 AND generation >= 1 AND attempts >= 0", name=op.f("ck_BackgroundJob_background_job_values_valid")),
        sa.CheckConstraint("lastDurationMs IS NULL OR lastDurationMs >= 0", name=op.f("ck_BackgroundJob_background_job_duration_valid")),
        sa.CheckConstraint(
            "(state = 'leased' AND leaseToken IS NOT NULL AND leaseUntil IS NOT NULL AND claimedGeneration IS NOT NULL "
            "AND claimedGeneration >= 1) OR (state <> 'leased' AND leaseToken IS NULL AND leaseUntil IS NULL AND claimedGeneration IS NULL)",
            name=op.f("ck_BackgroundJob_background_job_lease_valid"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_BackgroundJob")),
        sa.UniqueConstraint("id", name=op.f("uq_BackgroundJob_id")),
        sa.UniqueConstraint("dedupeKey", name=op.f("uq_BackgroundJob_dedupeKey")),
        mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index("ix_background_job_ready", "BackgroundJob", ["state", "runAfter", "leaseUntil"])
    op.create_index("ix_background_job_reference", "BackgroundJob", ["referenceId", "kind", "state"])
    op.create_table(
        "RateLimitBucket",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("bucketKey", sa.LargeBinary(32).with_variant(sa.BINARY(32), "mysql"), nullable=False),
        sa.Column("expiresAt", sa.DateTime(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False, server_default="1"),
        sa.CheckConstraint("count >= 1", name=op.f("ck_RateLimitBucket_rate_bucket_count_positive")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_RateLimitBucket")),
        sa.UniqueConstraint("id", name=op.f("uq_RateLimitBucket_id")),
        sa.UniqueConstraint("bucketKey", name=op.f("uq_RateLimitBucket_bucketKey")),
        mysql_charset="utf8mb4", mysql_collate="utf8mb4_unicode_ci",
    )
    op.create_index(op.f("ix_RateLimitBucket_expiresAt"), "RateLimitBucket", ["expiresAt"])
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
        sa.Column(
            "state",
            sa.Enum("ready", "sending", "sent", "failed", "skipped", "superseded", native_enum=False,
                    create_constraint=True, name="delivery_part_state"),
            server_default="ready", nullable=False,
        ),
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
    # Stop all writers first. Never silently delete purchasing/configuration
    # history or substitute a person for an explicit system ticket author.
    connection = op.get_bind()
    for name in ("PaymentAttempt", "DeliveryPart", "OrderItem", "Order", "PromoCodeAlias", "PromoCode", "Sale"):
        table = sa.table(name, sa.column("id", sa.Integer()))
        if connection.execute(sa.select(table.c.id).limit(1)).first() is not None:
            raise RuntimeError("Cannot downgrade online sales while new tables contain data")
    ticket = sa.table("Ticket", sa.column("createdById", sa.Integer()))
    if connection.execute(sa.select(ticket.c.createdById).where(ticket.c.createdById.is_(None)).limit(1)).first() is not None:
        raise RuntimeError("Cannot downgrade tickets with explicit NULL system authors")
    job = sa.table("BackgroundJob", sa.column("state", sa.String()), sa.column("lastStartedAt", sa.DateTime()))
    work = sa.select(job.c.state).where(sa.or_(job.c.state != "done", job.c.lastStartedAt.is_not(None))).limit(1)
    if connection.execute(work).first() is not None:
        raise RuntimeError("Cannot downgrade while sales work or execution history exists")

    op.drop_index("ix_log_record_history", table_name="Log")
    op.drop_table("RateLimitBucket")
    op.drop_table("BackgroundJob")

    with op.batch_alter_table("TicketType", schema=None) as batch_op:
        batch_op.drop_column("onlineSaleEnabled")

    with op.batch_alter_table("Ticket", schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f("fk_Ticket_orderItemId_OrderItem"), type_="foreignkey")
        batch_op.drop_constraint(batch_op.f("uq_Ticket_orderItemId"), type_="unique")
        batch_op.alter_column("createdById", existing_type=sa.INTEGER(), nullable=False)
        batch_op.drop_column("orderItemId")

    # DROP TABLE removes its own indexes/FKs. Dropping a covering index first
    # is rejected by MySQL when that index currently supports a foreign key.
    op.drop_table("PaymentAttempt")
    op.drop_table("DeliveryPart")
    op.drop_table("OrderItem")
    op.drop_table("PromoCodeAlias")
    op.drop_table("Order")
    op.drop_table("Sale")
    op.drop_table("PromoCode")
