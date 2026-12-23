"""رحلة المستأجر: بيانات أوسع، رسوم، إلغاء دفعة، نقل، إشعار خروج، تصفية"""
import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tenants", sa.Column("nationality", sa.String(60), nullable=True))
    op.add_column("tenants", sa.Column("id_expiry", sa.Date(), nullable=True))
    op.add_column("tenants", sa.Column("emergency_contact", sa.String(150), nullable=True))
    op.add_column("tenants", sa.Column(
        "archived", sa.Boolean(), nullable=False, server_default=sa.false()))

    with op.batch_alter_table("contracts") as batch:
        batch.add_column(sa.Column("planned_end", sa.Date(), nullable=True))
        batch.add_column(sa.Column("previous_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("contracts_previous_id_fkey", "contracts", ["previous_id"], ["id"])

    op.create_table(
        "settlements",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("contract_id", sa.Integer(), sa.ForeignKey("contracts.id"), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column("deposit", sa.Float(), nullable=False),
        sa.Column("credit", sa.Float(), nullable=False),
        sa.Column("owed", sa.Float(), nullable=False),
        sa.Column("damages", sa.Float(), nullable=False),
        sa.Column("damages_reason", sa.String(200), nullable=False),
        sa.Column("refund", sa.Float(), nullable=False),
        sa.Column("still_owed", sa.Float(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("voided_at", sa.DateTime(), nullable=True),
    )
    op.create_table(
        "charges",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("contract_id", sa.Integer(), sa.ForeignKey("contracts.id"), nullable=False),
        sa.Column("settlement_id", sa.Integer(), sa.ForeignKey("settlements.id"), nullable=True),
        sa.Column("month", sa.String(7), nullable=False),
        sa.Column("amount", sa.Float(), nullable=False),
        sa.Column("reason", sa.String(200), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("voided_at", sa.DateTime(), nullable=True),
    )
    with op.batch_alter_table("payments") as batch:
        batch.add_column(sa.Column("settlement_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("voided_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("void_reason", sa.String(200), nullable=True))
        batch.create_foreign_key(
            "payments_settlement_id_fkey", "settlements", ["settlement_id"], ["id"])


def downgrade() -> None:
    with op.batch_alter_table("payments") as batch:
        batch.drop_constraint("payments_settlement_id_fkey", type_="foreignkey")
        for column in ("settlement_id", "voided_at", "void_reason"):
            batch.drop_column(column)
    op.drop_table("charges")
    op.drop_table("settlements")
    with op.batch_alter_table("contracts") as batch:
        batch.drop_constraint("contracts_previous_id_fkey", type_="foreignkey")
        batch.drop_column("previous_id")
        batch.drop_column("planned_end")
    with op.batch_alter_table("tenants") as batch:
        for column in ("nationality", "id_expiry", "emergency_contact", "archived"):
            batch.drop_column(column)
