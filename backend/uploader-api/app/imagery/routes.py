"""Server-rendered pages to list and manage published imagery.

Changes are checked against ownership here and written straight into pgstac,
the only path that writes stored Items (ADR 0011). Each change is recorded
with who made it. The forms are HTMX, like the rest of the uploader (ADR
0007); the map frontend only links here.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import psycopg
from litestar import Request, Response, Router, get, post
from litestar import status_codes as status
from litestar.datastructures import CacheControlHeader
from litestar.di import Provide
from litestar.enums import RequestEncodingType
from litestar.exceptions import HTTPException
from litestar.params import Body, FromQuery
from litestar.plugins.htmx import ClientRefresh, HTMXTemplate
from litestar.response import Template
from psycopg import AsyncConnection
from pydantic import BaseModel, Field, ValidationError

from app.auth import organisations
from app.auth.auth_deps import (
    get_optional_auth_user,
    get_user_sub,
    get_user_username,
    is_admin,
    login_required,
    session_token,
)
from app.config import settings
from app.db.database import db_conn
from app.db.models import TERMINAL_STATUSES, DbImageryChange, DbUpload, UploadStatus
from app.imagery import listing
from app.imagery.metadata import (
    MAX_SEEN_LENGTH,
    MAX_TITLE_LENGTH,
    PLATFORMS,
    LicenceMoreRestrictive,
    LicenceNotChangeable,
    LicenceNotOffered,
    MetadataEdit,
    SeenMetadata,
    changed_meanwhile,
    item_changes,
    licence_choices,
    shown,
)
from app.uploads import pgstac
from app.uploads.schemas import MAX_METADATA_VALUE_LENGTH

log = logging.getLogger(__name__)

OWNER_FIELD = "oam:owner_id"
_CHANGED_MEANWHILE = (
    "This imagery changed while you had it open. Close this dialog and open it again."
)
_NOT_FOUND = "No published imagery has that id."
# Refusals the dialog cannot fix, so it closes and a toast says why.
_NOT_FOR_THE_DIALOG = frozenset({status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND})
_MAP_FOLLOWS = "The map follows when the global mosaic next rebuilds."

# Marks deleted imagery until its purge (ADR 0012).
EXPIRES_FIELD = "expires"
# Long enough to notice a mistake before mapping projects lose the imagery.
GRACE_PERIOD_DAYS = 30


class TransferForm(BaseModel):
    """The owner picked in the transfer form, and the owner the page showed."""

    # The caller's own `hotosm|<sub>`, or `hotosm-org|<id>` of one of their
    # organisations.
    owner: str = Field(min_length=1, max_length=200)
    # A choice made while the page showed an older owner is not one to act on.
    current: str = Field(default="", max_length=200)


class DetailsForm(BaseModel):
    """The details form: what was sent, and the values the page showed."""

    # Capped only to bound the request; MetadataEdit holds the real limits.
    title: str | None = Field(default=None, max_length=MAX_SEEN_LENGTH)
    provider: str | None = Field(default=None, max_length=MAX_SEEN_LENGTH)
    contact: str | None = Field(default=None, max_length=MAX_SEEN_LENGTH)
    platform: str | None = Field(default=None, max_length=MAX_SEEN_LENGTH)
    sensor: str | None = Field(default=None, max_length=MAX_SEEN_LENGTH)
    license: str | None = Field(default=None, max_length=MAX_SEEN_LENGTH)
    seen_title: str = Field(default="", max_length=MAX_SEEN_LENGTH)
    seen_provider: str = Field(default="", max_length=MAX_SEEN_LENGTH)
    seen_contact: str = Field(default="", max_length=MAX_SEEN_LENGTH)
    seen_platform: str = Field(default="", max_length=MAX_SEEN_LENGTH)
    seen_sensor: str = Field(default="", max_length=MAX_SEEN_LENGTH)
    seen_license: str = Field(default="", max_length=MAX_SEEN_LENGTH)

    def edited(self) -> dict[str, str]:
        """Return the fields sent with a value other than the one shown."""
        sent = {name: getattr(self, name) for name in MetadataEdit.model_fields}
        return {
            name: value
            for name, value in sent.items()
            if value is not None and value != getattr(self, f"seen_{name}")
        }

    def seen(self) -> SeenMetadata:
        """Return the values the page showed."""
        fields = MetadataEdit.model_fields
        return SeenMetadata(**{name: getattr(self, f"seen_{name}") for name in fields})


# What to tell the user when a field is refused.
_INVALID = {
    "title": f"Give the imagery a title of up to {MAX_TITLE_LENGTH} characters.",
    "provider": f"Name the provider in up to {MAX_METADATA_VALUE_LENGTH} characters.",
    "contact": f"Keep the contact to {MAX_METADATA_VALUE_LENGTH} characters or fewer.",
    "platform": "Choose a platform from the list.",
    "sensor": (
        f"Name the sensor in up to {MAX_METADATA_VALUE_LENGTH} characters. Once "
        "set, it cannot be left empty."
    ),
    "license": "Choose a license from the list.",
}

_LICENCE_REFUSED = {
    LicenceNotOffered: (
        "OpenAerialMap does not offer that license. Choose CC-BY 4.0, "
        "CC BY-NC 4.0 or CC BY-SA 4.0."
    ),
    LicenceMoreRestrictive: (
        "People already use this imagery under its current license, so it can "
        "only change to a less restrictive one. Keep the current license or "
        "choose one that allows more."
    ),
    LicenceNotChangeable: (
        "This imagery is under a license OpenAerialMap cannot change. Leave "
        "the license as it is."
    ),
}


def _require_htmx(request: Request) -> None:
    """Refuse a form that HTMX did not send.

    Another site can post a plain form with the session cookie attached, but
    it cannot set a header without CORS letting it.
    """
    if request.headers.get("HX-Request") != "true":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Use the form on the imagery page to change imagery.",
        )


async def _organisations(
    auth_user: object, request: Request
) -> list[organisations.Organisation]:
    try:
        return await organisations.user_organisations(
            get_user_sub(auth_user), session_token(request)
        )
    except organisations.LoginUnavailable:
        log.warning("Could not check organisations with HOT Login", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "HOT Login could not confirm your organisations. Try again in a moment."
            ),
        ) from None


def _expires(item: dict[str, Any]) -> datetime | None:
    """Return when a deleted Item is purged, or None if it is not deleted."""
    value = item.get("properties", {}).get(EXPIRES_FIELD)
    if not value:
        return None
    try:
        when = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        # Not ours to read; the purge skips it too.
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


_DELETED = "This imagery is deleted, so it can no longer be changed."


def _refuse_deleted(item: dict[str, Any]) -> None:
    if _expires(item) is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_DELETED)


async def _is_upload(db: AsyncConnection, item_id: str) -> bool:
    """Whether the Item came through this uploader, so its files are ours to purge."""
    try:
        uuid.UUID(item_id)
    except ValueError:
        return False
    return await DbUpload.one(db, item_id) is not None


async def _purge_began(
    db: AsyncConnection, item_id: str, *, lock: bool = False
) -> bool:
    """Whether the Item's purge has begun, so it can no longer be restored."""
    try:
        uuid.UUID(item_id)
    except ValueError:
        return False
    return await DbUpload.purge_began(db, item_id, lock=lock)


