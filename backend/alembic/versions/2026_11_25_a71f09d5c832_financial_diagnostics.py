"""Distinguish failed jobs and retain meaningful normalized bank evidence."""

from alembic import op
import sqlalchemy as sa

revision = "a71f09d5c832"
down_revision = "a61e4b709c28"
branch_labels = None
depends_on = None


def _job_state_constraint() -> str:
    constraints = sa.inspect(op.get_bind()).get_check_constraints("BackgroundJob")
    names = [item["name"] for item in constraints if item["name"] and item["name"].endswith("background_job_state")]
    if len(names) != 1:
        raise RuntimeError("Expected the named BackgroundJob state constraint")
    return names[0]


def upgrade() -> None:
    state_constraint = _job_state_constraint()
    with op.batch_alter_table("BackgroundJob") as batch:
        batch.drop_constraint(op.f(state_constraint), type_="check")
        batch.create_check_constraint(op.f("ck_BackgroundJob_background_job_state"), "state IN ('ready', 'leased', 'done', 'failed')")
        batch.add_column(sa.Column("lastStartedAt", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("lastFinishedAt", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("lastDurationMs", sa.BigInteger(), nullable=True))
        batch.create_check_constraint(op.f("ck_BackgroundJob_background_job_duration_valid"), "lastDurationMs IS NULL OR lastDurationMs >= 0")
    op.get_bind().execute(sa.text("UPDATE BackgroundJob SET state = 'failed' WHERE state = 'done' AND lastErrorCode IS NOT NULL"))
    with op.batch_alter_table("PaymentAttempt") as batch:
        batch.add_column(sa.Column("observationState", sa.String(16), nullable=True))
        batch.add_column(sa.Column("observationReason", sa.String(64), nullable=True))
        batch.add_column(sa.Column("observationVersion", sa.BigInteger(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("disputed", sa.Boolean(), nullable=False, server_default=sa.text("0")))
        batch.add_column(sa.Column("providerOrderStatus", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("providerActionCode", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("providerPaymentState", sa.String(32), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    evidence = bind.execute(sa.text(
        "SELECT COUNT(*) FROM PaymentAttempt WHERE observationState IS NOT NULL OR observationReason IS NOT NULL OR disputed <> 0 "
        "OR providerOrderStatus IS NOT NULL OR providerActionCode IS NOT NULL OR providerPaymentState IS NOT NULL",
    )).scalar_one()
    measured = bind.execute(sa.text("SELECT COUNT(*) FROM BackgroundJob WHERE lastStartedAt IS NOT NULL")).scalar_one()
    if evidence or measured:
        raise RuntimeError("Bank evidence and execution history cannot be discarded by downgrade")
    state_constraint = _job_state_constraint()
    bind.execute(sa.text("UPDATE BackgroundJob SET state = 'done' WHERE state = 'failed'"))
    with op.batch_alter_table("BackgroundJob") as batch:
        batch.drop_constraint(op.f(state_constraint), type_="check")
        batch.create_check_constraint(op.f("ck_BackgroundJob_background_job_state"), "state IN ('ready', 'leased', 'done')")
        batch.drop_constraint(op.f("ck_BackgroundJob_background_job_duration_valid"), type_="check")
        batch.drop_column("lastDurationMs")
        batch.drop_column("lastFinishedAt")
        batch.drop_column("lastStartedAt")
    with op.batch_alter_table("PaymentAttempt") as batch:
        for name in (
            "providerPaymentState", "providerActionCode", "providerOrderStatus", "disputed",
            "observationVersion", "observationReason", "observationState",
        ):
            batch.drop_column(name)
