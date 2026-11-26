"""Index measured job recovery and record-history lookups."""

from alembic import op

revision = "c963fd2ab715"
down_revision = "b852ec19a604"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_background_job_reference", "BackgroundJob", ["referenceId", "kind", "state"])
    op.create_index("ix_log_record_history", "Log", ["tableName", "recordId", "id"])


def downgrade() -> None:
    op.drop_index("ix_log_record_history", table_name="Log")
    op.drop_index("ix_background_job_reference", table_name="BackgroundJob")
