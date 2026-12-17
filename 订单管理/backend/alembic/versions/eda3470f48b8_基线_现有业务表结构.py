"""基线：现有业务表结构

Revision ID: eda3470f48b8
Revises: c4772b010bbd
Create Date: 2026-12-17 11:14:26.370315

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'eda3470f48b8'
down_revision: Union[str, Sequence[str], None] = 'c4772b010bbd'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
