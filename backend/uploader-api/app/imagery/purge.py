"""Purge imagery for good: its Item from pgstac, then its files from the bucket.

ADR 0012. The Item goes first, so a purge that dies part-way leaves orphaned
files rather than an Item pointing at missing ones, and running it again
finishes the job. Only uploads made through the uploader can be purged: the
files of legacy imagery are not under an upload's prefix.

Two modes, run in the uploader image:

- `python -m app.imagery.purge expired`: what the daily CronJob runs. Purges
  every upload whose Item has an `expires` in the past.
- `python -m app.imagery.purge upload`: an admin purge of one upload, before
  its grace period ends. Until the admin panel exists, a maintainer runs it
  with `UPLOAD_ID`, `PURGED_BY` (their own `provider|id`) and `PURGE_REASON`.
"""

import argparse
import asyncio
import logging
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta

from psycopg import AsyncConnection

from app.blocking import run_blocking
from app.config import settings
from app.db.models import TERMINAL_STATUSES, DbImageryChange, DbUpload
from app.uploads import pgstac, s3

log = logging.getLogger(__name__)

# A purge removes the whole Item rather than one property.
PURGE_FIELD = "item"

PURGE_ACTOR = "oam|purge"
PURGE_REASON = "Grace period ended."
# An admin purge can stop part-way too, so this one does not claim a reason.
PURGE_FINISHED_REASON = "Finished a purge that stopped part-way."

# A tilepack job still running at the purge can write an archive afterwards, so
# the next daily run clears the folder once more.
PURGE_RECHECK_HOURS = 48


class PurgeError(Exception):
    """The upload cannot be purged. The message says why."""


class PurgeFailed(Exception):
    """Some uploads could not be purged; the log says which."""


async def purge(
    db: AsyncConnection,
    upload_id: str,
    *,
    actor_sub: str,
    reason: str | None,
    expired_by: datetime | None = None,
) -> int:
    """Purge an upload's imagery and return how many files were removed.

    With `expired_by`, only imagery whose `expires` has passed by then is
    purged; `pgstac.ItemChanged` otherwise. The caller commits `db`; pgstac and
    the bucket are already changed by then.
    """
    try:
        uuid.UUID(upload_id)
    except ValueError:
        raise PurgeError(f"{upload_id!r} is not an upload id.") from None
    upload = await DbUpload.one(db, upload_id)
    if upload is None:
        raise PurgeError(f"No upload has the id {upload_id}.")
    # A running workflow could write files again after they are deleted.
    if upload.status not in TERMINAL_STATUSES:
        raise PurgeError(
            f"Upload {upload_id} is still {upload.status}. Wait until it finishes."
        )
    try:
        prefix = s3.upload_prefix(upload.s3_key, upload.id)
    except ValueError as err:
        raise PurgeError(str(err)) from err

    # Before anything is deleted: once the Item is gone, this row is the only
    # thing that says the files still have to go.
    await DbUpload.mark_purge_started(db, upload.id)
    try:
        had_item = await pgstac.delete_item(upload.id, expired_by=expired_by)
    except pgstac.ItemChanged:
        if upload.purge_started_at is None:
            await DbUpload.clear_purge_started(db, upload.id)
        raise
    removed = await run_blocking(s3.delete_prefix, prefix)
    # Running it again to finish a purge is not a second purge.
    if upload.purged_at is None:
        async with db.transaction():
            await DbUpload.mark_purged(db, upload.id)
            await DbImageryChange.create(
                db,
                DbImageryChange(
                    item_id=upload.id,
                    field=PURGE_FIELD,
                    actor_sub=actor_sub,
                    reason=reason,
                ),
            )
    log.info(
        "Purged upload %s by %s: Item %s, %s files under %s",
        upload.id,
        actor_sub,
        "deleted" if had_item else "already gone",
        removed,
        prefix,
    )
    return removed


