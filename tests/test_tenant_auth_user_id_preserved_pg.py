"""Cross-DB regression: tenant users.auth_user_id preserved across UUID migration.

Verifies the fix for the bug where ``users.auth_user_id`` was lost (set to NULL)
when the tenant2fast-rbac UUID migration ran on a tenant DB with pre-existing
users. The fix reads ``_uuid_migration_user_map`` from the auth DB via a second
sync connection and backfills ``auth_user_id_uuid`` before the column swap.

Requires two disposable PostgreSQL databases:

    PG_TEST_AUTH_URL=postgresql+asyncpg://user:pass@host:5432/auth_test \\
    PG_TEST_TENANT_URL=postgresql+asyncpg://user:pass@host:5432/tenant_test \\
        uv run pytest tests/test_tenant_auth_user_id_preserved_pg.py -v

Both schemas are dropped and recreated.
"""

from __future__ import annotations

import asyncio
import os

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

AUTH_URL = os.getenv("PG_TEST_AUTH_URL")
TENANT_URL = os.getenv("PG_TEST_TENANT_URL")

pytestmark = pytest.mark.skipif(
    not (AUTH_URL and TENANT_URL),
    reason="PG_TEST_AUTH_URL and PG_TEST_TENANT_URL required",
)


def _config(url: str, script_location: str, version_table: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", script_location)
    cfg.set_main_option("sqlalchemy.url", url)
    cfg.set_main_option("version_table", version_table)
    return cfg


async def _reset_db(url: str) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
    finally:
        await engine.dispose()


async def _setup_auth_db_with_map() -> None:
    """Create the auth DB schema and populate the migration map."""
    engine = create_async_engine(AUTH_URL)
    try:
        # Run oauth2fast up to the UUID migration (creates the map).
        oauth_cfg = _config(
            AUTH_URL,
            "oauth2fast_fastapi:migrations/oauth",
            "alembic_version_oauth",
        )
        command.upgrade(oauth_cfg, "45b786644a86")  # integer baseline

        async with engine.begin() as conn:
            # Insert a user with integer id.
            await conn.execute(
                text(
                    "INSERT INTO users "
                    "(id, created_at, updated_at, name, email, password, is_verified) "
                    "VALUES (42, now(), now(), 'Test User', 'test@example.com', 'x', true)"
                )
            )

        command.upgrade(oauth_cfg, "head")  # creates _uuid_migration_user_map

        # Verify the map exists and has the mapping.
        async with engine.connect() as conn:
            mapping = (
                await conn.execute(
                    text(
                        "SELECT old_id, new_uuid FROM _uuid_migration_user_map "
                        "WHERE old_id = 42"
                    )
                )
            ).fetchone()
            assert mapping is not None, "map should contain old_id=42"
            assert mapping[0] == 42
            new_uuid = mapping[1]
            assert new_uuid is not None
    finally:
        await engine.dispose()


async def _setup_tenant_db_with_users() -> None:
    """Create the tenant DB schema at baseline and insert users with integer auth_user_id."""
    engine = create_async_engine(TENANT_URL)
    try:
        rbac_cfg = _config(
            TENANT_URL,
            "tenant2fast_fastapi:migrations/tenant2fast-rbac",
            "alembic_version_tenant_rbac",
        )
        command.upgrade(rbac_cfg, "0001")  # integer baseline

        async with engine.begin() as conn:
            # Insert a user with integer auth_user_id referencing the auth DB user.
            await conn.execute(
                text(
                    "INSERT INTO users "
                    "(id, created_at, updated_at, name, email, auth_user_id, is_active) "
                    "VALUES (1, now(), now(), 'Tenant User', 'tenant@example.com', 42, true)"
                )
            )
    finally:
        await engine.dispose()


async def _assert_auth_user_id_preserved() -> None:
    """Verify that users.auth_user_id is now UUID and matches the auth DB user."""
    engine = create_async_engine(TENANT_URL)
    try:
        async with engine.connect() as conn:
            # Get the tenant user's auth_user_id (now UUID).
            tenant_auth_user_id = (
                await conn.execute(
                    text("SELECT auth_user_id FROM users WHERE id = id")
                )
            ).scalar_one()

            # Get the auth DB user's UUID id.
            auth_engine = create_async_engine(AUTH_URL)
            try:
                async with auth_engine.connect() as auth_conn:
                    auth_user_id = (
                        await auth_conn.execute(
                            text("SELECT id FROM users WHERE email = 'test@example.com'")
                        )
                    ).scalar_one()
            finally:
                await auth_engine.dispose()

            # They must match.
            assert tenant_auth_user_id == auth_user_id, (
                f"tenant auth_user_id {tenant_auth_user_id} != auth user id {auth_user_id}"
            )

            # Verify the column type is UUID.
            col_type = (
                await conn.execute(
                    text(
                        "SELECT data_type FROM information_schema.columns "
                        "WHERE table_name = 'users' AND column_name = 'auth_user_id'"
                    )
                )
            ).scalar_one()
            assert col_type == "uuid"
    finally:
        await engine.dispose()


def test_tenant_auth_user_id_preserved_across_uuid_migration() -> None:
    """End-to-end: auth DB map + tenant DB upgrade → auth_user_id preserved."""
    # Configure DatabaseSettings so get_manager() can resolve auth URL.
    # This is a test-only setup; in production the app configures this via env vars.
    from pgsqlasync2fast_fastapi.settings import DatabaseSettings

    # Parse the AUTH_URL to extract connection parameters.
    # AUTH_URL is like: postgresql+asyncpg://user:pass@host:5432/db
    import re

    match = re.match(
        r"postgresql\+asyncpg://([^:]+):([^@]+)@([^:]+):(\d+)/(.+)", AUTH_URL
    )
    assert match, f"AUTH_URL format not recognized: {AUTH_URL}"
    auth_user, auth_password, auth_host, auth_port, auth_db = match.groups()

    settings = DatabaseSettings(
        AUTH__HOST=auth_host,
        AUTH__PORT=int(auth_port),
        AUTH__USERNAME=auth_user,
        AUTH__PASSWORD=auth_password,
        AUTH__DATABASE=auth_db,
    )

    # Patch get_manager to use our test settings.
    import pgsqlasync2fast_fastapi.connection as conn_module

    original_get_manager = conn_module.get_manager
    conn_module.get_manager = lambda: conn_module.DatabaseManager(settings)

    try:
        asyncio.run(_reset_db(AUTH_URL))
        asyncio.run(_reset_db(TENANT_URL))

        asyncio.run(_setup_auth_db_with_map())
        asyncio.run(_setup_tenant_db_with_users())

        # Run the tenant rbac migration (this is where the fix applies).
        rbac_cfg = _config(
            TENANT_URL,
            "tenant2fast_fastapi:migrations/tenant2fast-rbac",
            "alembic_version_tenant_rbac",
        )
        command.upgrade(rbac_cfg, "head")

        asyncio.run(_assert_auth_user_id_preserved())
    finally:
        conn_module.get_manager = original_get_manager
