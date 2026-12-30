"""add elo_basis to teams

Revision ID: c3a91e5d7b24
Revises: 0eb3677d3152
Create Date: 2026-12-30 12:00:00.000000

Records where a rating comes from: "provider" (ClubElo or eloratings.net) or
"baseline" (a regional estimate).

Nothing recorded this before. Only provider syncs and seeds ever wrote another
number than the default 1500, so any other rating is labelled "provider". A
team at exactly 1500 cannot be told apart from an unrated one. It starts as
"baseline", which claims less, and the next sync that rates it corrects that.

The ratings themselves are left alone, apart from missing ones. The updater
moves baseline teams to their regional value together with the prices and scores
that depend on it (elo.refresh_baselines). Moving them here would make that step
find nothing to do, and leave the old scores in place.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c3a91e5d7b24'
down_revision: Union[str, Sequence[str], None] = '0eb3677d3152'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _team_columns() -> list:
    return [col['name'] for col in sa.inspect(op.get_bind()).get_columns('teams')]


def upgrade() -> None:
    """Add teams.elo_basis and label the ratings that are not the default."""
    if 'elo_basis' in _team_columns():
        return
    with op.batch_alter_table('teams', schema=None) as batch_op:
        batch_op.add_column(
            sa.Column('elo_basis', sa.String(), nullable=False, server_default='baseline')
        )
    op.execute("UPDATE teams SET elo = 1500 WHERE elo IS NULL")
    op.execute("UPDATE teams SET elo_basis = 'provider' WHERE elo <> 1500")


def downgrade() -> None:
    """Drop teams.elo_basis. Estimates return to 1500, the only value older code reads as unrated."""
    if 'elo_basis' in _team_columns():
        op.execute("UPDATE teams SET elo = 1500, form_score = 50.0 WHERE elo_basis = 'baseline'")
        with op.batch_alter_table('teams', schema=None) as batch_op:
            batch_op.drop_column('elo_basis')