async def _catalogue_item(item_id: str) -> dict[str, Any] | None:
    """Read an Item from pgstac, refusing with a 503 when it does not answer."""
    try:
        return await pgstac.get_item(item_id)
    except psycopg.Error:
        log.warning("Could not read %s from pgstac", item_id, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The catalogue is not answering. Try again in a moment.",
        ) from None


def _listed_for(
    item: dict[str, Any], user_sub: str, orgs: list[organisations.Organisation]
) -> bool:
    """Whether Manage lists the Item for the caller, as its query does."""
    if _expires(item) is not None:
        return False
    props = item.get("properties", {})
    owner = props.get(OWNER_FIELD)
    if owner is None:
        return props.get("oam:uploader_id") == user_sub
    return owner in {user_sub, *(org.owner_id for org in orgs)}


async def _editable_item(
    item_id: str, auth_user: object, request: Request, *, deleting: bool = False
) -> tuple[dict[str, Any], list[organisations.Organisation]]:
    """Return the Item and the caller's organisations, or refuse.

    The caller must own the Item, or manage the organisation that does.
    Anonymous imagery has no owner, so deleting it is for an admin.
    """
    orgs = await _organisations(auth_user, request)
    item = await _catalogue_item(item_id)
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    current = item.get("properties", {}).get(OWNER_FIELD)
    allowed = organisations.can_edit(current, get_user_sub(auth_user), orgs) or (
        deleting and current is None and is_admin(auth_user)
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Only the owner of this imagery, or a manager of the "
                "organisation that owns it, can change it."
            ),
        )
    return item, orgs


def _transfer_target(
    owner: str, user_sub: str, orgs: list[organisations.Organisation]
) -> str:
    """Return the owner to transfer to: the caller or one of their organisations."""
    if owner == user_sub or owner in {org.owner_id for org in orgs}:
        return owner
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=(
            "Imagery can be transferred to yourself or to an organisation you "
            "belong to."
        ),
    )


def _owner_name(
    owner: str | None, user_sub: str, orgs: list[organisations.Organisation]
) -> str:
    """Name an owner for the caller; an owner they have no name for stays an id."""
    if owner == user_sub:
        return "you"
    names = {org.owner_id: org.name for org in orgs}
    return names.get(owner) or owner or "nobody"


def _owner_context(
    item: dict[str, Any],
    auth_user: object,
    orgs: list[organisations.Organisation],
) -> dict[str, Any]:
    """Build what the owner form shows: who owns the Item and who else could."""
    user_sub = get_user_sub(auth_user)
    current = item.get("properties", {}).get(OWNER_FIELD)
    choices = [
        {"id": user_sub, "name": f"Yourself ({get_user_username(auth_user)})"},
        *({"id": org.owner_id, "name": org.name} for org in orgs),
    ]
    return {
        "item_id": item["id"],
        "title": _summary(item)["title"],
        "owner_id": current or "",
        "owner_name": _owner_name(current, user_sub, orgs),
        "choices": choices,
    }


