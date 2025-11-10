"""Add users and auth_identities tables (post-reset fix)

Revision ID: a1f4f8e1b2a3
Revises: d97303124265
Create Date: 2025-11-04 08:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a1f4f8e1b2a3'
down_revision: Union[str, Sequence[str], None] = 'd97303124265'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Extensions for defaults and search (idempotent)
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto;")

    # users
    op.create_table(
        'users',
        sa.Column('id', sa.dialects.postgresql.UUID(as_uuid=False), primary_key=True, server_default=sa.text('gen_random_uuid()')),
        sa.Column('created_at', sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('updated_at', sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.text('now()')),
    )

    # auth_identities
    op.create_table(
        'auth_identities',
        sa.Column('id', sa.BigInteger(), primary_key=True),
        sa.Column('user_id', sa.dialects.postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column('provider', sa.Text(), nullable=False),
        sa.Column('provider_user_id', sa.Text(), nullable=False),
        sa.Column('email', sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.UniqueConstraint('provider', 'provider_user_id', name='uq_auth_identities_provider_uid'),
    )
    # provider 제한은 애플리케이션 레벨에서 검증 (기존 코드: kakao/google)
    op.create_index('ix_auth_identities_user_id', 'auth_identities', ['user_id'])


def downgrade() -> None:
    op.drop_index('ix_auth_identities_user_id', table_name='auth_identities')
    op.drop_table('auth_identities')
    op.drop_table('users')

