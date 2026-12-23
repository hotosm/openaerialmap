"""Dataclass models for the user mirror and persisted upload state."""

import logging
import uuid
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Self

from psycopg import AsyncConnection, sql
from psycopg.rows import class_row
from psycopg.types.json import Jsonb

log = logging.getLogger(__name__)

# Owns anonymous uploads
ANONYMOUS_SUB = "custom|anonymous"


class UploadStatus(StrEnum):
    """Every state an upload can be in.

    The workflow template reports these as plain strings; a test checks that
    every step-id it uses appears here.
    """

    INITIATED = "Initiated"
    PROCESSING = "Processing"
    # Fetching (remote source) and Downloading (own bucket) are the same stage
    # reached by the two ingest paths.
    FETCHING = "Fetching"
    DOWNLOADING = "Downloading"
    VALIDATING = "Validating"
    CONVERTING = "Converting"
    UPLOADING = "Uploading"
    REGISTERING = "Registering"
    # Stored, with no processing cluster to hand it to (local development).
    UPLOADED = "Uploaded"
    SUCCEEDED = "Succeeded"
    FAILED = "Failed"
    ERROR = "Error"
    ABORTED = "Aborted"


# Nothing follows these, so they expire the callback token and stop counting
# against the quota. "Uploaded" means stored with no cluster to process it.
# Ordered because `NOT_TERMINAL_SQL` below has to read the same as the
# `uploads_unfinished_idx` predicate, constant for constant.
_TERMINAL_ORDER = (
    UploadStatus.UPLOADED,
    UploadStatus.SUCCEEDED,
    UploadStatus.FAILED,
    UploadStatus.ERROR,
    UploadStatus.ABORTED,
)
TERMINAL_STATUSES = frozenset(_TERMINAL_ORDER)

# Inlined rather than parameterised: Postgres only uses a partial index when it
# can prove the query's predicate implies the index's, and it cannot prove
# anything about an array it will not see until execution.
NOT_TERMINAL_SQL = sql.SQL("status NOT IN ({statuses})").format(
    statuses=sql.SQL(", ").join(sql.Literal(str(s)) for s in _TERMINAL_ORDER)
)

# Declaration order is progress order, so a callback that arrives late cannot
# move an upload backwards.
_RANK = {status: rank for rank, status in enumerate(UploadStatus)}


def status_transition(current: str, new: str) -> tuple[bool, bool]:
    """Return whether to apply the update and expire its callback token."""
    if current in TERMINAL_STATUSES or _RANK.get(new, 0) < _RANK.get(current, 0):
        return False, False
    return True, new in TERMINAL_STATUSES


def _dump(model: Any) -> dict[str, Any]:
    """Dump a dataclass to query parameters, dropping None values.

    Dicts and lists are wrapped in `Jsonb`; psycopg won't adapt a bare dict.
    """
    if is_dataclass(model):
        data = {k: v for k, v in asdict(model).items() if v is not None}
    elif isinstance(model, dict):
        data = {k: v for k, v in model.items() if v is not None}
    else:
        raise TypeError(f"Unsupported model type: {type(model)!r}")
    if not data:
        raise ValueError("Nothing to write.")
    return {k: Jsonb(v) if isinstance(v, dict | list) else v for k, v in data.items()}


@dataclass(slots=True)
class DbUser:
    """Mirror of a shared-auth user."""

    sub: str | None = None  # e.g. "hotosm|1234" or "osm|1234"
    username: str | None = None
    name: str | None = None
    email_address: str | None = None
    profile_img: str | None = None
    is_admin: bool | None = False
    registered_at: datetime | None = None
    last_login_at: datetime | None = None

    @classmethod
    async def one(cls, db: AsyncConnection, sub: str) -> Self:
        """Fetch a single user by `sub`."""
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute("SELECT * FROM users WHERE sub = %(sub)s;", {"sub": sub})
            user = await cur.fetchone()
        if user is None:
            raise KeyError(f"User ({sub}) not found.")
        return user

    @classmethod
    async def upsert(cls, db: AsyncConnection, user_in: Self) -> Self:
        """Insert or update a user on login (keyed on `sub`)."""
        data = _dump(user_in)
        columns = sql.SQL(", ").join(sql.Identifier(k) for k in data)
        values = sql.SQL(", ").join(sql.Placeholder(k) for k in data)
        query = sql.SQL(
            """
            INSERT INTO users ({columns}) VALUES ({values})
            ON CONFLICT (sub) DO UPDATE SET
                -- COALESCE: a session that omits a field must not erase what
                -- an earlier, fuller one stored.
                username = COALESCE(EXCLUDED.username, users.username),
                name = COALESCE(EXCLUDED.name, users.name),
                email_address = COALESCE(
                    EXCLUDED.email_address, users.email_address
                ),
                profile_img = COALESCE(EXCLUDED.profile_img, users.profile_img),
                last_login_at = NOW()
            RETURNING *;
            """
        ).format(columns=columns, values=values)
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute(query, data)
            return await cur.fetchone()


