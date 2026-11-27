"""snapshot seen-decision marker, snapshot created_at index, Postgres append-only trigger

Revision ID: 0002
Revises: 0001

The trigger makes `decisions` append-only inside PostgreSQL itself (UPDATE, DELETE and TRUNCATE
raise), not just in the ORM (safety rule 7). SQLite skips it (the ORM guard still applies).
Downgrade removes the trigger.
"""

import sqlalchemy as sa

import skycheck.store.db as dbm
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "served_snapshots", sa.Column("seen_decision_id", sa.String(length=40), nullable=True)
    )
    op.create_index(
        op.f("ix_served_snapshots_created_at"), "served_snapshots", ["created_at"], unique=False
    )
    dbm.install_append_only(op.get_bind())


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        for stmt in dbm.POSTGRES_APPEND_ONLY_DOWN:
            op.execute(stmt)
    op.drop_index(op.f("ix_served_snapshots_created_at"), table_name="served_snapshots")
    op.drop_column("served_snapshots", "seen_decision_id")
