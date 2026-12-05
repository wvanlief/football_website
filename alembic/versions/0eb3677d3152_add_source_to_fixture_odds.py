"""add source to fixture_odds

Revision ID: 0eb3677d3152
Revises: 5f5b152e98b9
Create Date: 2026-12-04 12:00:00.000000

Marks each odds row as "bookmaker" (The Odds API) or "elo_model"
(calculate_default_odds), so ELO recalculation can stop overwriting real
prices and readers can prefer them.

Existing rows start as "elo_model". A row that calculate_default_odds cannot
have produced is backfilled as "bookmaker". That function always prices the
draw at 4.2 (1.05 / 0.25), and its implied probabilities sum to at most 1.0.
A bookmaker's 1X2 prices carry a margin, so theirs sum to more than 1.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0eb3677d3152'
down_revision: Union[str, Sequence[str], None] = '5f5b152e98b9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add fixture_odds.source and label rows that are not model output."""
    conn = op.get_bind()
    columns = [col['name'] for col in sa.inspect(conn).get_columns('fixture_odds')]
    if 'source' in columns:
        return
    with op.batch_alter_table('fixture_odds', schema=None) as batch_op:
        batch_op.add_column(
            sa.Column('source', sa.String(), nullable=False, server_default='elo_model')
        )
    op.execute(
        "UPDATE fixture_odds SET source = 'bookmaker' "
        "WHERE NOT ("
        "ABS(odds_draw - 4.2) < 0.001 "
        "AND 1.0 / NULLIF(odds_home, 0) + 1.0 / NULLIF(odds_draw, 0) "
        "+ 1.0 / NULLIF(odds_away, 0) <= 1.005"
        ")"
    )


def downgrade() -> None:
    """Drop fixture_odds.source."""
    conn = op.get_bind()
    columns = [col['name'] for col in sa.inspect(conn).get_columns('fixture_odds')]
    if 'source' in columns:
        with op.batch_alter_table('fixture_odds', schema=None) as batch_op:
            batch_op.drop_column('source')
