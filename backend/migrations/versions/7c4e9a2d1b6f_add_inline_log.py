"""add inline_searches and inline_choices

Revision ID: 7c4e9a2d1b6f
Revises: e5a7c2f19b30
Create Date: 2026-12-07 15:20:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '7c4e9a2d1b6f'
down_revision: Union[str, Sequence[str], None] = 'e5a7c2f19b30'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table('inline_searches',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(), nullable=False),
    sa.Column('query', sa.String(), nullable=False),
    sa.Column('page_offset', sa.Integer(), nullable=False),
    sa.Column('chat_type', sa.String(), nullable=True),
    sa.Column('results', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('ms', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_inline_searches_user_id'), 'inline_searches', ['user_id'], unique=False)
    op.create_table('inline_choices',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(), nullable=False),
    sa.Column('query', sa.String(), nullable=False),
    sa.Column('result', sa.String(), nullable=False),
    sa.Column('rank', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_inline_choices_user_id'), 'inline_choices', ['user_id'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_inline_choices_user_id'), table_name='inline_choices')
    op.drop_table('inline_choices')
    op.drop_index(op.f('ix_inline_searches_user_id'), table_name='inline_searches')
    op.drop_table('inline_searches')