@dataclass(slots=True)
class DbUpload:
    """Persisted state for one upload."""

    id: str | None = None  # uuid
    user_sub: str | None = None
    filename: str | None = None
    title: str | None = None
    s3_key: str | None = None
    workflow_name: str | None = None  # Argo workflow name
    callback_token: str | None = None  # secret proving a workflow may report
    status: str | None = None  # Processing | Succeeded | Failed | Error ...
    message: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # Opaque idempotency key from the system that requested this upload.
    external_id: str | None = None
    # Public backlink to whatever produced the imagery (STAC `rel: via`).
    external_url: str | None = None
    # Set when the pipeline fetches the bytes itself. Never published, and
    # cleared once the bytes arrive: it may be credential-bearing.
    source_url: str | None = None
    # Dataset metadata read back by the pipeline over the callback token.
    dataset_meta: dict[str, Any] | None = None
    # sha256 multihash of the original bytes, computed after they arrive.
    checksum: str | None = None
    # Non-fatal notice shown with the status (e.g. duplicate bytes detected).
    warning: str | None = None
    # Organisation the imagery is published for, as `hotosm-org|<id>`. None:
    # the uploading account owns it.
    owner_id: str | None = None
    purge_started_at: datetime | None = None
    purged_at: datetime | None = None

    def __post_init__(self) -> None:
        """Normalise the primary key to the `str` this class advertises.

        The column is `uuid`, so `RETURNING *` hands the row factory a UUID.
        The Kubernetes client type-inspects it and fails the workflow submit.
        """
        if self.id is not None and not isinstance(self.id, str):
            self.id = str(self.id)

    @classmethod
    async def create(cls, db: AsyncConnection, upload_in: Self) -> Self:
        """Insert a new upload job row."""
        data = _dump(upload_in)
        columns = sql.SQL(", ").join(sql.Identifier(k) for k in data)
        values = sql.SQL(", ").join(sql.Placeholder(k) for k in data)
        query = sql.SQL(
            "INSERT INTO uploads ({columns}) VALUES ({values}) RETURNING *;"
        ).format(columns=columns, values=values)
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute(query, data)
            return await cur.fetchone()

    @classmethod
    async def find_by_external_id(
        cls, db: AsyncConnection, external_id: str
    ) -> Self | None:
        """Fetch the upload currently holding an external_id, if any.

        Mirrors `uploads_external_id_active_idx`: failed and aborted attempts do
        not hold the key, so an external system can retry a publish that broke.
        Nor do purged uploads, so the same imagery can be published again.
        """
        if not external_id:
            return None
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute(
                "SELECT * FROM uploads WHERE external_id = %(e)s "
                "AND status NOT IN ('Failed', 'Error', 'Aborted') "
                "AND purged_at IS NULL "
                "ORDER BY created_at DESC LIMIT 1;",
                {"e": external_id},
            )
            return await cur.fetchone()

    @classmethod
    async def set_checksum(
        cls,
        db: AsyncConnection,
        upload_id: str,
        callback_token: str,
        checksum: str,
        warning: str | None = None,
    ) -> Self | None:
        """Record the pipeline-computed checksum and any duplicate warning."""
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute(
                """
                UPDATE uploads
                SET checksum = %(checksum)s,
                    warning = COALESCE(%(warning)s, warning),
                    updated_at = NOW()
                WHERE id = %(id)s AND callback_token = %(token)s
                RETURNING *;
                """,
                {
                    "checksum": checksum,
                    "warning": warning,
                    "id": upload_id,
                    "token": callback_token,
                },
            )
            return await cur.fetchone()

    @classmethod
    async def clear_source_url(cls, db: AsyncConnection, upload_id: str) -> None:
        """Forget a source URL once the pipeline has used it.

        A presigned URL is a bearer token for someone else's bucket, so it only
        lives here as long as the fetch needs it.
        """
        async with db.cursor() as cur:
            await cur.execute(
                "UPDATE uploads SET source_url = NULL WHERE id = %(id)s;",
                {"id": upload_id},
            )

    @classmethod
    async def count_active(
        cls, db: AsyncConnection, user_sub: str, stale_hours: int = 24
    ) -> int:
        """Count a user's non-terminal uploads for the quota.

        Excludes anything stuck for longer than `stale_hours`, so a session the
        user abandoned or a workflow whose final callback was lost cannot
        consume the quota for good.
        """
        async with db.cursor() as cur:
            await cur.execute(
                "SELECT count(*) FROM uploads WHERE user_sub = %(u)s "
                "AND status <> ALL(%(terminal)s) "
                "AND updated_at > NOW() - make_interval(hours => %(h)s);",
                {
                    "u": user_sub,
                    "h": stale_hours,
                    "terminal": [str(s) for s in TERMINAL_STATUSES],
                },
            )
            row = await cur.fetchone()
            return int(row[0]) if row else 0

    @classmethod
    async def set_status_owned(
        cls,
        db: AsyncConnection,
        upload_id: str,
        user_sub: str,
        new_status: str,
        message: str = "",
        *,
        expect_status: str | None = None,
    ) -> bool:
        """Set status for a user-initiated transition (abort / create failure).

        Owner-scoped (not token-guarded, unlike workflow callbacks); used when the
        user or the API itself terminates a session.

        `expect_status` makes the write conditional, so a request that raced a
        state change loses instead of overwriting it. A terminal status expires
        the callback token, so an aborted upload's workflow cannot go on to
        register the item the user just cancelled.

        Returns whether a row was actually updated.
        """
        terminal = new_status in TERMINAL_STATUSES
        async with db.cursor() as cur:
            await cur.execute(
                """
                UPDATE uploads
                SET status = %(s)s, message = %(m)s, updated_at = NOW(),
                    callback_token = CASE
                        WHEN %(terminal)s THEN NULL ELSE callback_token END,
                    source_url = CASE WHEN %(terminal)s THEN NULL ELSE source_url END
                WHERE id = %(id)s AND user_sub = %(u)s
                  AND (%(expect_status)s::text IS NULL OR status = %(expect_status)s)
                RETURNING id;
                """,
                {
                    "s": new_status,
                    "m": message,
                    "id": upload_id,
                    "u": user_sub,
                    "terminal": terminal,
                    "expect_status": expect_status,
                },
            )
            return await cur.fetchone() is not None

    @classmethod
    async def claim_for_processing(
        cls, db: AsyncConnection, upload_id: str, user_sub: str
    ) -> Self | None:
        """Take an Initiated upload for processing, or return None.

        Atomic, so two completion requests cannot both submit a workflow. The
        claim is not committed here, so a failure between claiming and
        submitting rolls the upload back to Initiated and it stays retryable.
        """
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute(
                "UPDATE uploads SET status = 'Processing', message = %(m)s, "
                "updated_at = NOW() "
                "WHERE id = %(id)s AND user_sub = %(u)s AND status = 'Initiated' "
                "RETURNING *;",
                {"id": upload_id, "u": user_sub, "m": "Completing the upload…"},
            )
            return await cur.fetchone()

    @classmethod
    async def touch_open(
        cls, db: AsyncConnection, upload_id: str, user_sub: str
    ) -> bool:
        """Mark an Initiated upload as active, or return False if it is not open.

        Parts only reach S3, so without this a multi-day upload looks abandoned.
        """
        async with db.cursor() as cur:
            await cur.execute(
                "UPDATE uploads SET updated_at = NOW() "
                "WHERE id = %(id)s AND user_sub = %(u)s AND status = 'Initiated' "
                "RETURNING id;",
                {"id": upload_id, "u": user_sub},
            )
            return await cur.fetchone() is not None

    @classmethod
    async def one(cls, db: AsyncConnection, upload_id: str) -> Self | None:
        """Fetch an upload by ID, whoever owns it."""
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute(
                "SELECT * FROM uploads WHERE id = %(id)s;", {"id": upload_id}
            )
            return await cur.fetchone()

    @classmethod
    async def mark_purged(cls, db: AsyncConnection, upload_id: str) -> None:
        """Record that the imagery is gone, keeping the first purge time."""
        async with db.cursor() as cur:
            await cur.execute(
                "UPDATE uploads SET purged_at = COALESCE(purged_at, NOW()) "
                "WHERE id = %(id)s;",
                {"id": upload_id},
            )

    @classmethod
    async def mark_purge_started(cls, db: AsyncConnection, upload_id: str) -> None:
        """Record that a purge began, keeping the first time."""
        async with db.cursor() as cur:
            await cur.execute(
                "UPDATE uploads SET purge_started_at = "
                "COALESCE(purge_started_at, NOW()) "
                "WHERE id = %(id)s;",
                {"id": upload_id},
            )

    @classmethod
    async def purge_began(
        cls, db: AsyncConnection, upload_id: str, *, lock: bool = False
    ) -> bool:
        """Return whether a purge of this upload has begun.

        `lock` holds the row until the caller's transaction ends, so a purge
        cannot begin between this answer and what the caller does with it.
        """
        async with db.cursor() as cur:
            await cur.execute(
                "SELECT purge_started_at IS NOT NULL FROM uploads WHERE id = %(id)s"
                + (" FOR UPDATE;" if lock else ";"),
                {"id": upload_id},
            )
            row = await cur.fetchone()
        return bool(row and row[0])

    @classmethod
    async def clear_purge_started(cls, db: AsyncConnection, upload_id: str) -> None:
        """Forget a purge that found its imagery no longer expired."""
        async with db.cursor() as cur:
            await cur.execute(
                "UPDATE uploads SET purge_started_at = NULL "
                "WHERE id = %(id)s AND purged_at IS NULL;",
                {"id": upload_id},
            )

    @classmethod
    async def unfinished_purges(cls, db: AsyncConnection) -> list[Self]:
        """Return the uploads whose purge began and never ended."""
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute(
                "SELECT * FROM uploads WHERE purge_started_at IS NOT NULL "
                "AND purged_at IS NULL ORDER BY id;"
            )
            return await cur.fetchall()

    @classmethod
    async def purgeable(cls, db: AsyncConnection, ids: list[str]) -> list[Self]:
        """Return the uploads among `ids` that have not been purged yet.

        Ids that are not uploads, such as provider Items, are left out.
        """
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute(
                "SELECT * FROM uploads WHERE id::text = ANY(%(ids)s) "
                "AND purged_at IS NULL ORDER BY id;",
                {"ids": ids},
            )
            return await cur.fetchall()

    @classmethod
    async def purged_since(cls, db: AsyncConnection, since: datetime) -> list[Self]:
        """Return the uploads purged at or after `since`."""
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute(
                "SELECT * FROM uploads WHERE purged_at >= %(since)s ORDER BY id;",
                {"since": since},
            )
            return await cur.fetchall()

    @classmethod
    async def get_owned(
        cls, db: AsyncConnection, upload_id: str, user_sub: str
    ) -> Self | None:
        """Fetch an upload only when the user owns it."""
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute(
                "SELECT * FROM uploads WHERE id = %(id)s AND user_sub = %(u)s;",
                {"id": upload_id, "u": user_sub},
            )
            return await cur.fetchone()

    @classmethod
    async def get_visible(
        cls, db: AsyncConnection, upload_id: str, user_sub: str
    ) -> Self | None:
        """Fetch an upload the user owns, or anyone's once it is published."""
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute(
                "SELECT * FROM uploads WHERE id = %(id)s "
                "AND (user_sub = %(u)s OR status = 'Succeeded');",
                {"id": upload_id, "u": user_sub},
            )
            return await cur.fetchone()

    @classmethod
    async def count_unpublished(
        cls, db: AsyncConnection, user_sub: str
    ) -> tuple[int, int]:
        """Count a user's unpublished uploads: the ones not failed, and the failed.

        A success is listed from the catalogue instead. An abandoned upload counts
        as failed: it will not finish either.
        """
        cur = await db.execute(
            "SELECT "
            "count(*) FILTER (WHERE status NOT IN ('Failed', 'Error', 'Aborted')), "
            "count(*) FILTER (WHERE status IN ('Failed', 'Error', 'Aborted')) "
            "FROM uploads WHERE user_sub = %(s)s AND status <> 'Succeeded';",
            {"s": user_sub},
        )
        return await cur.fetchone()

    @classmethod
    async def unpublished(
        cls, db: AsyncConnection, user_sub: str, *, limit: int, offset: int
    ) -> list[Self]:
        """List a page of a user's unpublished uploads, failures last, newest first."""
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute(
                "SELECT * FROM uploads WHERE user_sub = %(s)s "
                "AND status <> 'Succeeded' "
                "ORDER BY status IN ('Failed', 'Error', 'Aborted'), "
                "created_at DESC, id "
                "LIMIT %(n)s OFFSET %(o)s;",
                {"s": user_sub, "n": limit, "o": offset},
            )
            return await cur.fetchall()

    @classmethod
    async def failed(
        cls, db: AsyncConnection, user_sub: str, *, limit: int, offset: int
    ) -> list[Self]:
        """List a page of a user's failed or abandoned uploads, newest first."""
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute(
                "SELECT * FROM uploads WHERE user_sub = %(s)s "
                "AND status IN ('Failed', 'Error', 'Aborted') "
                "ORDER BY created_at DESC, id LIMIT %(n)s OFFSET %(o)s;",
                {"s": user_sub, "n": limit, "o": offset},
            )
            return await cur.fetchall()

    @classmethod
    async def filenames(
        cls, db: AsyncConnection, ids: list[str]
    ) -> dict[str, str | None]:
        """Map the Items that came through an upload to the file uploaded for them."""
        # Ingested Items have ids that are not UUIDs, and the column would refuse them.
        upload_ids = []
        for item_id in ids:
            try:
                upload_ids.append(uuid.UUID(item_id))
            except ValueError:
                continue
        if not upload_ids:
            return {}
        cur = await db.execute(
            "SELECT id, filename FROM uploads WHERE id = ANY(%(ids)s);",
            {"ids": upload_ids},
        )
        return {str(row[0]): row[1] or None for row in await cur.fetchall()}

    @classmethod
    async def anonymous_by_ids(
        cls, db: AsyncConnection, upload_ids: list[str], limit: int = 20
    ) -> list[Self]:
        """List anonymous uploads by ID, newest first, leaving purged ones out."""
        if not upload_ids:
            return []
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute(
                "SELECT * FROM uploads WHERE id = ANY(%(ids)s::uuid[]) "
                "AND user_sub = %(anon)s AND purged_at IS NULL "
                "ORDER BY created_at DESC LIMIT %(n)s;",
                {"ids": upload_ids, "anon": ANONYMOUS_SUB, "n": limit},
            )
            return await cur.fetchall()

    @classmethod
    async def set_workflow_name(
        cls, db: AsyncConnection, upload_id: str, workflow_name: str
    ) -> None:
        """Record the Argo workflow name once it has been submitted."""
        async with db.cursor() as cur:
            await cur.execute(
                "UPDATE uploads SET workflow_name = %(w)s, updated_at = NOW() "
                "WHERE id = %(id)s;",
                {"w": workflow_name, "id": upload_id},
            )

    @classmethod
    async def get_authorized(
        cls, db: AsyncConnection, upload_id: str, callback_token: str
    ) -> Self | None:
        """Fetch an upload only when its callback token matches.

        Each workflow receives only its upload's token.
        """
        if not callback_token:
            return None
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute(
                "SELECT * FROM uploads "
                "WHERE id = %(id)s AND callback_token = %(token)s;",
                {"id": upload_id, "token": callback_token},
            )
            return await cur.fetchone()

    @classmethod
    async def is_finished(cls, db: AsyncConnection, upload_id: str) -> bool:
        """Return whether a terminal upload has spent its callback token."""
        async with db.cursor() as cur:
            await cur.execute(
                "SELECT status FROM uploads "
                "WHERE id = %(id)s AND callback_token IS NULL;",
                {"id": upload_id},
            )
            row = await cur.fetchone()
        return bool(row) and row[0] in TERMINAL_STATUSES

    @classmethod
    async def update_status(
        cls,
        db: AsyncConnection,
        upload_id: str,
        callback_token: str,
        new_status: str,
        message: str = "",
    ) -> Self | None:
        """Advance status after token validation.

        Updates cannot regress or replace a terminal result. Terminal updates
        expire the callback token and drop the source URL.
        """
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute(
                "SELECT * FROM uploads "
                "WHERE id = %(id)s AND callback_token = %(token)s FOR UPDATE;",
                {"id": upload_id, "token": callback_token},
            )
            row = await cur.fetchone()
            if row is None:
                return None
            should_apply, expire_token = status_transition(row.status, new_status)
            if not should_apply:
                return row
            token = None if expire_token else row.callback_token
            await cur.execute(
                """
                UPDATE uploads
                SET status = %(status)s, message = %(message)s,
                    callback_token = %(token)s,
                    source_url = CASE WHEN %(terminal)s THEN NULL ELSE source_url END,
                    updated_at = NOW()
                WHERE id = %(id)s
                RETURNING *;
                """,
                {
                    "status": new_status,
                    "message": message,
                    "token": token,
                    "terminal": expire_token,
                    "id": upload_id,
                },
            )
            return await cur.fetchone()

    @classmethod
    async def stalled(
        cls, db: AsyncConnection, quiet_minutes: int, limit: int = 200
    ) -> list[Self]:
        """List non-terminal uploads that have not been heard from recently.

        Being quiet is not the same as being stuck - a large conversion sends
        nothing for a long time - so these are candidates to ask Argo about,
        not rows to fail.
        """
        query = sql.SQL(
            "SELECT * FROM uploads WHERE {not_terminal} "
            "AND updated_at < NOW() - make_interval(mins => %(m)s) "
            "ORDER BY updated_at LIMIT %(n)s;"
        ).format(not_terminal=NOT_TERMINAL_SQL)
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute(query, {"m": quiet_minutes, "n": limit})
            return await cur.fetchall()

    @classmethod
    async def finalize_stalled(
        cls,
        db: AsyncConnection,
        upload_id: str,
        new_status: str,
        message: str,
        *,
        expect_status: str,
    ) -> bool:
        """End an upload the reconciler found already over, expiring its token.

        Neither owner- nor token-guarded: the caller is the API itself, acting
        on what the cluster says. `expect_status` is the status the sweep read
        before it went to ask, so a callback that arrived in the meantime keeps
        its more specific answer instead of being overwritten by this one.

        Returns whether a row was actually updated.
        """
        async with db.cursor() as cur:
            await cur.execute(
                """
                UPDATE uploads
                SET status = %(s)s, message = %(m)s, updated_at = NOW(),
                    callback_token = NULL, source_url = NULL
                WHERE id = %(id)s AND status = %(expect_status)s
                RETURNING id;
                """,
                {
                    "s": new_status,
                    "m": message,
                    "id": upload_id,
                    "expect_status": expect_status,
                },
            )
            return await cur.fetchone() is not None


@dataclass(slots=True)
class DbImageryChange:
    """A change made to published imagery through the uploader, for the record."""

    item_id: str
    field: str  # The Item property that changed, e.g. `oam:owner_id`.
    actor_sub: str
    old_value: str | None = None
    new_value: str | None = None
    reason: str | None = None  # Required for an admin purge.
    id: int | None = None
    changed_at: datetime | None = None

    @classmethod
    async def create(cls, db: AsyncConnection, change: Self) -> Self:
        """Record a change."""
        async with db.cursor(row_factory=class_row(cls)) as cur:
            await cur.execute(
                """
                INSERT INTO imagery_changes
                    (item_id, field, actor_sub, old_value, new_value, reason)
                VALUES
                    (%(item_id)s, %(field)s, %(actor_sub)s, %(old_value)s,
                     %(new_value)s, %(reason)s)
                RETURNING *;
                """,
                {
                    "item_id": change.item_id,
                    "field": change.field,
                    "actor_sub": change.actor_sub,
                    "old_value": change.old_value,
                    "new_value": change.new_value,
                    "reason": change.reason,
                },
            )
            return await cur.fetchone()
