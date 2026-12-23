"""add weekly digest

Revision ID: c8d2f4a6b1e3
Revises: a3f1c8d2e6b4
Create Date: 2026-12-23 22:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'c8d2f4a6b1e3'
down_revision: Union[str, Sequence[str], None] = 'a3f1c8d2e6b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'users',
        sa.Column(
            'digest_enabled', sa.Boolean(), server_default=sa.false(), nullable=False
        ),
    )
    op.add_column(
        'users', sa.Column('digest_sent_at', sa.DateTime(timezone=True), nullable=True)
    )
    # Дефолт — окремим кроком: інакше всі наявні документи отримали б час
    # міграції й перший звіт назвав би новими тисячі старих.
    op.add_column(
        'documents', sa.Column('created_at', sa.DateTime(timezone=True), nullable=True)
    )
    op.alter_column('documents', 'created_at', server_default=sa.func.now())


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('documents', 'created_at')
    op.drop_column('users', 'digest_sent_at')
    op.drop_column('users', 'digest_enabled')
