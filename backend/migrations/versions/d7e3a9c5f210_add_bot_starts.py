"""add bot starts

Revision ID: d7e3a9c5f210
Revises: c8d2f4a6b1e3
Create Date: 2026-12-23 23:20:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'd7e3a9c5f210'
down_revision: Union[str, Sequence[str], None] = 'c8d2f4a6b1e3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'bot_starts',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('telegram_id', sa.BigInteger(), nullable=False),
        sa.Column('source', sa.String(), nullable=True),
        sa.Column(
            'created_at', sa.DateTime(), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_bot_starts_telegram_id', 'bot_starts', ['telegram_id'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_bot_starts_telegram_id', table_name='bot_starts')
    op.drop_table('bot_starts')