def _date_label(when: datetime) -> str:
    return f"{when.day} {when:%b %Y}"


def _date(value: str | None) -> str | None:
    """Label an ISO date from an Item, or None if it is missing or unreadable."""
    try:
        return _date_label(datetime.fromisoformat(value)) if value else None
    except (TypeError, ValueError):
        return None


def _summary(item: dict[str, Any]) -> dict[str, Any]:
    """Describe the imagery for its page: a preview and a few facts."""
    props = item.get("properties", {})
    # Browse dates a range by its end, so Manage does too.
    captured = _date(
        props.get("datetime")
        or props.get("end_datetime")
        or props.get("start_datetime")
    )
    gsd = props.get("gsd")
    # Only our pipeline promises a list of objects here.
    providers = props.get("providers")
    first = providers[0] if isinstance(providers, list) and providers else None
    provider = first.get("name") if isinstance(first, dict) else None
    return {
        "title": props.get("title") or item["id"],
        "thumbnail": (item.get("assets", {}).get("thumbnail") or {}).get("href"),
        "facts": [
            (label, value)
            for label, value in (
                ("Captured", captured),
                (
                    "Resolution",
                    f"{gsd:.2f} m" if isinstance(gsd, int | float) else None,
                ),
                ("Provider", provider),
                ("License", props.get("license")),
            )
            if value
        ],
    }


def _details_context(item: dict[str, Any], *, deletable: bool) -> dict[str, Any]:
    """Build what the details form shows: the values, and what each may become."""
    props = item.get("properties", {})
    details = shown(props)
    platforms = list(PLATFORMS)
    # Older imports carry platforms the form never offered; they stay selectable.
    if details["platform"] and details["platform"] not in dict(PLATFORMS):
        platforms.append((details["platform"], details["platform"]))
    licences = licence_choices(details["license"])
    return {
        "item_id": item["id"],
        "details": details,
        "platforms": platforms,
        "licences": licences,
        "licence_locked": len(licences) == 1,
        # Shown as stored; the normalised id is only for comparing.
        "licence": props.get("license"),
        "deletable": deletable,
    }


def _deletion_context(
    item: dict[str, Any],
    *,
    restorable: bool = False,
    removing: bool = False,
) -> dict[str, Any]:
    """Build what the delete dialog shows: the removal date, if any, and the button.

    `restorable` offers the restore. `removing` says a purge began before the
    grace period ended.
    """
    expires = _expires(item)
    now = datetime.now(UTC)
    return {
        "item_id": item["id"],
        "title": _summary(item)["title"],
        "removal_label": _date_label(now + timedelta(days=GRACE_PERIOD_DAYS)),
        "expires_label": _date_label(expires) if expires else None,
        "removing": removing or (expires is not None and expires <= now),
        "restorable": restorable,
        "support_url": settings.SUPPORT_URL,
    }


async def _deletion_context_for(
    auth_user: object,
    db: AsyncConnection,
    item: dict[str, Any],
) -> dict[str, Any]:
    """Build the delete dialog for the caller: an admin can restore deleted imagery."""
    if _expires(item) is None or not is_admin(auth_user):
        return _deletion_context(item)
    began = await _purge_began(db, item["id"])
    return _deletion_context(item, restorable=not began, removing=began)


def _closing(message: str, variant: str, status_code: int) -> Template:
    """Close the dialog and say what happened in a toast, as the list reloads."""
    return HTMXTemplate(
        template_name="partials/imagery_notice.html",
        context={"message": message, "variant": variant},
        re_target="#imagery-notice",
        re_swap="beforeend",
        trigger_event="imagery-changed",
        after="receive",
        status_code=status_code,
    )


def _done(message: str) -> Template:
    return _closing(message, "success", status.HTTP_200_OK)


def _left_the_dialog(err: HTTPException) -> Template:
    """Answer a refusal the dialog cannot fix, or raise it for the form to show."""
    if err.status_code not in _NOT_FOR_THE_DIALOG:
        raise err
    return _closing(str(err.detail), "danger", err.status_code)


# Statuses that end an upload without published imagery.
_FAILED = frozenset({UploadStatus.FAILED, UploadStatus.ERROR})
_CATALOGUE_DOWN = (
    "The catalogue is not answering, so your imagery cannot be listed. Try again "
    "in a moment."
)


def _upload_row(upload: DbUpload) -> dict[str, Any]:
    """Describe an upload that has no published imagery yet."""
    return {
        "id": upload.id,
        "published": False,
        "title": upload.title or upload.filename,
        "filename": upload.filename,
        "status": listing.status_title(upload.status),
        "failed": upload.status in _FAILED,
        "pending": upload.status not in TERMINAL_STATUSES,
        "when": _date_label(upload.created_at) if upload.created_at else None,
        "message": upload.message,
        "warning": upload.warning,
    }


