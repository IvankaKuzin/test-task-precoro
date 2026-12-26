"""create bill_link

Revision ID: a7c31f9d2e48
Revises: 307c790586de
"""
from alembic import op
import sqlalchemy as sa

revision = 'a7c31f9d2e48'
down_revision = '307c790586de'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'bill_link',
        sa.Column('tenant_id', sa.String(), nullable=False),
        sa.Column('invoice_id', sa.Integer(), autoincrement=False, nullable=False),
        sa.Column('xero_invoice_id', sa.String(), nullable=False),
        sa.PrimaryKeyConstraint('tenant_id', 'invoice_id'),
    )


def downgrade() -> None:
    op.drop_table('bill_link')
