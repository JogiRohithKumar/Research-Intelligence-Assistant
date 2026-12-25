"""Add public scholarly metadata TTL cache."""
from alembic import op
import sqlalchemy as sa

revision = "003_scholarly_search_cache"
down_revision = "002_revoked_tokens"
branch_labels = None
depends_on = None

def upgrade():
    # Application startup may already have created this table via create_all.
    if not sa.inspect(op.get_bind()).has_table("scholarly_search_cache"):
        op.create_table("scholarly_search_cache",
                        sa.Column("cache_key", sa.String(64), primary_key=True),
                        sa.Column("payload", sa.Text(), nullable=False),
                        sa.Column("expires_at", sa.Float(), nullable=False))
        op.create_index("ix_scholarly_search_cache_expires_at", "scholarly_search_cache", ["expires_at"])

def downgrade():
    op.drop_table("scholarly_search_cache")