def _item_row(
    item: dict[str, Any],
    user_sub: str,
    orgs: list[organisations.Organisation],
    filenames: dict[str, str | None],
) -> dict[str, Any]:
    """Describe published imagery for the list, and whether the caller may edit it."""
    props = item.get("properties", {})
    owner = props.get(OWNER_FIELD)
    summary = _summary(item)
    return {
        "id": item["id"],
        "published": True,
        "title": summary["title"],
        "thumbnail": summary["thumbnail"],
        "captured": dict(summary["facts"]).get("Captured"),
        "filename": filenames.get(item["id"]),
        # Ingested Items never went through an upload, so have no steps to show.
        "has_upload": item["id"] in filenames,
        "pending": False,
        "when": _date(props.get("created")),
        # The caller's own imagery needs no name, nor does imagery nobody owns.
        "owner_name": _owner_name(owner, user_sub, orgs)
        if owner and owner != user_sub
        else None,
        "can_edit": organisations.can_edit(owner, user_sub, orgs),
    }


def _wants_list_only(request: Request) -> bool:
    """Whether htmx asked for the list alone rather than the whole page.

    Restoring history sends HX-Request too, but needs the page around the list.
    """
    return (
        request.headers.get("HX-Request") == "true"
        and request.headers.get("HX-History-Restore-Request") != "true"
    )


# One URL answers a whole page or a fragment of it, so neither may be cached.
_NO_STORE = CacheControlHeader(no_store=True)
_EDIT_DIALOG = "partials/dialog_edit.html"
_TRANSFER_DIALOG = "partials/dialog_transfer.html"
_DELETE_DIALOG = "partials/dialog_delete.html"
_UPLOAD_DIALOG = "partials/dialog_upload.html"
_NO_UPLOAD = "No upload of yours has that id."
_NOT_UPLOADED = "Only imagery uploaded here can be deleted here."


@dataclass(frozen=True, slots=True)
class _Dialog:
    """A dialog to show over the Manage list, and the status it answers with."""

    template: str
    context: dict[str, Any]
    status_code: int = status.HTTP_200_OK


def _dialog_problem(detail: str) -> dict[str, str]:
    return {"dialog_problem": detail, "dialog_problem_variant": "danger"}


def _signed_out(request: Request) -> Response:
    """Ask the caller to sign in, reloading the page if htmx asked for a part.

    A session can lapse while Manage is open, and the signed-out page pasted
    into the list or a dialog would nest a second page inside the first.
    """
    if _wants_list_only(request):
        return ClientRefresh()
    return HTMXTemplate(
        template_name="imagery_list.html",
        context={
            "problem": "Sign in to manage your imagery.",
            "problem_variant": "info",
        },
        status_code=status.HTTP_401_UNAUTHORIZED,
    )


async def _failed_list(db: AsyncConnection, user_sub: str, page: str) -> dict[str, Any]:
    """Build the list of every upload of the caller's that failed or was abandoned."""
    _, failures = await DbUpload.count_unpublished(db, user_sub)
    paging = listing.window(page, uploads=failures, items=0)
    uploads = await DbUpload.failed(
        db, user_sub, limit=paging.uploads_limit, offset=paging.uploads_offset
    )
    return {
        "rows": [_upload_row(upload) for upload in uploads],
        "paging": paging,
        "page_numbers": listing.page_numbers(paging.page, paging.last),
        "show_failed": True,
    }


