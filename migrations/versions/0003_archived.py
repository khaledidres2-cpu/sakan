"""حذف الشقق والغرف والسراير بالإخفاء مع حفظ سجلها"""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

TABLES = ("apartments", "rooms", "beds")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column(
            "archived", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    for table in TABLES:
        with op.batch_alter_table(table) as batch:
            batch.drop_column("archived")
