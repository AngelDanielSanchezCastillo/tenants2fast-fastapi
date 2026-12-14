"""users: add department_id, drop legacy position/department.

The tenant ``users`` row now stores a ``department_id`` (owned by the host app;
no FK is declared here to keep the package decoupled from the app's
``departments`` table). The legacy free-text ``position``/``department`` columns
are removed.

Revision ID: d4e5f6a7b8c9
Revises: c1d2e3f4a5b6
Create Date: 2026-12-14
"""

import sqlalchemy as sa
from alembic import op

revision = "d4e5f6a7b8c9"
down_revision = "c1d2e3f4a5b6"
branch_labels = None
depends_on = None


def _user_columns() -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {c["name"] for c in inspector.get_columns("users")}


def upgrade() -> None:
    cols = _user_columns()
    with op.batch_alter_table("users") as batch_op:
        if "department_id" not in cols:
            batch_op.add_column(sa.Column("department_id", sa.Uuid(), nullable=True))
        if "position" in cols:
            batch_op.drop_column("position")
        if "department" in cols:
            batch_op.drop_column("department")
    if "department_id" not in cols:
        op.create_index(
            "ix_users_department_id", "users", ["department_id"], unique=False
        )


def downgrade() -> None:
    cols = _user_columns()
    if "department_id" in cols:
        op.drop_index("ix_users_department_id", table_name="users")
    with op.batch_alter_table("users") as batch_op:
        if "department_id" in cols:
            batch_op.drop_column("department_id")
        if "position" not in cols:
            batch_op.add_column(sa.Column("position", sa.String(), nullable=True))
        if "department" not in cols:
            batch_op.add_column(sa.Column("department", sa.String(), nullable=True))
