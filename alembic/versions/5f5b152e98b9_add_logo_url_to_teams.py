"""add logo_url to teams

Revision ID: 5f5b152e98b9
Revises: 76088938f759
Create Date: 2026-12-04 16:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '5f5b152e98b9'
down_revision: Union[str, Sequence[str], None] = '76088938f759'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _team_columns() -> list:
    return [col['name'] for col in sa.inspect(op.get_bind()).get_columns('teams')]


def upgrade() -> None:
    """Add teams.logo_url, unless create_all already added it (as on production)."""
    if 'logo_url' not in _team_columns():
        with op.batch_alter_table('teams', schema=None) as batch_op:
            batch_op.add_column(sa.Column('logo_url', sa.String(), nullable=True))


def downgrade() -> None:
    """Drop teams.logo_url."""
    if 'logo_url' in _team_columns():
        with op.batch_alter_table('teams', schema=None) as batch_op:
            batch_op.drop_column('logo_url')
