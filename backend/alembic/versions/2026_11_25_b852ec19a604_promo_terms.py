"""Allow perpetual promos and retain visual name claims."""

import hashlib

from alembic import op
import sqlalchemy as sa

revision = "b852ec19a604"
down_revision = "a71f09d5c832"
branch_labels = None
depends_on = None

_VISUAL_CHARACTERS = str.maketrans({
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "0", "Р": "P",
    "С": "C", "Т": "T", "У": "Y", "Х": "X", "З": "3", "O": "0",
})


def upgrade() -> None:
    connection = op.get_bind()
    aliases = connection.execute(sa.text("SELECT id, eventId, promoCodeId, normalizedCode FROM PromoCodeAlias ORDER BY id")).all()
    claimed = {}
    fingerprints = []
    for alias in aliases:
        digest = hashlib.sha256(alias.normalizedCode.upper().translate(_VISUAL_CHARACTERS).encode("utf-8")).digest()
        owner = claimed.setdefault((alias.eventId, digest), alias.promoCodeId)
        if owner != alias.promoCodeId:
            raise RuntimeError("Resolve visually confusable promo code claims before upgrading")
        fingerprints.append({"identifier": alias.id, "fingerprint": digest})

    op.add_column("PromoCodeAlias", sa.Column("visualHash", sa.LargeBinary(32).with_variant(sa.BINARY(32), "mysql"), nullable=True))
    if fingerprints:
        connection.execute(sa.text("UPDATE PromoCodeAlias SET visualHash = :fingerprint WHERE id = :identifier"), fingerprints)
    with op.batch_alter_table("PromoCodeAlias") as batch:
        batch.alter_column("visualHash", existing_type=sa.LargeBinary(32).with_variant(sa.BINARY(32), "mysql"), nullable=False)
        batch.create_index("ix_promo_alias_visual", ["eventId", "visualHash"])
    with op.batch_alter_table("PromoCode") as batch:
        batch.alter_column("expiresAt", existing_type=sa.DateTime(), nullable=True)


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT COUNT(*) FROM PromoCode WHERE expiresAt IS NULL")).scalar_one():
        raise RuntimeError("Perpetual promos cannot be converted to expiring promos automatically")
    with op.batch_alter_table("PromoCode") as batch:
        batch.alter_column("expiresAt", existing_type=sa.DateTime(), nullable=False)
    with op.batch_alter_table("PromoCodeAlias") as batch:
        batch.drop_index("ix_promo_alias_visual")
        batch.drop_column("visualHash")