async def _list(
    auth_user: object, db: AsyncConnection, request: Request, page: str
) -> tuple[dict[str, Any], int]:
    """Build the caller's Manage list, and the status to answer it with."""
    user_sub = get_user_sub(auth_user)
    orgs_unavailable = False
    try:
        orgs = await organisations.user_organisations(user_sub, session_token(request))
    except organisations.LoginUnavailable:
        # The caller's own imagery can still be listed; only their organisations'
        # is missing, and the page says so.
        log.warning("Could not list organisations from HOT Login", exc_info=True)
        orgs, orgs_unavailable = [], True
    owners = [user_sub, *(org.owner_id for org in orgs)]

    going, failures = await DbUpload.count_unpublished(db, user_sub)
    uploads_count = going + min(failures, listing.FAILURES_SHOWN)
    try:
        paging = listing.window(
            page, uploads_count, await pgstac.count_owned(owners, user_sub)
        )
        items = (
            await pgstac.owned_items(
                owners,
                user_sub,
                limit=paging.items_limit,
                offset=paging.items_offset,
            )
            if paging.items_limit
            else []
        )
    except psycopg.Error:
        log.warning("Could not list imagery from pgstac", exc_info=True)
        return (
            {"problem": _CATALOGUE_DOWN, "problem_variant": "danger"},
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    uploads = (
        await DbUpload.unpublished(
            db, user_sub, limit=paging.uploads_limit, offset=paging.uploads_offset
        )
        if paging.uploads_limit
        else []
    )
    # The way to the older failures follows the last one listed.
    uploads_end_here = (
        paging.uploads_limit > 0
        and paging.uploads_offset + paging.uploads_limit == uploads_count
    )
    filenames = await DbUpload.filenames(db, [item["id"] for item in items])
    rows = [
        *(_upload_row(upload) for upload in uploads),
        *(_item_row(item, user_sub, orgs, filenames) for item in items),
    ]
    return (
        {
            "rows": rows,
            "paging": paging,
            "page_numbers": listing.page_numbers(paging.page, paging.last),
            "pending": any(row["pending"] for row in rows),
            "orgs_unavailable": orgs_unavailable,
            "failures": failures,
            "older_failures": max(0, failures - listing.FAILURES_SHOWN)
            if uploads_end_here
            else 0,
        },
        status.HTTP_200_OK,
    )


async def _answer(
    request: Request, auth_user: object, db: AsyncConnection, dialog: _Dialog
) -> Template:
    """Answer htmx with the dialog alone, and a page load with the list behind it."""
    if _wants_list_only(request):
        return HTMXTemplate(
            template_name=dialog.template,
            context=dialog.context,
            status_code=dialog.status_code,
        )
    page, page_status = await _list(auth_user, db, request, "1")
    return HTMXTemplate(
        template_name="imagery_list.html",
        context={**page, **dialog.context, "dialog_template": dialog.template},
        # A list that would not load is the bigger problem to report.
        status_code=dialog.status_code
        if page_status == status.HTTP_200_OK
        else page_status,
    )


@get(
    "/",
    dependencies={"auth_user": Provide(get_optional_auth_user)},
    cache_control=_NO_STORE,
)
async def manage_page(
    auth_user: object | None,
    db: AsyncConnection,
    request: Request,
    page: FromQuery[str] = "1",
    show: FromQuery[str] = "",
) -> Response:
    """List the caller's imagery: unpublished uploads first, then published Items.

    `show=failed` lists every upload that failed or was abandoned instead.
    """
    if auth_user is None:
        return _signed_out(request)
    if show == "failed":
        context = await _failed_list(db, get_user_sub(auth_user), page)
        status_code = status.HTTP_200_OK
    else:
        context, status_code = await _list(auth_user, db, request, page)
    return HTMXTemplate(
        template_name="partials/imagery_list.html"
        if _wants_list_only(request)
        else "imagery_list.html",
        context=context,
        status_code=status_code,
    )


@get(
    "/{item_id:str}",
    dependencies={"auth_user": Provide(get_optional_auth_user)},
    cache_control=_NO_STORE,
)
async def edit_dialog(
    item_id: str, auth_user: object | None, db: AsyncConnection, request: Request
) -> Response:
    """Open the dialog to correct a published Item, over the Manage list.

    A saved link to deleted imagery opens to when it goes, with nothing to edit.
    An admin can restore it from there, whoever owns it.
    """
    if auth_user is None:
        return _signed_out(request)
    try:
        if is_admin(auth_user):
            item = await _catalogue_item(item_id)
            if item is not None and _expires(item) is not None:
                context = await _deletion_context_for(auth_user, db, item)
                return await _answer(
                    request, auth_user, db, _Dialog(_DELETE_DIALOG, context)
                )
        item, _ = await _editable_item(item_id, auth_user, request)
    except HTTPException as err:
        # Someone followed a link here, so the reason is a dialog, not JSON.
        dialog = _Dialog(
            _EDIT_DIALOG, _dialog_problem(str(err.detail)), err.status_code
        )
    else:
        if _expires(item) is not None:
            dialog = _Dialog(_DELETE_DIALOG, _deletion_context(item))
        else:
            deletable = await _is_upload(db, item_id)
            dialog = _Dialog(
                _EDIT_DIALOG,
                {**_summary(item), **_details_context(item, deletable=deletable)},
            )
    return await _answer(request, auth_user, db, dialog)


@get(
    "/{item_id:str}/transfer",
    dependencies={"auth_user": Provide(get_optional_auth_user)},
    cache_control=_NO_STORE,
)
async def transfer_dialog(
    item_id: str, auth_user: object | None, db: AsyncConnection, request: Request
) -> Response:
    """Open the dialog to hand a published Item to another owner."""
    if auth_user is None:
        return _signed_out(request)
    try:
        item, orgs = await _editable_item(item_id, auth_user, request)
        _refuse_deleted(item)
    except HTTPException as err:
        dialog = _Dialog(
            _TRANSFER_DIALOG, _dialog_problem(str(err.detail)), err.status_code
        )
    else:
        dialog = _Dialog(_TRANSFER_DIALOG, _owner_context(item, auth_user, orgs))
    return await _answer(request, auth_user, db, dialog)


@get(
    "/{item_id:str}/delete",
    dependencies={"auth_user": Provide(get_optional_auth_user)},
    cache_control=_NO_STORE,
)
async def delete_dialog(
    item_id: str, auth_user: object | None, db: AsyncConnection, request: Request
) -> Response:
    """Open the dialog that confirms deleting a published Item."""
    if auth_user is None:
        return _signed_out(request)
    try:
        item, _ = await _editable_item(item_id, auth_user, request, deleting=True)
        if not await _is_upload(db, item_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_UPLOADED
            )
    except HTTPException as err:
        dialog = _Dialog(
            _DELETE_DIALOG, _dialog_problem(str(err.detail)), err.status_code
        )
    else:
        dialog = _Dialog(
            _DELETE_DIALOG, await _deletion_context_for(auth_user, db, item)
        )
    return await _answer(request, auth_user, db, dialog)


async def _visible_upload(
    db: AsyncConnection, upload_id: str, user_sub: str
) -> DbUpload | None:
    """Fetch the caller's upload or a published one, or None for any other id."""
    try:
        upload_id = str(uuid.UUID(upload_id))
    except ValueError:
        # The column is a uuid, so anything else would fail the query.
        return None
    return await DbUpload.get_visible(db, upload_id, user_sub)


async def _published_dialog(
    upload: DbUpload, auth_user: object, request: Request
) -> _Dialog:
    """Show a published upload to whoever Manage lists its Item for, as titled now."""
    user_sub = get_user_sub(auth_user)
    mine = upload.user_sub == user_sub
    try:
        orgs = await _organisations(auth_user, request)
        item = await _catalogue_item(upload.id)
    except HTTPException as err:
        if not mine:
            return _Dialog(
                _UPLOAD_DIALOG, _dialog_problem(str(err.detail)), err.status_code
            )
        return _Dialog(_UPLOAD_DIALOG, _upload_context(upload))
    if item is None:
        # Taken out of the catalogue since, so only its uploader may look.
        if not mine:
            return _Dialog(
                _UPLOAD_DIALOG, _dialog_problem(_NO_UPLOAD), status.HTTP_404_NOT_FOUND
            )
        return _Dialog(_UPLOAD_DIALOG, _upload_context(upload))
    if not mine and not _listed_for(item, user_sub, orgs):
        return _Dialog(
            _UPLOAD_DIALOG, _dialog_problem(_NO_UPLOAD), status.HTTP_404_NOT_FOUND
        )
    return _Dialog(_UPLOAD_DIALOG, _upload_context(upload, _summary(item)["title"]))


def _moment(when: datetime | None) -> str | None:
    if when is None:
        return None
    when = when.astimezone(UTC)
    return f"{_date_label(when)}, {when:%H:%M} UTC"


def _upload_context(upload: DbUpload, title: str | None = None) -> dict[str, Any]:
    """Build what the upload dialog shows: the row, how far it got, and when."""
    row = _upload_row(upload)
    if title:
        row["title"] = title
    ended = upload.status in TERMINAL_STATUSES
    return {
        "upload": row,
        "steps": listing.upload_steps(upload.status),
        "started": _moment(upload.created_at),
        # Nothing writes to an upload once it ends, so its last write is the end.
        "finished": _moment(upload.updated_at) if ended else None,
    }


@get(
    "/uploads/{upload_id:str}",
    dependencies={"auth_user": Provide(get_optional_auth_user)},
    cache_control=_NO_STORE,
)
async def upload_dialog(
    upload_id: str, auth_user: object | None, db: AsyncConnection, request: Request
) -> Response:
    """Open the dialog that follows an upload."""
    if auth_user is None:
        return _signed_out(request)
    upload = await _visible_upload(db, upload_id, get_user_sub(auth_user))
    if upload is None:
        dialog = _Dialog(
            _UPLOAD_DIALOG, _dialog_problem(_NO_UPLOAD), status.HTTP_404_NOT_FOUND
        )
    elif upload.status == UploadStatus.SUCCEEDED:
        dialog = await _published_dialog(upload, auth_user, request)
    else:
        dialog = _Dialog(_UPLOAD_DIALOG, _upload_context(upload))
    return await _answer(request, auth_user, db, dialog)


async def _transfer(
    item_id: str,
    data: TransferForm,
    auth_user: object,
    db: AsyncConnection,
    request: Request,
) -> Template:
    user_sub = get_user_sub(auth_user)
    item, orgs = await _editable_item(item_id, auth_user, request)
    _refuse_deleted(item)
    current = item.get("properties", {}).get(OWNER_FIELD)
    if data.current != (current or ""):
        return _owner_conflict(item, auth_user, orgs)
    if data.owner == current:
        # The form disables this choice, but a second tab can still send it.
        return HTMXTemplate(
            template_name="partials/imagery_owner.html",
            context=_owner_context(item, auth_user, orgs),
            re_target="#imagery-owner",
            re_swap="outerHTML",
        )
    owner = _transfer_target(data.owner, user_sub, orgs)
    # Recorded first, so a refused write rolls the record back with the request.
    await DbImageryChange.create(
        db,
        DbImageryChange(
            item_id=item_id,
            field=OWNER_FIELD,
            actor_sub=user_sub,
            old_value=current,
            new_value=owner,
        ),
    )
    try:
        updated = await pgstac.patch_properties(
            item_id,
            {OWNER_FIELD: owner},
            expect={OWNER_FIELD: current, EXPIRES_FIELD: None},
        )
    except pgstac.ItemChanged:
        # The answer is not an error, so the record is dropped by hand.
        await db.rollback()
        item, orgs = await _editable_item(item_id, auth_user, request)
        _refuse_deleted(item)
        return _owner_conflict(item, auth_user, orgs)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    log.info("Transferred %s from %s to %s by %s", item_id, current, owner, user_sub)
    moved_to = _owner_name(owner, user_sub, orgs)
    message = f"Transferred {_summary(updated)['title']} to {moved_to}. {_MAP_FOLLOWS}"
    # A member who is not a manager loses edit rights once it is handed over.
    if not organisations.can_edit(owner, user_sub, orgs):
        message += f" Only an owner or manager of {moved_to} can change it now."
    return _done(message)


def _owner_conflict(
    item: dict[str, Any], auth_user: object, orgs: list[organisations.Organisation]
) -> Template:
    """Show the owner as it is now, rather than ask to close and open again."""
    context = _owner_context(item, auth_user, orgs)
    context["conflict"] = (
        "The owner of this imagery changed while you had it open. It now belongs "
        f"to {context['owner_name']}."
    )
    return HTMXTemplate(
        template_name="partials/imagery_owner.html",
        context=context,
        re_target="#imagery-owner",
        re_swap="outerHTML",
        status_code=status.HTTP_409_CONFLICT,
    )


@post("/{item_id:str}/owner", status_code=status.HTTP_200_OK)
async def transfer_imagery(
    item_id: str,
    data: Annotated[TransferForm, Body(media_type=RequestEncodingType.URL_ENCODED)],
    auth_user: object,
    db: AsyncConnection,
    request: Request,
) -> Template:
    """Transfer published imagery to another owner."""
    _require_htmx(request)
    try:
        return await _transfer(item_id, data, auth_user, db, request)
    except HTTPException as err:
        return _left_the_dialog(err)


def _details_conflict(item: dict[str, Any], *, deletable: bool) -> Template:
    """Show the details as they are now, rather than ask to close and open again."""
    return HTMXTemplate(
        template_name="partials/imagery_details.html",
        context={
            **_details_context(item, deletable=deletable),
            "conflict": (
                "Someone changed this imagery while you had it open. The form now "
                "shows the latest details. Make your change again."
            ),
        },
        re_target="#imagery-details",
        re_swap="outerHTML",
        status_code=status.HTTP_409_CONFLICT,
    )


async def _save_details(
    item_id: str,
    data: DetailsForm,
    auth_user: object,
    db: AsyncConnection,
    request: Request,
) -> Template:
    user_sub = get_user_sub(auth_user)
    item, _ = await _editable_item(item_id, auth_user, request)
    _refuse_deleted(item)
    current = item.get("properties", {}).get(OWNER_FIELD)

    try:
        edit = MetadataEdit(**data.edited())
    except ValidationError as err:
        field = str(err.errors()[0]["loc"][0])
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=_INVALID[field]
        ) from None

    if changed_meanwhile(item, edit, data.seen()):
        return _details_conflict(item, deletable=await _is_upload(db, item_id))

    try:
        edits = item_changes(item, edit)
    except (LicenceNotOffered, LicenceMoreRestrictive, LicenceNotChangeable) as err:
        # The request is well formed; the licence rule refuses it.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=_LICENCE_REFUSED[type(err)],
        ) from None

    if not edits.properties:
        return HTMXTemplate(
            template_name="partials/imagery_details.html",
            context={
                **_details_context(item, deletable=await _is_upload(db, item_id)),
                "unchanged": True,
            },
            re_target="#imagery-details",
            re_swap="outerHTML",
        )

    # Recorded first, so a refused write rolls the rows back with the request.
    for field, old, new in edits.history:
        await DbImageryChange.create(
            db,
            DbImageryChange(
                item_id=item_id,
                field=field,
                actor_sub=user_sub,
                old_value=old,
                new_value=new,
            ),
        )
    try:
        # Also refuses an Item transferred or deleted since it was checked.
        updated = await pgstac.patch_properties(
            item_id,
            dict(edits.properties),
            expect={**edits.expected, OWNER_FIELD: current, EXPIRES_FIELD: None},
        )
    except pgstac.ItemChanged:
        # The answer is not an error, so the records are dropped by hand.
        await db.rollback()
        item, _ = await _editable_item(item_id, auth_user, request)
        _refuse_deleted(item)
        return _details_conflict(item, deletable=await _is_upload(db, item_id))
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    log.info(
        "Edited %s on %s by %s",
        ", ".join(f for f, _, _ in edits.history),
        item_id,
        user_sub,
    )
    return _done(f"Saved the details of {_summary(updated)['title']}. {_MAP_FOLLOWS}")


