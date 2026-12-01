"""uuid_v7 + soft-delete for tenant RBAC tables

Revision ID: a1b2c3d4e5f6
Revises: 0001
Create Date: 2026-11-23

Migrates every tenant-plane table from BigInteger to UUID v7 and replaces
is_active with SoftDeleteMixin (deleted_at + deleted_by):

- categories, roles, routes, users, permissions (core)
- role_users, permission_roles, permission_routes, permission_users (assignments)

Two-phase, FK-safe:
1. prepare PKs for every table (add id_uuid + backfill, keep old integer id)
2. prepare FKs (add <fk>_uuid + join-backfill via parent.id_uuid / old int id)
3. finalize: drop child FK constraints → swap PKs → swap FKs → recreate
   constraints/indexes → recreate the permission_roles UNIQUE constraint

The tenant-local ``users.auth_user_id`` references the auth ``users.id``
(external DB, already UUID): it is converted by reading the persistent
``_uuid_migration_user_map`` table from the auth DB (created by oauth2fast,
never dropped after tenants2fast-auth 7f8a9b2c3d4e was fixed). A second
sync connection to the auth DB pulls the mapping, which is loaded into a
temp table in the tenant DB, and then used to backfill ``auth_user_id_uuid``
before the swap. When the map does not exist (fresh install or no prior
users), the column is converted as nullable with no backfill — same as
before but now with the correct link preserved for upgraded tenants.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from pgsqlasync2fast_fastapi.migration_helpers import (
    add_soft_delete_columns_alembic,
    dedupe_unique_columns_alembic,
    finalize_uuid_alembic,
    prepare_fk_uuid_alembic,
    prepare_pk_uuid_alembic,
)


# revision identifiers, used by Alembic.
revision: str = 'a1b2c3d4e5f6'
down_revision: Union[str, Sequence[str]] = '0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# Tables that carry is_active (replaced by soft-delete).
_IS_ACTIVE_TABLES = ("users", "roles", "permissions")

# All tenant RBAC tables (core + assignments), parents before children.
_ALL_TABLES = (
    "categories",
    "roles",
    "routes",
    "users",
    "permissions",
    "role_users",
    "permission_roles",
    "permission_routes",
    "permission_users",
)

# (child_table, fk_column, parent_table)
_FK_RELATIONS = (
    ("permissions", "permission_category_id", "categories"),
    ("role_users", "user_id", "users"),
    ("role_users", "role_id", "roles"),
    ("permission_roles", "role_id", "roles"),
    ("permission_roles", "permission_id", "permissions"),
    ("permission_routes", "permission_id", "permissions"),
    ("permission_routes", "route_id", "routes"),
    ("permission_users", "user_id", "users"),
    ("permission_users", "permission_id", "permissions"),
)

#: Audit columns are plain nullable columns (not PK/FK, not unique).
_AUDIT_COLUMNS = ("created_by", "updated_by")


def _convert_audit_column(table_name: str, column_name: str) -> None:
    """Convert a nullable, non-unique BigInt audit column to UUID.

    Old integer values point to the auth database's user space and cannot be
    mapped locally; they are dropped (NULL backfill). Offline-safe.
    """
    temp_name = f"{column_name}_uuid"
    index_name = f"ix_{table_name}_{column_name}"

    op.add_column(table_name, sa.Column(temp_name, sa.Uuid(), nullable=True))
    op.drop_index(index_name, table_name=table_name, if_exists=True)
    op.drop_column(table_name, column_name)
    op.alter_column(table_name, temp_name, new_column_name=column_name)
    op.create_index(index_name, table_name, [column_name], unique=False)


def _backfill_auth_user_id_from_map(op_obj) -> None:
    """Backfill ``users.auth_user_id_uuid`` from the auth DB migration map.

    ``_uuid_migration_user_map`` lives in the auth DB (created by oauth2fast,
    no longer dropped by tenant2fast-auth). This function opens a second sync
    connection to the auth DB, reads the mapping, and writes it into a temp
    table on the tenant DB so the subsequent swap can keep the values.

    Offline-safe (no bind required): the auth DB read is wrapped in a
    ``try/except`` — when the auth DB is unreachable or the map does not exist
    (fresh install), the column is converted as nullable with no backfill.
    """
    import logging

    logger = logging.getLogger(__name__)

    # Add the target UUID column now (before the backfill) so we have
    # somewhere to write the values. convert_unique_column_to_uuid_alembic
    # would add it too, so we replicate the rest of its logic manually.
    op_obj.add_column("users", sa.Column("auth_user_id_uuid", sa.Uuid(), nullable=True))

    try:
        from pgsqlasync2fast_fastapi.connection import get_manager

        manager = get_manager()
        auth_url = manager.config.get_connection_url("auth")
    except Exception as exc:
        logger.warning(
            "auth_user_id backfill skipped (cannot resolve auth URL): %s", exc
        )
        return

    # Convert async URL to sync for psycopg2 (Alembic runs sync).
    sync_url = auth_url.replace("+asyncpg", "+psycopg2")

    try:
        import psycopg2  # noqa: F401 — probe for availability
        sync_engine = sa.create_engine(sync_url)
    except ImportError:
        logger.warning(
            "auth_user_id backfill skipped (psycopg2 not installed)"
        )
        return
    except Exception as exc:
        logger.warning(
            "auth_user_id backfill skipped (cannot connect to auth DB): %s", exc
        )
        return

    try:
        with sync_engine.connect() as conn:
            result = conn.execute(
                sa.text(
                    "SELECT old_id, new_uuid FROM _uuid_migration_user_map "
                    "ORDER BY old_id"
                )
            )
            mapping = list(result.fetchall())
    except Exception as exc:
        logger.warning(
            "auth_user_id backfill skipped (map unread from auth DB): %s", exc
        )
        sync_engine.dispose()
        return
    finally:
        sync_engine.dispose()

    if not mapping:
        logger.info(
            "auth_user_id backfill: map exists but is empty (fresh auth DB)"
        )
        return

    # Load the mapping into a tenant-local temp table so the UPDATE can run
    # on the tenant connection via op.execute (no cross-DB join needed).
    op_obj.execute("DROP TABLE IF EXISTS _auth_user_map")
    op_obj.execute(
        "CREATE TEMP TABLE _auth_user_map "
        "(old_id BIGINT PRIMARY KEY, new_uuid UUID NOT NULL)"
    )
    if mapping:
        values_sql = ", ".join(
            f"({old_id}, '{new_uuid}')" for old_id, new_uuid in mapping
        )
        op_obj.execute(
            f"INSERT INTO _auth_user_map (old_id, new_uuid) VALUES {values_sql}"
        )

    op_obj.execute(
        """
        UPDATE users
        SET auth_user_id_uuid = m.new_uuid
        FROM _auth_user_map AS m
        WHERE m.old_id = users.auth_user_id
          AND users.auth_user_id_uuid IS NULL
        """
    )
    op_obj.execute("DROP TABLE IF EXISTS _auth_user_map")

    backfilled = sum(1 for _ in mapping)
    logger.info(
        "auth_user_id backfill: %d mapping entries loaded, backfill applied",
        backfilled,
    )


def _convert_auth_user_id_to_uuid(op_obj) -> None:
    """Convert ``users.auth_user_id`` from BigInteger to UUID.

    :func:`_backfill_auth_user_id_from_map` always adds ``auth_user_id_uuid``
    (backfilled when the auth map was reachable, empty otherwise). This
    function drops the old column + index and renames the UUID column.
    Offline-safe: no introspection queries required.
    """
    index_name = op_obj.f("ix_users_auth_user_id")

    op_obj.drop_index(index_name, table_name="users", if_exists=True)
    op_obj.drop_column("users", "auth_user_id")
    op_obj.alter_column(
        "users", "auth_user_id_uuid", new_column_name="auth_user_id"
    )
    op_obj.create_index(index_name, "users", ["auth_user_id"], unique=True)


def _dedupe_unique_catalogs() -> None:
    """Collapse drifted duplicates in the tenant RBAC unique-name catalogs.

    Duplicate keys behind a valid-looking unique index make the later non-HOT
    ``UPDATE`` (PK swap) abort when PostgreSQL re-validates the index. The
    dependents below are plain FKs, so repointing is unambiguous.

    ``users.auth_user_id`` is intentionally not repaired: it is the external
    identity link; a duplicate there needs a human decision, not a silent merge.
    """
    dedupe_unique_columns_alembic(
        op,
        "categories",
        ("name",),
        index_name="ix_categories_name",
        dependents=[("permissions", "permission_category_id", ())],
    )
    dedupe_unique_columns_alembic(
        op,
        "roles",
        ("name",),
        index_name="ix_roles_name",
        dependents=[
            ("role_users", "role_id", ("user_id",)),
            ("permission_roles", "role_id", ("permission_id",)),
        ],
    )
    dedupe_unique_columns_alembic(
        op,
        "permissions",
        ("name",),
        index_name="ix_permissions_name",
        dependents=[
            ("permission_roles", "permission_id", ("role_id",)),
            ("permission_routes", "permission_id", ("route_id",)),
            ("permission_users", "permission_id", ("user_id",)),
        ],
    )


def upgrade() -> None:
    """Upgrade schema: bigint → UUID + soft-delete (two-phase, FK-safe)."""
    # Duplicate catalog keys make the PK conversion abort on the unique-index
    # re-validation; collapse them first.
    _dedupe_unique_catalogs()

    # --- Soft-delete columns + drop is_active -----------------------------
    for table in _ALL_TABLES:
        add_soft_delete_columns_alembic(op, table)
    for table in _IS_ACTIVE_TABLES:
        op.drop_column(table, 'is_active')

    # --- Audit columns: BigInt -> UUID (nullable, non-unique) -------------
    for table in _ALL_TABLES:
        for column in _AUDIT_COLUMNS:
            _convert_audit_column(table, column)

    # --- Phase 1: prepare PKs and FKs (old integer columns kept) ----------
    for table in _ALL_TABLES:
        prepare_pk_uuid_alembic(op, table)

    # permissions.permission_category_id is nullable in the baseline model.
    prepare_fk_uuid_alembic(
        op, "permissions", "permission_category_id", "categories", nullable=True
    )
    for child, fk_column, parent in _FK_RELATIONS:
        if child == "permissions" and fk_column == "permission_category_id":
            continue  # already prepared (nullable) above
        prepare_fk_uuid_alembic(op, child, fk_column, parent, nullable=False)

    # users.auth_user_id → external auth users.id: backfill from the auth DB
    # migration map (cross-DB) when the map exists, then convert the column.
    _backfill_auth_user_id_from_map(op)
    _convert_auth_user_id_to_uuid(op)

    # --- Phase 2: finalize swap (FK-safe order) ---------------------------
    finalize_uuid_alembic(
        op,
        pk_tables=_ALL_TABLES,
        fk_relations=_FK_RELATIONS,
        unique_constraints=[
            ("permission_roles", "uq_permission_roles_role_permission", ("role_id", "permission_id")),
        ],
    )


def downgrade() -> None:
    """Downgrade schema: not supported (destructive)."""
    raise NotImplementedError(
        "Downgrade not supported: UUID→BigInteger is destructive. "
        "Rebuild the database instead."
    )
