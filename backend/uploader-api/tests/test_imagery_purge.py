"""Purging imagery: the Item, then the files under the upload's own prefix."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.db.models import DbImageryChange, DbUpload
from app.imagery import purge
from app.uploads import pgstac, s3

_REASON = "Shows people's faces."


@pytest.fixture
def removed(monkeypatch) -> dict:
    """Fake pgstac and the bucket; returns what the purge asked them to remove."""
    calls = {
        "items": [],
        "prefixes": [],
        "stored": True,
        # Item ids an admin undeleted before the purge reached them.
        "undeleted": set(),
        # How many bucket deletes fail before they start working.
        "bucket_failures": 0,
        "expired_by": [],
    }

    async def delete_item(item_id, *, expired_by=None):
        calls["expired_by"].append(expired_by)
        if item_id in calls["undeleted"]:
            raise pgstac.ItemChanged("expires")
        calls["items"].append(item_id)
        return calls["stored"]

    def delete_prefix(prefix):
        calls["prefixes"].append(prefix)
        if calls["bucket_failures"]:
            calls["bucket_failures"] -= 1
            raise RuntimeError("AccessDenied")
        return 4

    monkeypatch.setattr(pgstac, "delete_item", delete_item)
    monkeypatch.setattr(s3, "delete_prefix", delete_prefix)
    return calls


async def _history(db, item_id: str) -> list[tuple]:
    async with db.cursor() as cur:
        await cur.execute(
            "SELECT field, actor_sub, reason FROM imagery_changes "
            "WHERE item_id = %s ORDER BY id;",
            [item_id],
        )
        return await cur.fetchall()


@pytest.mark.asyncio
async def test_a_purge_removes_the_item_then_the_upload_folder(db, new_upload, removed):
    upload = await new_upload(status="Succeeded")

    count = await purge.purge(db, upload.id, actor_sub="hotosm|admin", reason=_REASON)

    assert count == 4
    assert removed["items"] == [upload.id]
    assert removed["prefixes"] == [f"u-test/{upload.id}/"]
    purged = await DbUpload.one(db, upload.id)
    assert purged.purged_at is not None
    # Manage shows it as when the upload finished.
    assert purged.updated_at == upload.updated_at
    assert await _history(db, upload.id) == [("item", "hotosm|admin", _REASON)]


@pytest.mark.asyncio
async def test_running_a_purge_again_finishes_it_without_a_second_record(
    db, new_upload, removed
):
    upload = await new_upload(status="Succeeded")
    await purge.purge(db, upload.id, actor_sub="hotosm|admin", reason=_REASON)
    first = (await DbUpload.one(db, upload.id)).purged_at
    removed["stored"] = False

    await purge.purge(db, upload.id, actor_sub="hotosm|admin", reason=_REASON)

    assert removed["prefixes"] == [f"u-test/{upload.id}/"] * 2
    assert (await DbUpload.one(db, upload.id)).purged_at == first
    assert len(await _history(db, upload.id)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["Initiated", "Processing", "Registering"])
async def test_an_upload_still_in_flight_is_left_alone(db, new_upload, removed, status):
    upload = await new_upload(status=status)

    with pytest.raises(purge.PurgeError, match="Wait until it finishes"):
        await purge.purge(db, upload.id, actor_sub="hotosm|admin", reason=_REASON)

    assert removed["items"] == removed["prefixes"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("upload_id", ["not-a-uuid", str(uuid.uuid4())])
async def test_an_unknown_upload_is_refused(db, removed, upload_id):
    with pytest.raises(purge.PurgeError):
        await purge.purge(db, upload_id, actor_sub="hotosm|admin", reason=_REASON)

    assert removed["items"] == []


@pytest.mark.asyncio
async def test_a_key_outside_the_upload_folder_deletes_nothing(db, new_upload, removed):
    upload = await new_upload(status="Succeeded", s3_key="o.tif")

    with pytest.raises(purge.PurgeError, match="is not a key of upload"):
        await purge.purge(db, upload.id, actor_sub="hotosm|admin", reason=_REASON)

    assert removed["items"] == removed["prefixes"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "env",
    [
        {"PURGED_BY": "hotosm|admin", "PURGE_REASON": _REASON},
        {"UPLOAD_ID": "x", "PURGE_REASON": _REASON},
        {"UPLOAD_ID": "x", "PURGED_BY": "admin", "PURGE_REASON": _REASON},
        {"UPLOAD_ID": "x", "PURGED_BY": "hotosm|admin", "PURGE_REASON": " "},
    ],
)
async def test_the_command_wants_who_and_why(monkeypatch, env):
    for name in ("UPLOAD_ID", "PURGED_BY", "PURGE_REASON"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(purge.PurgeError, match="records who did it and why"):
        await purge.run()


def test_the_prefix_is_the_upload_folder():
    upload_id = str(uuid.uuid4())

    assert s3.upload_prefix(f"u-abc/{upload_id}/o.tif", upload_id) == (
        f"u-abc/{upload_id}/"
    )


@pytest.mark.parametrize(
    "key",
    [
        "o.tif",
        "/{id}/o.tif",
        "u-abc/{id}/",
        "u-abc/other/o.tif",
        "u-abc/{id}/nested/o.tif",
    ],
)
def test_a_prefix_that_could_cover_other_uploads_is_refused(key):
    upload_id = str(uuid.uuid4())

    with pytest.raises(ValueError, match="is not a key of upload"):
        s3.upload_prefix(key.format(id=upload_id), upload_id)


@pytest.mark.parametrize("prefix", ["", "u-abc/", "u-abc/id", "/u-abc/id/", "a/b/c/"])
def test_deleting_refuses_anything_but_an_upload_folder(prefix):
    with pytest.raises(ValueError, match="refusing to delete"):
        s3.delete_prefix(prefix)


class _FakeBucket:
    def __init__(self, keys: list[str], errors: list[dict] | None = None):
        self.keys = keys
        self.errors = errors or []
        self.deleted: list[list[str]] = []

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def paginate(self, *, Bucket, Prefix, PaginationConfig):  # noqa: N803
        size = PaginationConfig["PageSize"]
        mine = [k for k in self.keys if k.startswith(Prefix)]
        if not mine:
            yield {}
        for start in range(0, len(mine), size):
            yield {"Contents": [{"Key": k} for k in mine[start : start + size]]}

    def delete_objects(self, *, Bucket, Delete):  # noqa: N803
        self.deleted.append([obj["Key"] for obj in Delete["Objects"]])
        return {"Errors": self.errors} if self.errors else {}


def test_every_object_under_the_prefix_goes_in_batches(monkeypatch):
    mine = [f"u-abc/id/{n}.tif" for n in range(1500)]
    bucket = _FakeBucket([*mine, "u-abc/id-2/o.tif", "u-other/id/o.tif"])
    monkeypatch.setattr(s3, "internal_client", lambda: bucket)

    assert s3.delete_prefix("u-abc/id/") == 1500
    assert [len(batch) for batch in bucket.deleted] == [1000, 500]
    assert sum(bucket.deleted, []) == mine


def test_an_empty_folder_deletes_nothing(monkeypatch):
    bucket = _FakeBucket([])
    monkeypatch.setattr(s3, "internal_client", lambda: bucket)

    assert s3.delete_prefix("u-abc/id/") == 0
    assert bucket.deleted == []


def test_objects_the_bucket_would_not_delete_fail_the_purge(monkeypatch):
    bucket = _FakeBucket(
        ["u-abc/id/o.tif"], errors=[{"Code": "AccessDenied", "Message": "No."}]
    )
    monkeypatch.setattr(s3, "internal_client", lambda: bucket)

    with pytest.raises(RuntimeError, match="AccessDenied"):
        s3.delete_prefix("u-abc/id/")


_NOW = datetime(2026, 12, 23, 10, tzinfo=UTC)


@pytest.fixture
def stored(monkeypatch) -> list[tuple[str, str]]:
    """Fake the Items in pgstac that carry `expires`, as `(id, expires)`."""
    items: list[tuple[str, str]] = []

    async def items_with_expires():
        return items

    monkeypatch.setattr(pgstac, "items_with_expires", items_with_expires, raising=False)
    return items


async def _purged_ago(db, upload_id: str, hours: int) -> None:
    async with db.cursor() as cur:
        await cur.execute(
            "UPDATE uploads SET purged_at = %s WHERE id = %s;",
            [_NOW - timedelta(hours=hours), upload_id],
        )


@pytest.mark.asyncio
async def test_only_expired_uploads_are_purged(db, new_upload, removed, stored):
    past = await new_upload(status="Succeeded")
    future = await new_upload(status="Succeeded")
    stored.extend(
        [
            (past.id, "2026-12-22T10:00:00Z"),
            (future.id, "2026-12-24T10:00:00Z"),
            # A provider Item with no upload behind it.
            (str(uuid.uuid4()), "2020-01-01T00:00:00Z"),
        ]
    )

    count = await purge.purge_expired(db, now=_NOW)

    assert count == 1
    assert removed["items"] == [past.id]


@pytest.mark.asyncio
async def test_a_malformed_expires_is_skipped_not_fatal(
    db, new_upload, removed, stored
):
    bad = await new_upload(status="Succeeded")
    good = await new_upload(status="Succeeded")
    stored.extend([(bad.id, "next tuesday"), (good.id, "2026-12-01T00:00:00Z")])

    assert await purge.purge_expired(db, now=_NOW) == 1
    assert removed["items"] == [good.id]


@pytest.mark.asyncio
async def test_an_automatic_purge_is_recorded_as_the_purge_job(
    db, new_upload, removed, stored
):
    upload = await new_upload(status="Succeeded")
    stored.append((upload.id, "2026-12-01T00:00:00Z"))

    await purge.purge_expired(db, now=_NOW)

    assert await _history(db, upload.id) == [
        ("item", "oam|purge", "Grace period ended.")
    ]


@pytest.mark.asyncio
async def test_recently_purged_prefixes_are_cleared_again(
    db, new_upload, removed, stored
):
    recent = await new_upload(status="Succeeded")
    old = await new_upload(status="Succeeded")
    await _purged_ago(db, recent.id, hours=10)
    await _purged_ago(db, old.id, hours=72)

    await purge.purge_expired(db, now=_NOW)

    assert removed["items"] == []
    assert removed["prefixes"] == [f"u-test/{recent.id}/"]


def test_the_command_needs_a_mode(capsys):
    with pytest.raises(SystemExit) as exit_:
        purge.main([])

    assert exit_.value.code == 2
    assert "expired" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_a_purge_that_failed_on_the_bucket_is_finished_by_the_next_run(
    db, new_upload, removed, stored
):
    upload = await new_upload(status="Succeeded")
    stored.append((upload.id, "2026-12-01T00:00:00Z"))
    removed["bucket_failures"] = 1

    with pytest.raises(purge.PurgeFailed):
        await purge.purge_expired(db, now=_NOW)
    # The Item went before the bucket failed, so pgstac no longer lists it.
    stored.clear()
    removed["stored"] = False
    await purge.purge_expired(db, now=_NOW)

    assert removed["prefixes"] == [f"u-test/{upload.id}/"] * 2
    assert (await DbUpload.one(db, upload.id)).purged_at is not None
    assert len(await _history(db, upload.id)) == 1


@pytest.mark.asyncio
async def test_imagery_undeleted_before_the_purge_is_kept(
    db, new_upload, removed, stored
):
    upload = await new_upload(status="Succeeded")
    stored.append((upload.id, "2026-12-01T00:00:00Z"))
    removed["undeleted"].add(upload.id)

    assert await purge.purge_expired(db, now=_NOW) == 0

    assert removed["expired_by"] == [_NOW]
    assert removed["prefixes"] == []
    row = await DbUpload.one(db, upload.id)
    assert row.purge_started_at is None and row.purged_at is None


@pytest.mark.asyncio
async def test_the_purge_record_is_all_or_nothing(db, new_upload, removed, monkeypatch):
    upload = await new_upload(status="Succeeded")

    async def create(*args, **kwargs):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(DbImageryChange, "create", create)

    with pytest.raises(RuntimeError):
        await purge.purge(db, upload.id, actor_sub="hotosm|admin", reason=_REASON)

    assert (await DbUpload.one(db, upload.id)).purged_at is None


def test_the_daily_run_reports_failures_in_its_exit_code(monkeypatch):
    async def run_expired():
        raise purge.PurgeFailed(1)

    monkeypatch.setattr(purge, "run_expired", run_expired)

    assert purge.main(["expired"]) == 1


@pytest.mark.asyncio
async def test_an_admin_purge_that_stopped_part_way_is_finished_before_expiry(
    db, new_upload, removed, stored
):
    """The admin asked for it; the Item has no `expires` to wait for."""
    upload = await new_upload(status="Succeeded")
    await DbUpload.mark_purge_started(db, upload.id)

    assert await purge.purge_expired(db, now=_NOW) == 1

    assert removed["items"] == [upload.id]
    assert removed["expired_by"] == [None]
    assert (await DbUpload.one(db, upload.id)).purged_at is not None
    assert await _history(db, upload.id) == [
        ("item", "oam|purge", purge.PURGE_FINISHED_REASON)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["run", "run_expired"])
async def test_purges_commit_as_they_go(monkeypatch, entrypoint):
    """Otherwise a failure rolls back the mark that a purge began, after the
    Item is gone, and nothing would ever finish it."""
    opened = {}

    class _Db:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def connect(*args, **kwargs):
        opened.update(kwargs)
        return _Db()

    async def nothing(*args, **kwargs):
        return 0

    monkeypatch.setattr(purge.AsyncConnection, "connect", connect)
    monkeypatch.setattr(purge, "purge", nothing)
    monkeypatch.setattr(purge, "purge_expired", nothing)
    monkeypatch.setenv("UPLOAD_ID", str(uuid.uuid4()))
    monkeypatch.setenv("PURGED_BY", "hotosm|admin")
    monkeypatch.setenv("PURGE_REASON", _REASON)

    await getattr(purge, entrypoint)()

    assert opened.get("autocommit") is True
