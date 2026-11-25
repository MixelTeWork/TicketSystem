"""Persist the public meaning reserved by each catalog version."""

from alembic import op
import sqlalchemy as sa

revision = "a61e4b709c28"
down_revision = "f05a2d819c37"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("Sale", sa.Column("catalogFingerprint", sa.String(64), nullable=True))
    op.add_column("Sale", sa.Column("catalogFingerprintVersion", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    # Forgetting a reserved meaning allows an old publisher to reuse its version.
    # Unused metadata is safe to remove, preserving the additive rollout path.
    used = op.get_bind().execute(sa.text(
        "SELECT COUNT(*) FROM Sale WHERE catalogFingerprint IS NOT NULL OR catalogFingerprintVersion IS NOT NULL",
    )).scalar_one()
    if used:
        raise RuntimeError("Catalog meaning history cannot be discarded by downgrade")
    op.drop_column("Sale", "catalogFingerprintVersion")
    op.drop_column("Sale", "catalogFingerprint")
