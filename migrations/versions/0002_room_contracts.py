"""عقد الغرفة الكاملة: العقد إما لسرير أو لغرفة"""
import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("contracts") as batch:
        batch.alter_column("bed_id", existing_type=sa.Integer(), nullable=True)
        batch.add_column(sa.Column("room_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("contracts_room_id_fkey", "rooms", ["room_id"], ["id"])
        batch.create_check_constraint(
            "contracts_bed_or_room", "(bed_id IS NULL) <> (room_id IS NULL)")


def downgrade() -> None:
    with op.batch_alter_table("contracts") as batch:
        batch.drop_constraint("contracts_bed_or_room", type_="check")
        batch.drop_constraint("contracts_room_id_fkey", type_="foreignkey")
        batch.drop_column("room_id")
        batch.alter_column("bed_id", existing_type=sa.Integer(), nullable=False)
