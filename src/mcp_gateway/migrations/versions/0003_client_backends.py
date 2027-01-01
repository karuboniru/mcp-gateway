"""Persist the backend selection for each user and OAuth client."""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE client_backends (
            subject TEXT NOT NULL,
            client_id TEXT NOT NULL,
            selection BLOB NOT NULL,
            PRIMARY KEY (subject, client_id)
        )
    """)


def downgrade() -> None:
    op.drop_table("client_backends")
