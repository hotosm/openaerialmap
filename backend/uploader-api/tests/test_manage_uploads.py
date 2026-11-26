"""Which uploads the Manage page lists before they are published imagery."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.db.models import DbUpload

_START = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)


def _at(hours: int) -> datetime:
    # NOW() is fixed within the test's transaction, so order needs real times.
    return _START + timedelta(hours=hours)


@pytest.mark.asyncio
async def test_manage_lists_what_is_not_published_newest_first(db, new_upload):
    failed = await new_upload(status="Failed", created_at=_at(0))
    sub = failed.user_sub
    converting = await new_upload(user_sub=sub, status="Converting", created_at=_at(1))
    await new_upload(user_sub=sub, status="Succeeded", created_at=_at(2))
    await new_upload(user_sub=sub, status="Aborted", created_at=_at(3))
    await new_upload(status="Failed", created_at=_at(4))

    assert await DbUpload.count_unpublished(db, sub) == 2
    rows = await DbUpload.unpublished(db, sub, limit=20, offset=0)
    assert [row.id for row in rows] == [converting.id, failed.id]


@pytest.mark.asyncio
async def test_unpublished_uploads_come_a_page_at_a_time(db, new_upload):
    first = await new_upload(status="Failed", created_at=_at(0))
    sub = first.user_sub
    second = await new_upload(user_sub=sub, status="Error", created_at=_at(1))
    await new_upload(user_sub=sub, status="Validating", created_at=_at(2))

    rows = await DbUpload.unpublished(db, sub, limit=1, offset=1)

    assert [row.id for row in rows] == [second.id]


@pytest.mark.asyncio
async def test_filenames_come_from_the_uploads_behind_items(db, new_upload):
    upload = await new_upload(filename="ward5.tif", status="Succeeded")

    names = await DbUpload.filenames(
        db, [upload.id, "legacy-item-7", str(uuid.uuid4())]
    )

    # Imported Items have no upload row, and ids that are not UUIDs are fine.
    assert names == {upload.id: "ward5.tif"}


@pytest.mark.asyncio
async def test_no_ids_is_no_query(db):
    assert await DbUpload.filenames(db, []) == {}
