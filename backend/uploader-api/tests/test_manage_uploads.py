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
    aborted = await new_upload(user_sub=sub, status="Aborted", created_at=_at(3))
    await new_upload(status="Failed", created_at=_at(4))

    assert await DbUpload.count_unpublished(db, sub) == (1, 2)
    rows = await DbUpload.unpublished(db, sub, limit=20, offset=0)
    assert [row.id for row in rows] == [converting.id, aborted.id, failed.id]


@pytest.mark.asyncio
async def test_unpublished_uploads_come_a_page_at_a_time(db, new_upload):
    first = await new_upload(status="Failed", created_at=_at(0))
    sub = first.user_sub
    second = await new_upload(user_sub=sub, status="Error", created_at=_at(1))
    await new_upload(user_sub=sub, status="Validating", created_at=_at(2))

    rows = await DbUpload.unpublished(db, sub, limit=1, offset=1)

    assert [row.id for row in rows] == [second.id]


@pytest.mark.asyncio
async def test_uploads_still_going_come_before_newer_failures(db, new_upload):
    going = await new_upload(status="Converting", created_at=_at(0))
    sub = going.user_sub
    failed = await new_upload(user_sub=sub, status="Failed", created_at=_at(1))

    rows = await DbUpload.unpublished(db, sub, limit=20, offset=0)

    assert [row.id for row in rows] == [going.id, failed.id]


@pytest.mark.asyncio
async def test_failures_are_listed_on_their_own_newest_first(db, new_upload):
    failed = await new_upload(status="Failed", created_at=_at(0))
    sub = failed.user_sub
    errored = await new_upload(user_sub=sub, status="Error", created_at=_at(1))
    aborted = await new_upload(user_sub=sub, status="Aborted", created_at=_at(2))
    for hours, status in enumerate(("Converting", "Succeeded"), start=3):
        await new_upload(user_sub=sub, status=status, created_at=_at(hours))
    await new_upload(status="Failed", created_at=_at(5))

    rows = await DbUpload.failed(db, sub, limit=20, offset=0)
    second = await DbUpload.failed(db, sub, limit=1, offset=1)

    assert [row.id for row in rows] == [aborted.id, errored.id, failed.id]
    assert [row.id for row in second] == [errored.id]


@pytest.mark.asyncio
async def test_filenames_come_from_the_uploads_behind_items(db, new_upload):
    upload = await new_upload(filename="ward5.tif", status="Succeeded")
    nameless = await new_upload(filename="", status="Succeeded")

    names = await DbUpload.filenames(
        db, [upload.id, nameless.id, "legacy-item-7", str(uuid.uuid4())]
    )

    # Ingested Items have no upload row, and ids that are not UUIDs are fine.
    # An upload with no filename still says the Item came through one.
    assert names == {upload.id: "ward5.tif", nameless.id: None}


@pytest.mark.asyncio
async def test_no_ids_is_no_query(db):
    assert await DbUpload.filenames(db, []) == {}


@pytest.mark.asyncio
async def test_only_a_published_upload_reaches_anyone_but_its_uploader(db, new_upload):
    """Whether it failed is its uploader's alone; the route checks the rest."""
    published = await new_upload(status="Succeeded")
    failed = await new_upload(status="Failed")

    assert (await DbUpload.get_visible(db, published.id, "hotosm|other")).id == (
        published.id
    )
    assert await DbUpload.get_visible(db, failed.id, "hotosm|other") is None
    assert (await DbUpload.get_visible(db, failed.id, failed.user_sub)).id == failed.id