async def purge_expired(db: AsyncConnection, *, now: datetime) -> int:
    """Purge every upload whose Item expired by `now` and return how many.

    Failures are logged and skipped, so one bad upload does not hold up the
    rest; `PurgeFailed` at the end says how many there were.
    """
    failed = 0
    for upload in await DbUpload.purged_since(
        db, now - timedelta(hours=PURGE_RECHECK_HOURS)
    ):
        try:
            prefix = s3.upload_prefix(upload.s3_key, upload.id)
            await run_blocking(s3.delete_prefix, prefix)
        except Exception:
            log.exception("Could not clear the folder of purged upload %s", upload.id)
            failed += 1

    expired = []
    for item_id, value in await pgstac.items_with_expires():
        try:
            expires = datetime.fromisoformat(value)
        except (TypeError, ValueError):
            log.warning("Item %s has an unreadable expires %r; skipped", item_id, value)
            continue
        if expires.tzinfo is None:
            log.warning("Item %s has an expires without a timezone; skipped", item_id)
            continue
        if expires <= now:
            expired.append(item_id)

    # Purges that stopped part-way first: their Items may already be gone, so
    # pgstac no longer lists them.
    uploads = {u.id: u for u in await DbUpload.unfinished_purges(db)}
    for upload in await DbUpload.purgeable(db, expired):
        uploads.setdefault(upload.id, upload)

    purged = 0
    for upload in uploads.values():
        # A purge that began passed its check then, or an admin asked for it;
        # finishing it is not a new decision.
        began = upload.purge_started_at is not None
        try:
            await purge(
                db,
                upload.id,
                actor_sub=PURGE_ACTOR,
                reason=PURGE_FINISHED_REASON if began else PURGE_REASON,
                expired_by=None if began else now,
            )
        except pgstac.ItemChanged:
            log.info("Upload %s lost its expires before its purge; kept", upload.id)
        except Exception:
            log.exception("Could not purge upload %s", upload.id)
            failed += 1
        else:
            purged += 1
    log.info("Purged %s expired uploads, %s failures", purged, failed)
    if failed:
        raise PurgeFailed(failed)
    return purged


async def run() -> None:
    """Run one admin purge from the environment."""
    upload_id = os.environ.get("UPLOAD_ID", "").strip()
    actor_sub = os.environ.get("PURGED_BY", "").strip()
    reason = os.environ.get("PURGE_REASON", "").strip()
    if not upload_id or "|" not in actor_sub or not reason:
        raise PurgeError(
            "Set UPLOAD_ID, PURGED_BY (the admin's account, as `provider|id`) "
            "and PURGE_REASON: an admin purge records who did it and why."
        )
    # Autocommit, so the mark that a purge began survives a failure after it.
    async with await AsyncConnection.connect(settings.DB_URL, autocommit=True) as db:
        await purge(db, upload_id, actor_sub=actor_sub, reason=reason)


async def run_expired() -> None:
    """Purge everything whose grace period has ended."""
    # Autocommit, so each purge is recorded even if a later one fails.
    async with await AsyncConnection.connect(settings.DB_URL, autocommit=True) as db:
        await purge_expired(db, now=datetime.now(UTC))


def main(argv: list[str]) -> int:
    """Run the purge mode named in `argv` and return the exit code."""
    parser = argparse.ArgumentParser(prog="python -m app.imagery.purge")
    parser.add_argument(
        "mode",
        choices=["expired", "upload"],
        help="expired: the daily run. upload: an admin purge of UPLOAD_ID.",
    )
    args = parser.parse_args(argv)
    try:
        asyncio.run(run_expired() if args.mode == "expired" else run())
    except PurgeError as exc:
        log.error("purge: %s", exc)
        return 1
    except PurgeFailed as exc:
        log.error("purge: %s uploads could not be purged", exc)
        return 1
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=settings.LOG_LEVEL, format="%(levelname)s %(message)s")
    sys.exit(main(sys.argv[1:]))