@post("/{item_id:str}/details", status_code=status.HTTP_200_OK)
async def save_details(
    item_id: str,
    data: Annotated[DetailsForm, Body(media_type=RequestEncodingType.URL_ENCODED)],
    auth_user: object,
    db: AsyncConnection,
    request: Request,
) -> Template:
    """Correct the details of published imagery."""
    _require_htmx(request)
    try:
        return await _save_details(item_id, data, auth_user, db, request)
    except HTTPException as err:
        return _left_the_dialog(err)


async def _delete(
    item_id: str, auth_user: object, db: AsyncConnection, request: Request
) -> Template:
    user_sub = get_user_sub(auth_user)
    item, _ = await _editable_item(item_id, auth_user, request, deleting=True)
    if not await _is_upload(db, item_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_UPLOADED)
    props = item.get("properties", {})
    if _expires(item) is not None:
        # Deleted from another tab since. The first date stays, and the dialog shows it.
        return HTMXTemplate(
            template_name="partials/imagery_deletion.html",
            context=await _deletion_context_for(auth_user, db, item),
            re_target="#imagery-deletion",
            re_swap="outerHTML",
        )
    expires = datetime.now(UTC) + timedelta(days=GRACE_PERIOD_DAYS)
    # Recorded first, so a refused write rolls the record back with the request.
    await DbImageryChange.create(
        db,
        DbImageryChange(
            item_id=item_id,
            field=EXPIRES_FIELD,
            actor_sub=user_sub,
            old_value=props.get(EXPIRES_FIELD),
            new_value=pgstac.expires_value(expires),
        ),
    )
    try:
        updated = await pgstac.set_expires(
            item_id,
            expires,
            expect={
                OWNER_FIELD: props.get(OWNER_FIELD),
                EXPIRES_FIELD: props.get(EXPIRES_FIELD),
            },
        )
    except pgstac.ItemChanged:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=_CHANGED_MEANWHILE
        ) from None
    if updated is None:
        # The answer is not an error, so the record is dropped by hand.
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    log.info("Deleted %s by %s", item_id, user_sub)
    return _done(
        f"Deleted {_summary(updated)['title']}. It leaves the map when the global "
        f"mosaic next rebuilds and is removed for good on {_date_label(expires)}."
    )


