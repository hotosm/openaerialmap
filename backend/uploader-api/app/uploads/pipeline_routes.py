"""What the pipeline is allowed to ask for, and to report.

Every route here is authenticated by the per-upload callback token rather than a
session, because the caller is a workflow pod. That token is what keeps the
metadata, the source URL and pgstac credentials out of the Workflow spec.
"""

import logging
from typing import Any

from litestar import Request, Response, get, post
from litestar import status_codes as status
from litestar.exceptions import HTTPException
from litestar.params import FromPath
from psycopg import AsyncConnection

from app.blocking import run_blocking
from app.config import settings
from app.db.models import ANONYMOUS_SUB, DbUpload, DbUser, UploadStatus
from app.uploads import argo
from app.uploads.pgstac import find_item_by_checksum, upsert_item, validate_item
from app.uploads.schemas import ChecksumBody, WorkflowStatusBody
from app.uploads.service import authorized_upload

log = logging.getLogger(__name__)

_GENERIC_FAILURE = "Processing failed."
_FAILURE_STATUSES = (UploadStatus.FAILED, UploadStatus.ERROR)


async def _failure_message(upload_id: str) -> str:
    """Ask Argo for a failure reason without blocking terminal status."""
    if not settings.ARGO_ENABLED:
        return _GENERIC_FAILURE
    try:
        _, detail = await run_blocking(
            argo.get_workflow_outcome, argo.workflow_name_for(upload_id)
        )
    except Exception:  # noqa: BLE001
        log.warning("Could not read why upload %s failed", upload_id, exc_info=True)
        return _GENERIC_FAILURE
    return detail or _GENERIC_FAILURE


# The extension only takes these owners, plus `oam-legacy|`, which no upload
# creates, so any other account publishes without one.
_OWNER_PREFIXES = ("hotosm|", "hotosm-org|")


async def _uploader_meta(db: AsyncConnection, upload: DbUpload) -> dict[str, str]:
    """Return public uploader and owner metadata for a STAC Item."""
    sub = upload.user_sub
    if not sub:
        return {}
    meta = {"uploader_id": sub}
    if sub == ANONYMOUS_SUB:
        return meta
    # The uploader owns the imagery until it is transferred, unless it was
    # published for one of their organisations.
    owner = upload.owner_id or sub
    if owner.startswith(_OWNER_PREFIXES):
        meta["owner_id"] = owner
    try:
        user = await DbUser.one(db, sub)
    except KeyError:
        log.warning("Upload %s has no mirrored user row for %s", upload.id, sub)
        return meta
    name = user.username or user.name
    if name:
        meta["uploader_name"] = name
    return meta


@get("/uploads/{upload_id:str}/pipeline/meta", exclude_from_auth=True)
async def pipeline_meta(
    upload_id: FromPath[str], request: Request, db: AsyncConnection
) -> dict[str, str]:
    """Return metadata for the pipeline's `meta.json`."""
    upload = await authorized_upload(db, upload_id, request)
    meta = dict(upload.dataset_meta or {})
    meta["title"] = upload.title or upload_id
    if upload.external_id:
        meta["external_id"] = upload.external_id
    if upload.external_url:
        meta["external_url"] = upload.external_url
    meta.update(await _uploader_meta(db, upload))
    return meta


@get("/uploads/{upload_id:str}/pipeline/source", exclude_from_auth=True)
async def pipeline_source(
    upload_id: FromPath[str], request: Request, db: AsyncConnection
) -> Response:
    """Return the checked source URL as text.

    An empty body means the URL is spent and the bytes are already in the bucket.
    """
    upload = await authorized_upload(db, upload_id, request)
    return Response(content=upload.source_url or "", media_type="text/plain")


@post(
    "/uploads/{upload_id:str}/checksum",
    exclude_from_auth=True,
    status_code=status.HTTP_200_OK,
)
async def report_checksum(
    upload_id: FromPath[str],
    data: ChecksumBody,
    request: Request,
    db: AsyncConnection,
) -> dict:
    """Record the original file's checksum and flag byte-identical duplicates.

    A match is a warning, never a rejection: re-publishing the same bytes is
    sometimes deliberate, and only the uploader knows which case this is.
    """
    upload = await authorized_upload(db, upload_id, request)
    checksum = data.checksum.strip()
    duplicate_of = await find_item_by_checksum(checksum)
    if duplicate_of == upload_id:
        # A retried workflow re-reports its own already-registered checksum.
        duplicate_of = None
    warning = None
    if duplicate_of:
        warning = (
            f"These bytes are already published as item {duplicate_of}. "
            "Continuing, so the new item will be a second copy."
        )
        log.info(
            "Upload %s has the same original checksum as item %s",
            upload_id,
            duplicate_of,
        )
    await DbUpload.set_checksum(db, upload_id, upload.callback_token, checksum, warning)
    # The bytes are archived by now, so drop the source URL: a presigned one
    # stays valid for hours.
    await DbUpload.clear_source_url(db, upload_id)
    await db.commit()
    return {"ok": True, "duplicate_of": duplicate_of}


@post("/workflowstatus", exclude_from_auth=True, status_code=status.HTTP_200_OK)
async def workflow_status(
    data: WorkflowStatusBody, request: Request, db: AsyncConnection
) -> dict:
    """Accept a workflow status report and ignore late duplicates."""
    token = request.headers.get("X-Internal-Token", "")
    message = data.message
    if not message and data.status in _FAILURE_STATUSES:
        # Authenticate before an empty report can trigger a cluster lookup.
        if await DbUpload.get_authorized(db, data.id, token) is not None:
            message = await _failure_message(data.id)
    updated = await DbUpload.update_status(db, data.id, token, data.status, message)
    if updated is None:
        if await DbUpload.is_finished(db, data.id):
            log.info(
                "Ignoring a late %s report for finished upload %s",
                data.status,
                data.id,
            )
            return {"ok": True, "ignored": "already finished"}
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    if data.status in _FAILURE_STATUSES:
        log.warning("Upload %s failed: %s", data.id, message)
    return {"ok": True}


@post("/register", exclude_from_auth=True, status_code=status.HTTP_200_OK)
async def register_item(
    data: dict[str, Any], request: Request, db: AsyncConnection
) -> dict:
    """Register a STAC item for an authorized upload, and finish it.

    The API keeps pgstac credentials out of workflow pods. Registration is the
    last step, so a published item is what success means: recording it here
    rather than waiting for the workflow's exit callback means one fewer
    best-effort message between "it worked" and the row saying so.
    """
    token = request.headers.get("X-Internal-Token", "")
    item_id = data.get("id")
    if not isinstance(item_id, str) or not item_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="item.id is missing"
        )
    upload = await DbUpload.get_authorized(db, item_id, token)
    if upload is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)

    # Blocking: stac-pydantic fetches each extension's schema over HTTP.
    item = await run_blocking(
        validate_item, data, expected_id=item_id, collection=settings.STAC_COLLECTION
    )
    await upsert_item(item)
    await DbUpload.update_status(
        db, item_id, token, UploadStatus.SUCCEEDED, "Published to the catalogue."
    )
    await db.commit()
    log.info("Registered STAC item %s", item_id)
    return {"ok": True}
