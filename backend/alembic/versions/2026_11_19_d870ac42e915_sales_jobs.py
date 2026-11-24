"""Persist sales recovery work and short-lived anonymous rate counters."""

from alembic import op
import sqlalchemy as sa

revision = "d870ac42e915"
down_revision = "c2e73a19d804"
branch_labels = None
depends_on = None


def upgrade() -> None:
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
        sa.Column("state", sa.Enum("ready", "leased", "done", native_enum=False, create_constraint=True, name="background_job_state"),
                  nullable=False, server_default="ready"),
        sa.Column("generation", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("leaseToken", sa.String(36), nullable=True),
        sa.Column("leaseUntil", sa.DateTime(), nullable=True),
        sa.Column("claimedGeneration", sa.Integer(), nullable=True),
        sa.Column("lastErrorCode", sa.String(64), nullable=True),
        sa.CheckConstraint("referenceId >= 1 AND generation >= 1 AND attempts >= 0", name=op.f("ck_BackgroundJob_background_job_values_valid")),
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


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT COUNT(*) FROM BackgroundJob WHERE state <> 'done'")).scalar_one():
        raise RuntimeError("Pending sales jobs must be drained before downgrade")
    op.drop_table("RateLimitBucket")
    op.drop_table("BackgroundJob")
