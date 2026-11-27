"""flight_state keyed by (sim day, flight, departure) with the decision's data time

Revision ID: 0003
Revises: 0002

Existing rows were keyed by the bare flight id; those keys never match the new
`<day>:<id>:<HHMM>` keys, so they are inert (flights read as undecided: fail safe). They are
deleted here. Decisions themselves are untouched (append-only).
"""

import sqlalchemy as sa

import skycheck.store.db as dbm
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DELETE FROM flight_state")
    op.add_column(
        "flight_state",
        sa.Column("decided_data_at", dbm.UTCDateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("flight_state", "decided_data_at")
