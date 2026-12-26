"""add chat_sessions.inline

Revision ID: f2a9d6c3b817
Revises: e1b6d4f8a930
Create Date: 2026-12-26 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'f2a9d6c3b817'
down_revision: Union[str, Sequence[str], None] = 'e1b6d4f8a930'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'chat_sessions',
        sa.Column('inline', sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('chat_sessions', 'inline')
