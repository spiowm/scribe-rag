"""add users.stickers_enabled

Revision ID: a3f1c8d2e6b4
Revises: 4b7fece4247f
Create Date: 2026-12-20 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'a3f1c8d2e6b4'
down_revision: Union[str, Sequence[str], None] = '4b7fece4247f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'users',
        sa.Column(
            'stickers_enabled', sa.Boolean(), server_default=sa.true(), nullable=False
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('users', 'stickers_enabled')
