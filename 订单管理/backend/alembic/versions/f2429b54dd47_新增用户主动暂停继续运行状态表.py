"""新增用户主动暂停继续运行状态表

Revision ID: f2429b54dd47
Revises: 25bb0b52303b
Create Date: 2026-12-31 17:14:19.785655

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f2429b54dd47'
down_revision: Union[str, Sequence[str], None] = '25bb0b52303b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table('agent_paused_turns'):
        op.create_table('agent_paused_turns',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('tenant_id', sa.String(length=64), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('conversation_id', sa.String(length=64), nullable=False),
        sa.Column('request_id', sa.String(length=64), nullable=False),
        sa.Column('pause_version', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(length=32), nullable=False),
        sa.Column('question', sa.Text(), nullable=False),
        sa.Column('partial_text', sa.Text(), nullable=False),
        sa.Column('completed_rounds', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['conversation_id'], ['agent_conversations.id'], ),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('conversation_id', 'request_id', name='uq_paused_turn_conv_req')
        )
        with op.batch_alter_table('agent_paused_turns', schema=None) as batch_op:
            batch_op.create_index(batch_op.f('ix_agent_paused_turns_conversation_id'), ['conversation_id'], unique=False)
            batch_op.create_index(batch_op.f('ix_agent_paused_turns_request_id'), ['request_id'], unique=False)
            batch_op.create_index(batch_op.f('ix_agent_paused_turns_status'), ['status'], unique=False)
            batch_op.create_index(batch_op.f('ix_agent_paused_turns_tenant_id'), ['tenant_id'], unique=False)
            batch_op.create_index(batch_op.f('ix_agent_paused_turns_updated_at'), ['updated_at'], unique=False)
            batch_op.create_index(batch_op.f('ix_agent_paused_turns_user_id'), ['user_id'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table('agent_paused_turns'):
        with op.batch_alter_table('agent_paused_turns', schema=None) as batch_op:
            batch_op.drop_index(batch_op.f('ix_agent_paused_turns_user_id'))
            batch_op.drop_index(batch_op.f('ix_agent_paused_turns_updated_at'))
            batch_op.drop_index(batch_op.f('ix_agent_paused_turns_tenant_id'))
            batch_op.drop_index(batch_op.f('ix_agent_paused_turns_status'))
            batch_op.drop_index(batch_op.f('ix_agent_paused_turns_request_id'))
            batch_op.drop_index(batch_op.f('ix_agent_paused_turns_conversation_id'))

        op.drop_table('agent_paused_turns')