@post("/{item_id:str}/delete", status_code=status.HTTP_200_OK)
async def delete_imagery(
    item_id: str,
    auth_user: object,
    db: AsyncConnection,
    request: Request,
) -> Template:
    """Delete imagery; it is purged for good when the grace period ends."""
    _require_htmx(request)
    try:
        return await _delete(item_id, auth_user, db, request)
    except HTTPException as err:
        return _left_the_dialog(err)


_ADMINS_ONLY = "Only an OAM admin can restore deleted imagery."
_NOT_DELETED = "This imagery is not deleted, so there is nothing to restore."
_PURGE_BEGAN = (
    "This imagery is already being removed for good, so it can no longer be restored."
)


async def _restore(item_id: str, auth_user: object, db: AsyncConnection) -> Template:
    if not is_admin(auth_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_ADMINS_ONLY)
    user_sub = get_user_sub(auth_user)
    item = await _catalogue_item(item_id)
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    if _expires(item) is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_NOT_DELETED)
    # A purge that began is finished whatever `expires` says. Locked, so one
    # cannot begin before this request commits.
    if await _purge_began(db, item_id, lock=True):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_PURGE_BEGAN)
    expires = item["properties"][EXPIRES_FIELD]
    # Recorded first, so a refused write rolls the record back with the request.
    await DbImageryChange.create(
        db,
        DbImageryChange(
            item_id=item_id,
            field=EXPIRES_FIELD,
            actor_sub=user_sub,
            old_value=expires,
            new_value=None,
        ),
    )
    try:
        restored = await pgstac.clear_expires(item_id, expect={EXPIRES_FIELD: expires})
    except pgstac.ItemChanged:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=_CHANGED_MEANWHILE
        ) from None
    if restored is None:
        # The answer is not an error, so the record is dropped by hand.
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    log.info("Restored %s by %s", item_id, user_sub)
    return _done(
        f"Restored {_summary(restored)['title']}. It returns to the map when the "
        "global mosaic next rebuilds."
    )


@post("/{item_id:str}/restore", status_code=status.HTTP_200_OK)
async def restore_imagery(
    item_id: str,
    auth_user: object,
    db: AsyncConnection,
    request: Request,
) -> Template:
    """Undo a deletion before its purge begins; only an admin can."""
    _require_htmx(request)
    try:
        return await _restore(item_id, auth_user, db)
    except HTTPException as err:
        return _left_the_dialog(err)


imagery_router = Router(
    path="/imagery",
    route_handlers=[
        manage_page,
        edit_dialog,
        transfer_dialog,
        delete_dialog,
        upload_dialog,
        transfer_imagery,
        save_details,
        delete_imagery,
        restore_imagery,
    ],
    dependencies={
        "db": Provide(db_conn),
        "auth_user": Provide(login_required),
    },
)
