"""Shared fixtures.

The DB-backed tests need a real PostgreSQL to be worth anything, since
psycopg's adaptation and the database's own locking are what they check.
`just test uploader` provides one; outside that they skip.
"""

import os
import uuid

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from app.auth import auth_deps
from app.db.models import DbUpload, DbUser

# Same vars the app reads, so the compose stack needs no extra setup.
_DSN = os.environ.get("TEST_DB_URL") or (
    "postgresql://{user}:{password}@{host}:{port}/{name}".format(
        user=os.environ.get("DB_USER", "oam"),
        password=os.environ.get("DB_PASSWORD", "oam"),
        host=os.environ.get("DB_HOST", "db"),
        port=os.environ.get("DB_PORT", "5432"),
        name=os.environ.get("DB_NAME", "oam_uploader"),
    )
)


async def _connect() -> AsyncConnection:
    try:
        return await AsyncConnection.connect(_DSN, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"No PostgreSQL available at {_DSN.rsplit('@', 1)[-1]}: {exc}")


@pytest_asyncio.fixture
async def db() -> AsyncConnection:
    """A connection to a real PostgreSQL, or skip the test."""
    conn = await _connect()
    try:
        yield conn
    finally:
        await conn.rollback()
        await conn.close()


@pytest_asyncio.fixture
async def pool() -> AsyncConnectionPool:
    """A real pool, for code that manages its own connections and commits."""
    pool = AsyncConnectionPool(conninfo=_DSN, min_size=1, max_size=4, open=False)
    try:
        try:
            await pool.open(wait=True, timeout=5)
        except Exception as exc:  # noqa: BLE001
            # Skipping still has to close it: an unopened pool keeps workers
            # running, and pytest will not exit while they do.
            pytest.skip(f"No PostgreSQL at {_DSN.rsplit('@', 1)[-1]}: {exc}")
        yield pool
    finally:
        await pool.close()


@pytest_asyncio.fixture
async def second_db() -> AsyncConnection:
    """A second connection: one cannot demonstrate a row lock against itself."""
    conn = await _connect()
    try:
        yield conn
    finally:
        await conn.rollback()
        await conn.close()


@pytest.fixture
def new_upload(db):
    """Insert an upload row with a fresh owner, and return it."""

    async def _create(**fields) -> DbUpload:
        sub = f"test|{uuid.uuid4()}"
        await DbUser.upsert(db, DbUser(sub=sub, username="tester"))
        upload_id = str(uuid.uuid4())
        return await DbUpload.create(
            db,
            DbUpload(
                **{
                    "id": upload_id,
                    "user_sub": sub,
                    "filename": "o.tif",
                    "title": "t",
                    "s3_key": f"u-test/{upload_id}/o.tif",
                    "callback_token": "tok",
                    "status": "Initiated",
                    "dataset_meta": {"title": "t"},
                    **fields,
                }
            ),
        )

    return _create


@pytest.fixture
def admins(monkeypatch):
    """Name the admins' emails, as ADMIN_EMAILS does."""

    def _set(*emails: str) -> None:
        monkeypatch.setattr(auth_deps, "_admin_emails", lambda: list(emails))

    return _set
