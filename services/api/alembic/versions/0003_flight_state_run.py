"""flight_state keyed by (sim day, flight, departure) and stamped with the run

Revision ID: 0003
Revises: 0002

Existing rows were keyed by the bare flight id; those keys never match the new
`<day>:<id>:<HHMM>` keys, so they are inert (flights read as undecided: fail safe). They are
deleted here. Decisions themselves are untouched (append-only).
"""

import sqlalchemy as sa

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DELETE FROM flight_state")
    op.add_column(
        "flight_state",
        sa.Column("run_id", sa.String(length=40), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("flight_state", "run_id")
