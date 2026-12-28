"""make home and away team ids nullable in fixtures

Revision ID: 4375071e371a
Revises: 7fa565bb1f2c
Create Date: 2026-06-30 13:03:59.695227

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '4375071e371a'
down_revision: Union[str, Sequence[str], None] = '7fa565bb1f2c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Make home_team_id and away_team_id nullable on Postgres and SQLite
    with op.batch_alter_table('fixtures') as batch_op:
        batch_op.alter_column('home_team_id', existing_type=sa.Integer(), nullable=True)
        batch_op.alter_column('away_team_id', existing_type=sa.Integer(), nullable=True)


def _refuse_if_a_team_is_missing() -> None:
    """A fixture that still waits for a team has no value for the NOT NULL rule restored below."""
    if op.get_context().as_sql:
        return  # `--sql` only prints the statements; there are no rows to count.
    count = op.get_bind().execute(sa.text(
        "SELECT COUNT(*) FROM fixtures WHERE home_team_id IS NULL OR away_team_id IS NULL"
    )).scalar_one()
    if count:
        raise RuntimeError(
            f"Cannot downgrade revision {revision}: {count} row(s) in fixtures have no home or away team, "
            "and the older schema requires both. This revision was not downgraded. "
            "Restore a backup from before the upgrade instead, or give those fixtures their teams first."
        )


def downgrade() -> None:
    _refuse_if_a_team_is_missing()
    # Make home_team_id and away_team_id not nullable (if reverting)
    with op.batch_alter_table('fixtures') as batch_op:
        batch_op.alter_column('home_team_id', existing_type=sa.Integer(), nullable=False)
        batch_op.alter_column('away_team_id', existing_type=sa.Integer(), nullable=False)

