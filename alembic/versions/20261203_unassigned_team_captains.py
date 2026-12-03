"""Allow organizers to keep imported teams until their captains are known."""

from alembic import op
import sqlalchemy as sa

revision = "20261203_unassigned_captains"
down_revision = "20261125_admin_only_cohorts"
branch_labels = None
depends_on = None

CONSTRAINT = "ck_accelerator_team_unassigned_owner"


def upgrade():
    with op.batch_alter_table("accelerator_teams") as batch:
        batch.alter_column("owner_membership_id", existing_type=sa.Integer(), nullable=True)
        batch.add_column(sa.Column("track", sa.String(100), nullable=True))
        batch.create_check_constraint(
            CONSTRAINT,
            "owner_membership_id IS NOT NULL OR (NOT recruiting_open AND project_id IS NULL)",
        )


def downgrade():
    with op.batch_alter_table("accelerator_teams") as batch:
        batch.drop_constraint(CONSTRAINT, type_="check")
        batch.drop_column("track")
        batch.alter_column("owner_membership_id", existing_type=sa.Integer(), nullable=False)
