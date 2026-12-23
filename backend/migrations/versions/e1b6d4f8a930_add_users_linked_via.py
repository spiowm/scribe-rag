"""add users linked_via

Revision ID: e1b6d4f8a930
Revises: d7e3a9c5f210
Create Date: 2026-12-24 01:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'e1b6d4f8a930'
down_revision: Union[str, Sequence[str], None] = 'd7e3a9c5f210'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'users',
        sa.Column('linked_via', sa.String(), server_default='phone', nullable=False),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('users', 'linked_via')
