"""The Manage tab: the caller's imagery, unpublished uploads first."""

import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import psycopg
import pytest
from litestar import Router
from litestar import status_codes as status
from litestar.di import Provide
from litestar.exceptions import HTTPException
from litestar.plugins.htmx import HTMXPlugin
from litestar.plugins.jinja import JinjaTemplateEngine
from litestar.template.config import TemplateConfig
from litestar.testing import create_test_client
from psycopg import AsyncConnection

import app
from app.auth import auth_deps, organisations
from app.db.models import DbUpload
from app.htmx.page_routes import page_router, upload_page
from app.imagery import listing, routes
from app.imagery.routes import OWNER_FIELD
from app.main import _configure_templates, _htmx_exception_handler
from app.uploads import pgstac

_HTMX = {"HX-Request": "true"}
# A dialog the server sends already open, however the template wraps it.
_OPEN_DIALOG = re.compile(r"<wa-dialog\s+open\b")


def _no_db() -> AsyncConnection:
    return MagicMock(spec=AsyncConnection)


def _item(item_id: str, owner: str, **props) -> dict:
    return {
        "id": item_id,
        "properties": {
            "title": item_id,
            "datetime": "2026-05-01T00:00:00Z",
            "created": "2026-11-20T10:00:00Z",
            OWNER_FIELD: owner,
            **props,
        },
        "assets": {"thumbnail": {"href": f"https://tiles.example/{item_id}.png"}},
    }


@pytest.fixture
def account() -> dict:
    return {"sub": f"hotosm|{uuid.uuid4()}", "name": "A Name"}


@pytest.fixture
def signed_in(monkeypatch):
    """Sign the given account in for requests through the client."""

    def _as(account: dict | None):
        async def current_user(request):
            return account

        monkeypatch.setattr(auth_deps, "_auth_disabled", lambda: False)
        monkeypatch.setattr(auth_deps, "get_current_user", current_user)
        monkeypatch.setattr(auth_deps, "get_current_user_optional", current_user)

    return _as


@pytest.fixture
def member_of(monkeypatch):
    """Make Login report the caller as a member of the given organisations."""

    def _set(*orgs: organisations.Organisation):
        async def fake(user_sub, session_token):
            return list(orgs)

        monkeypatch.setattr(organisations, "user_organisations", fake)

    return _set


@pytest.fixture
def imagery(monkeypatch):
    """Both sources faked: upload rows and catalogue Items, in list order."""
    state = {
        "uploads": [],
        "items": [],
        "filenames": {},
        "owners": None,
        "uploader": None,
    }

    def by_outcome():
        broke = [
            u for u in state["uploads"] if u.status in ("Failed", "Error", "Aborted")
        ]
        return [u for u in state["uploads"] if u not in broke], broke

    async def count_unpublished(db, user_sub):
        going, broke = by_outcome()
        return len(going), len(broke)

    async def unpublished(db, user_sub, *, limit, offset):
        going, broke = by_outcome()
        return [*going, *broke][offset : offset + limit]

    async def failed(db, user_sub, *, limit, offset):
        return by_outcome()[1][offset : offset + limit]

    async def filenames(db, ids):
        return {i: name for i, name in state["filenames"].items() if i in ids}

    async def count_owned(owner_ids, uploader_id):
        state["owners"], state["uploader"] = owner_ids, uploader_id
        return len(state["items"])

    async def owned_items(owner_ids, uploader_id, *, limit, offset):
        return state["items"][offset : offset + limit]

    monkeypatch.setattr(DbUpload, "count_unpublished", count_unpublished)
    monkeypatch.setattr(DbUpload, "unpublished", unpublished)
    monkeypatch.setattr(DbUpload, "failed", failed)
    monkeypatch.setattr(DbUpload, "filenames", filenames)
    monkeypatch.setattr(pgstac, "count_owned", count_owned)
    monkeypatch.setattr(pgstac, "owned_items", owned_items)
    return state


@pytest.fixture
def published(monkeypatch):
    """One published Item, as the edit and transfer dialogs read it."""

    def _store(owner: str, **props) -> dict:
        item = _item("item-1", owner, **props)

        async def get_item(item_id):
            return item if item_id == item["id"] else None

        monkeypatch.setattr(pgstac, "get_item", get_item)
        return item

    return _store


@pytest.fixture
def own_uploads(monkeypatch):
    """The uploads behind the detail dialog, by id."""
    store = SimpleNamespace(uploads={}, asked=[])

    async def get_visible(db, upload_id, user_sub):
        store.asked.append(upload_id)
        upload = store.uploads.get(upload_id)
        if upload and (upload.user_sub == user_sub or upload.status == "Succeeded"):
            return upload
        return None

    async def no_item(item_id):
        return None

    monkeypatch.setattr(DbUpload, "get_visible", get_visible)
    monkeypatch.setattr(pgstac, "get_item", no_item)
    return store


def _upload(account: dict, **fields) -> DbUpload:
    return DbUpload(
        id=str(uuid.uuid4()),
        user_sub=account["sub"],
        title="Ward 5",
        filename="w.tif",
        created_at=datetime(2026, 11, 26, 10, 35, tzinfo=UTC),
        **fields,
    )


@pytest.fixture
def client():
    return create_test_client(
        route_handlers=[
            Router(
                path="/imagery",
                route_handlers=[
                    routes.manage_page,
                    routes.edit_dialog,
                    routes.transfer_dialog,
                    routes.upload_dialog,
                ],
                dependencies={"db": Provide(_no_db, sync_to_thread=False)},
            )
        ],
        plugins=[HTMXPlugin()],
        template_config=TemplateConfig(
            directory=Path(app.__file__).parent / "templates",
            engine=JinjaTemplateEngine,
            engine_callback=_configure_templates,
        ),
        exception_handlers={HTTPException: _htmx_exception_handler},
    )


def test_unpublished_uploads_come_before_published_imagery(
    client, account, signed_in, member_of, imagery
):
    signed_in(account)
    member_of()
    imagery["uploads"] = [
        DbUpload(
            id=str(uuid.uuid4()),
            title="Still checking",
            filename="a.tif",
            status="Validating",
            created_at=datetime(2026, 11, 26, 10, 35, tzinfo=UTC),
        )
    ]
    imagery["items"] = [_item("ward-5", account["sub"])]
    imagery["filenames"] = {"ward-5": "ward5.tif"}

    with client:
        resp = client.get("/imagery")

    assert resp.status_code == status.HTTP_200_OK
    assert resp.text.index("Still checking") < resp.text.index("ward-5")
    assert ">Checking</wa-tag" in resp.text
    assert "Validating" not in resp.text
    assert 'aria-current="page">Manage' in resp.text
    assert "ward5.tif" in resp.text
    assert 'href="/imagery/ward-5"' in resp.text
    # Something is still processing, so the list asks again.
    assert "every 5s" in resp.text


def test_a_list_with_nothing_processing_is_not_polled(
    client, account, signed_in, member_of, imagery
):
    signed_in(account)
    member_of()
    imagery["uploads"] = [
        DbUpload(id=str(uuid.uuid4()), title="Broke", filename="b.tif", status="Failed")
    ]
    imagery["items"] = [_item("ward-5", account["sub"])]

    with client:
        resp = client.get("/imagery")

    assert "every 5s" not in resp.text
    assert "Broke" in resp.text


def _uploads(status: str, count: int) -> list[DbUpload]:
    return [
        DbUpload(
            id=str(uuid.uuid4()),
            title=f"{status} {n:02}",
            filename=f"{n}.tif",
            status=status,
        )
        for n in range(count)
    ]


def test_old_failures_leave_the_list_to_published_imagery(
    client, account, signed_in, member_of, imagery
):
    signed_in(account)
    member_of()
    imagery["uploads"] = _uploads("Failed", 23)
    imagery["items"] = [_item("ward-5", account["sub"])]

    with client:
        resp = client.get("/imagery")

    assert "Failed 02" in resp.text
    assert "Failed 03" not in resp.text
    assert "20 older uploads did not finish." in resp.text
    assert 'href="/imagery?show=failed"' in resp.text
    assert "Show all 23 unfinished uploads" in resp.text
    assert resp.text.index("Show all 23") < resp.text.index("ward-5")
    # The rest are counted in their own view, not here.
    assert "1-4 of 4" in resp.text


def test_a_few_failures_are_all_listed(client, account, signed_in, member_of, imagery):
    signed_in(account)
    member_of()
    imagery["uploads"] = _uploads("Failed", listing.FAILURES_SHOWN)

    with client:
        resp = client.get("/imagery")

    assert "Failed 02" in resp.text
    assert "show=failed" not in resp.text


def test_the_way_to_older_failures_follows_the_last_one_listed(
    client, account, signed_in, member_of, imagery
):
    signed_in(account)
    member_of()
    imagery["uploads"] = [*_uploads("Converting", 18), *_uploads("Failed", 4)]
    imagery["items"] = [_item("ward-5", account["sub"])]

    with client:
        first = client.get("/imagery")
        second = client.get("/imagery?page=2")

    assert "Failed 01" in first.text
    assert "show=failed" not in first.text
    assert "1 older upload did not finish." in second.text
    assert second.text.index("Failed 02") < second.text.index("show=failed")


def test_failed_uploads_have_a_list_of_their_own(
    client, account, signed_in, imagery, monkeypatch
):
    signed_in(account)

    async def unneeded(*args, **kwargs):
        raise AssertionError("Failed uploads need neither Login nor the catalogue.")

    monkeypatch.setattr(organisations, "user_organisations", unneeded)
    monkeypatch.setattr(pgstac, "count_owned", unneeded)
    imagery["uploads"] = [*_uploads("Converting", 1), *_uploads("Error", 23)]

    with client:
        resp = client.get("/imagery?show=failed")
        second = client.get("/imagery?show=failed&page=2", headers=_HTMX)

    assert resp.status_code == status.HTTP_200_OK
    assert "Unfinished uploads" in resp.text
    assert 'href="/imagery">' in resp.text
    assert "Error 19" in resp.text
    assert "Error 20" not in resp.text
    assert "Converting 00" not in resp.text
    assert "1-20 of 23" in resp.text
    # Paging and refreshing both stay among the failures.
    assert 'href="/imagery?show=failed&page=2"' in resp.text
    assert 'hx-get="/imagery?show=failed&page=1&refresh=1"' in resp.text
    assert "Error 20" in second.text
    assert "oam-tabs" not in second.text


def test_no_failed_uploads_says_so(client, account, signed_in, imagery):
    signed_in(account)

    with client:
        resp = client.get("/imagery?show=failed")

    assert "You have no unfinished uploads." in resp.text
    assert "You have no imagery yet." not in resp.text


def test_an_abandoned_upload_is_listed_as_it_ended_not_as_a_failure(
    client, account, signed_in, member_of, imagery
):
    signed_in(account)
    member_of()
    imagery["uploads"] = [*_uploads("Converting", 1), *_uploads("Aborted", 1)]
    imagery["items"] = [_item("ward-5", account["sub"])]

    with client:
        resp = client.get("/imagery")

    text = resp.text
    assert text.index("Converting 00") < text.index("Aborted 00") < text.index("ward-5")
    assert '<wa-tag variant="neutral" size="s"\n              >Aborted</wa-tag' in text


def test_htmx_gets_the_list_alone_unless_it_restores_history(
    client, account, signed_in, member_of, imagery
):
    signed_in(account)
    member_of()
    imagery["items"] = [_item("ward-5", account["sub"])]

    with client:
        swap = client.get("/imagery", headers=_HTMX)
        restore = client.get(
            "/imagery", headers={**_HTMX, "HX-History-Restore-Request": "true"}
        )

    assert 'id="imagery-list"' in swap.text
    assert "oam-tabs" not in swap.text
    assert "oam-tabs" in restore.text


def test_an_item_with_odd_providers_does_not_take_the_list_down(
    client, account, signed_in, member_of, imagery
):
    signed_in(account)
    member_of()
    imagery["items"] = [
        _item("odd-item", account["sub"], providers="Mappers"),
        _item("ward-5", account["sub"]),
    ]

    with client:
        resp = client.get("/imagery")

    assert resp.status_code == status.HTTP_200_OK
    assert "odd-item" in resp.text
    assert "ward-5" in resp.text


def test_the_page_in_the_url_is_the_page_shown(
    client, account, signed_in, member_of, imagery
):
    signed_in(account)
    member_of()
    imagery["items"] = [_item(f"item-{n:02}", account["sub"]) for n in range(45)]

    with client:
        resp = client.get("/imagery?page=2")
        last = client.get("/imagery?page=99")

    assert 'aria-current="page">2<' in resp.text
    assert "item-20" in resp.text
    assert "item-19" not in resp.text
    assert 'href="/imagery?page=3"' in resp.text
    assert "21-40 of 45" in resp.text
    # A page past the end shows the last one.
    assert 'aria-current="page">3<' in last.text


def test_organisation_imagery_is_editable_only_by_its_managers(
    client, account, signed_in, member_of, imagery
):
    signed_in(account)
    member_of(
        organisations.Organisation(id="org-1", name="Mappers", role="member"),
        organisations.Organisation(id="org-2", name="Editors", role="manager"),
    )
    imagery["items"] = [
        _item("members-item", "hotosm-org|org-1"),
        _item("managers-item", "hotosm-org|org-2"),
    ]

    with client:
        resp = client.get("/imagery")

    assert imagery["owners"] == [account["sub"], "hotosm-org|org-1", "hotosm-org|org-2"]
    assert "Mappers" in resp.text
    assert 'href="/imagery/managers-item"' in resp.text
    assert 'href="/imagery/members-item"' not in resp.text


def test_without_login_the_list_is_your_own_with_a_warning(
    client, account, signed_in, imagery, monkeypatch
):
    signed_in(account)

    async def unavailable(user_sub, session_token):
        raise organisations.LoginUnavailable

    monkeypatch.setattr(organisations, "user_organisations", unavailable)
    imagery["items"] = [_item("ward-5", account["sub"])]

    with client:
        resp = client.get("/imagery")

    assert resp.status_code == status.HTTP_200_OK
    assert imagery["owners"] == [account["sub"]]
    assert "HOT Login is not answering" in resp.text
    assert "ward-5" in resp.text


def test_a_catalogue_that_does_not_answer_is_a_503(
    client, account, signed_in, member_of, imagery, monkeypatch
):
    signed_in(account)
    member_of()

    async def down(owner_ids, uploader_id):
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(pgstac, "count_owned", down)

    with client:
        resp = client.get("/imagery")

    assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "The catalogue is not answering" in resp.text


def test_signed_out_is_asked_to_sign_in(client, signed_in, imagery):
    signed_in(None)

    with client:
        resp = client.get("/imagery")

    assert resp.status_code == status.HTTP_401_UNAUTHORIZED
    assert "Sign in to manage your imagery." in resp.text


def test_no_imagery_says_where_to_start(client, account, signed_in, member_of, imagery):
    signed_in(account)
    member_of()

    with client:
        resp = client.get("/imagery")

    assert "You have no imagery yet." in resp.text
    assert "oam-pager" not in resp.text


def test_the_upload_tab_leaves_tracking_to_manage(member_of, account):
    member_of()
    client = create_test_client(
        route_handlers=[upload_page],
        template_config=TemplateConfig(
            directory=Path(app.__file__).parent / "templates",
            engine=JinjaTemplateEngine,
            engine_callback=_configure_templates,
        ),
        dependencies={"auth_user": Provide(lambda: account, sync_to_thread=False)},
    )

    with client:
        resp = client.get("/")

    assert 'aria-current="page">Upload' in resp.text
    assert 'href="/imagery"' in resp.text
    assert 'id="uploads-list"' not in resp.text
    assert "Your uploads" not in resp.text


def test_the_uploads_list_route_is_gone():
    """Manage lists uploads now; nothing polls the old partial."""
    paths = {route.path for route in page_router.routes}

    assert "/uploads" not in paths
    assert "/uploads/anonymous" in paths


def test_a_link_to_imagery_opens_its_edit_dialog_over_the_list(
    client, account, signed_in, member_of, imagery, published
):
    signed_in(account)
    member_of()
    imagery["items"] = [published(account["sub"])]

    with client:
        resp = client.get("/imagery/item-1")

    assert resp.status_code == status.HTTP_200_OK
    assert "oam-tabs" in resp.text
    assert 'id="imagery-list"' in resp.text
    assert _OPEN_DIALOG.search(resp.text)
    assert 'hx-post="/imagery/item-1/details"' in resp.text


def test_an_admin_following_a_link_to_deleted_imagery_can_restore_it(
    client, account, signed_in, member_of, imagery, published, admins
):
    admin = {**account, "email": "admin@example.org", "email_verified": True}
    signed_in(admin)
    admins("admin@example.org")
    member_of()
    published("hotosm|someone-else", expires="2999-12-23T10:00:00Z")

    # The deleted items are not listed anywhere, admin reach them by direct link
    with client:
        resp = client.get("/imagery/item-1")

    assert resp.status_code == status.HTTP_200_OK
    assert 'id="imagery-list"' in resp.text
    assert _OPEN_DIALOG.search(resp.text)
    assert 'hx-post="/imagery/item-1/restore"' in resp.text


def test_htmx_gets_the_edit_dialog_alone(
    client, account, signed_in, member_of, published
):
    signed_in(account)
    member_of()
    published(account["sub"])

    with client:
        resp = client.get("/imagery/item-1", headers=_HTMX)

    assert _OPEN_DIALOG.search(resp.text)
    assert "oam-tabs" not in resp.text
    assert 'hx-get="/imagery/item-1/transfer"' in resp.text
    assert 'data-dialog="close"' in resp.text


def test_imagery_the_caller_cannot_edit_is_explained_in_the_dialog(
    client, account, signed_in, member_of, published
):
    signed_in(account)
    member_of(organisations.Organisation(id="org-1", name="Mappers", role="member"))
    published("hotosm-org|org-1")

    with client:
        resp = client.get("/imagery/item-1", headers=_HTMX)

    assert resp.status_code == status.HTTP_403_FORBIDDEN
    assert _OPEN_DIALOG.search(resp.text)
    assert "wa-callout" in resp.text
    assert "hx-post" not in resp.text


def test_the_transfer_dialog_goes_back_to_editing(
    client, account, signed_in, member_of, published
):
    signed_in(account)
    member_of(organisations.Organisation(id="org-1", name="Mappers", role="manager"))
    published(account["sub"], title="Ward 5 <ortho>")

    with client:
        resp = client.get("/imagery/item-1/transfer", headers=_HTMX)

    assert 'hx-post="/imagery/item-1/owner"' in resp.text
    assert "Move <strong>Ward 5 &lt;ortho&gt;</strong> to another owner" in resp.text
    assert 'label="New owner"' in resp.text
    assert 'hx-get="/imagery/item-1"' in resp.text


def test_with_nobody_to_transfer_to_the_dialog_offers_a_way_back(
    client, account, signed_in, member_of, published
):
    signed_in(account)
    member_of()
    published(account["sub"])

    with client:
        resp = client.get("/imagery/item-1/transfer", headers=_HTMX)

    assert "You do not belong to an organisation" in resp.text
    assert 'hx-get="/imagery/item-1"' in resp.text
    assert "hx-post" not in resp.text


def test_an_upload_in_progress_shows_where_it_got_to(
    client, account, signed_in, own_uploads
):
    signed_in(account)
    upload = _upload(
        account,
        status="Converting",
        message="Converting to Cloud-Optimized GeoTIFF…",
        updated_at=datetime(2026, 11, 26, 10, 50, tzinfo=UTC),
    )
    own_uploads.uploads[upload.id] = upload

    with client:
        resp = client.get(f"/imagery/uploads/{upload.id}", headers=_HTMX)

    assert resp.status_code == status.HTTP_200_OK
    assert _OPEN_DIALOG.search(resp.text)
    assert "26 Nov 2026, 10:35 UTC" in resp.text
    assert 'class="oam-steps__current"' in resp.text
    assert "Converting to Cloud-Optimized GeoTIFF…" in resp.text
    # The last write is not when this step began, so it is not shown as one.
    assert "Finished" not in resp.text
    assert "10:50" not in resp.text
    # It keeps asking until the upload stops, without reopening the dialog.
    assert 'hx-trigger="every 5s"' in resp.text
    assert 'hx-select="#upload-detail"' in resp.text
    assert f'hx-get="/imagery/uploads/{upload.id}?refresh=1"' in resp.text
    assert resp.headers["cache-control"] == "no-store"


def test_a_failed_upload_says_what_went_wrong(client, account, signed_in, own_uploads):
    signed_in(account)
    upload = _upload(
        account, status="Failed", message="The GeoTIFF has no georeferencing."
    )
    own_uploads.uploads[upload.id] = upload

    with client:
        resp = client.get(f"/imagery/uploads/{upload.id}", headers=_HTMX)

    assert "Something went wrong" in resp.text
    assert "The GeoTIFF has no georeferencing." in resp.text
    # In the body a refresh swaps, so a failure that lands while open shows.
    body = resp.text[resp.text.index('id="upload-detail"') :]
    assert '<wa-tag variant="danger"' in body
    assert "oam-steps" not in resp.text
    assert "every 5s" not in resp.text


def _catalogued(monkeypatch, item: dict | None) -> None:
    async def get_item(item_id):
        return item

    monkeypatch.setattr(pgstac, "get_item", get_item)


def test_a_published_upload_shows_every_step_done(  # noqa: PLR0913
    client, account, signed_in, member_of, own_uploads, monkeypatch
):
    signed_in(account)
    member_of()
    upload = _upload(
        account,
        status="Succeeded",
        updated_at=datetime(2026, 11, 26, 11, 2, tzinfo=UTC),
    )
    own_uploads.uploads[upload.id] = upload
    _catalogued(monkeypatch, _item(upload.id, account["sub"], title="Renamed since"))

    with client:
        resp = client.get(f"/imagery/uploads/{upload.id}", headers=_HTMX)

    assert resp.text.count('class="oam-steps__done"') == 4
    assert "<dt>Finished</dt>" in resp.text
    assert "26 Nov 2026, 11:02 UTC" in resp.text
    assert "w.tif" in resp.text
    assert '<span slot="label">Renamed since</span>' in resp.text
    assert "Edit imagery" not in resp.text
    assert "every 5s" not in resp.text


@pytest.mark.parametrize("role", ["member", "manager"])
def test_organisation_imagery_shows_its_steps_to_the_organisation(  # noqa: PLR0913
    client, account, signed_in, member_of, own_uploads, monkeypatch, role
):
    signed_in(account)
    member_of(organisations.Organisation(id="org-1", name="Mappers", role=role))
    upload = _upload({"sub": "hotosm|a-colleague"}, status="Succeeded")
    own_uploads.uploads[upload.id] = upload
    _catalogued(monkeypatch, _item(upload.id, "hotosm-org|org-1"))

    with client:
        resp = client.get(f"/imagery/uploads/{upload.id}", headers=_HTMX)

    assert resp.status_code == status.HTTP_200_OK
    assert resp.text.count('class="oam-steps__done"') == 4


def test_a_deleted_upload_is_not_found_for_a_colleague(  # noqa: PLR0913
    client, account, signed_in, member_of, own_uploads, monkeypatch
):
    signed_in(account)
    member_of(organisations.Organisation(id="org-1", name="Mappers", role="manager"))
    upload = _upload({"sub": "hotosm|a-colleague"}, status="Succeeded")
    own_uploads.uploads[upload.id] = upload
    item = _item(upload.id, "hotosm-org|org-1")
    item["properties"]["expires"] = "2099-01-01T00:00:00Z"
    _catalogued(monkeypatch, item)

    with client:
        resp = client.get(f"/imagery/uploads/{upload.id}", headers=_HTMX)

    assert resp.status_code == status.HTTP_404_NOT_FOUND


def test_a_published_upload_manage_does_not_list_is_not_found(  # noqa: PLR0913
    client, account, signed_in, member_of, own_uploads, monkeypatch
):
    signed_in(account)
    member_of()
    upload = _upload({"sub": "hotosm|a-stranger"}, status="Succeeded")
    own_uploads.uploads[upload.id] = upload
    _catalogued(monkeypatch, _item(upload.id, "hotosm|a-stranger"))

    with client:
        resp = client.get(f"/imagery/uploads/{upload.id}", headers=_HTMX)

    assert resp.status_code == status.HTTP_404_NOT_FOUND
    assert "oam-steps" not in resp.text


@pytest.mark.parametrize(("whose", "expected"), [("mine", 200), ("a colleague's", 503)])
def test_a_catalogue_that_does_not_answer(  # noqa: PLR0913
    client, account, signed_in, member_of, own_uploads, monkeypatch, whose, expected
):
    """Its uploader still sees how it went, but no one else can be checked."""
    signed_in(account)
    member_of()
    uploader = account if whose == "mine" else {"sub": "hotosm|a-colleague"}
    upload = _upload(uploader, status="Succeeded")
    own_uploads.uploads[upload.id] = upload

    async def down(item_id):
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(pgstac, "get_item", down)

    with client:
        resp = client.get(f"/imagery/uploads/{upload.id}", headers=_HTMX)

    assert resp.status_code == expected
    if whose == "mine":
        assert '<span slot="label">Ward 5</span>' in resp.text
    else:
        assert "The catalogue is not answering." in resp.text


def test_published_imagery_opens_its_upload_unless_it_was_ingested(
    client, account, signed_in, member_of, imagery
):
    signed_in(account)
    member_of()
    uploaded = str(uuid.uuid4())
    imagery["items"] = [
        _item(uploaded, account["sub"]),
        _item("legacy-7", account["sub"]),
    ]
    imagery["filenames"] = {uploaded: "ward5.tif"}

    with client:
        resp = client.get("/imagery")

    assert f'hx-get="/imagery/uploads/{uploaded}"' in resp.text
    assert 'hx-get="/imagery/uploads/legacy-7"' not in resp.text
    assert resp.text.count('<wa-tag variant="success" size="s">Published</wa-tag>') == 2


@pytest.mark.parametrize("whose", ["someone else", "nobody", "not a uuid"])
def test_an_upload_that_is_not_yours_is_not_found(
    client, account, signed_in, own_uploads, whose
):
    signed_in(account)
    upload = _upload({"sub": "hotosm|someone-else"}, status="Failed")
    own_uploads.uploads[upload.id] = upload
    upload_id = {
        "someone else": upload.id,
        "nobody": str(uuid.uuid4()),
        "not a uuid": "not-a-uuid",
    }[whose]

    with client:
        resp = client.get(f"/imagery/uploads/{upload_id}", headers=_HTMX)

    assert resp.status_code == status.HTTP_404_NOT_FOUND
    assert "No upload of yours has that id." in resp.text
    # A refresh that finds nothing still has a body to swap in.
    assert 'id="upload-detail"' in resp.text
    # An id the uuid column would refuse never reaches the database.
    assert "not-a-uuid" not in own_uploads.asked


def test_the_upload_route_is_not_taken_for_an_item(
    client, account, signed_in, member_of, own_uploads, imagery
):
    signed_in(account)
    member_of()
    upload = _upload(account, status="Validating")
    own_uploads.uploads[upload.id] = upload

    with client:
        resp = client.get(f"/imagery/uploads/{upload.id}")

    assert resp.status_code == status.HTTP_200_OK
    assert "No published imagery has that id." not in resp.text
    assert "Check the imagery" in resp.text
    # A page load puts the list behind the dialog.
    assert "oam-tabs" in resp.text


def test_the_list_opens_its_dialogs_and_follows_their_changes(
    client, account, signed_in, member_of, imagery
):
    signed_in(account)
    member_of()
    failed = DbUpload(
        id=str(uuid.uuid4()),
        title="Broke",
        filename="b.tif",
        status="Failed",
        message="The GeoTIFF has no georeferencing.",
    )
    imagery["uploads"] = [failed]
    imagery["items"] = [_item("ward-5", account["sub"])]

    with client:
        resp = client.get("/imagery")

    assert f'hx-get="/imagery/uploads/{failed.id}"' in resp.text
    assert 'hx-get="/imagery/ward-5"' in resp.text
    assert 'hx-target="#imagery-dialog"' in resp.text
    assert 'hx-get="/imagery?page=1&refresh=1"' in resp.text
    # Asks again after a dialog changes imagery, even with nothing processing.
    assert "imagery-changed from:body" in resp.text
    assert "every 5s" not in resp.text
    # The reason for a failure is in its dialog now, not the row.
    assert "The GeoTIFF has no georeferencing." not in resp.text


def test_buttons_inside_a_form_do_not_inherit_what_it_disables(
    client, account, signed_in, member_of, published
):
    """htmx 2 hands hx-disabled-elt down to a form's buttons.

    "find" from inside a button finds nothing, and htmx then fails the button's
    own request, so Transfer and Cancel would do nothing.
    """
    signed_in(account)
    member_of(organisations.Organisation(id="org-1", name="Mappers", role="manager"))
    published(account["sub"])

    with client:
        dialogs = [
            client.get(path, headers=_HTMX).text
            for path in ("/imagery/item-1", "/imagery/item-1/transfer")
        ]

    forms = [f for html in dialogs for f in re.findall(r"<form\b[^>]*>", html)]
    assert len(forms) == 2
    for form in forms:
        assert 'hx-disinherit="hx-disabled-elt"' in form
        # "find" takes the first match, and the first button is not the submit.
        assert "hx-disabled-elt=\"find wa-button[type='submit']\"" in form


def test_an_expired_session_reloads_the_page_instead_of_nesting_it(
    client, signed_in, imagery
):
    signed_in(None)

    with client:
        refresh = client.get("/imagery?page=1&refresh=1", headers=_HTMX)
        dialog = client.get("/imagery/item-1", headers=_HTMX)
        page = client.get("/imagery")

    for resp in (refresh, dialog):
        assert resp.headers.get("HX-Refresh") == "true"
        assert "oam-tabs" not in resp.text
    # A page load still says why.
    assert page.status_code == status.HTTP_401_UNAUTHORIZED
    assert "Sign in to manage your imagery." in page.text


def test_imagery_with_no_owner_is_listed_for_whoever_uploaded_it(
    client, account, signed_in, member_of, imagery
):
    signed_in(account)
    member_of()
    item = _item("legacy-item", account["sub"])
    del item["properties"][OWNER_FIELD]
    item["properties"]["oam:uploader_id"] = account["sub"]
    imagery["items"] = [item]

    with client:
        resp = client.get("/imagery")

    assert imagery["uploader"] == account["sub"]
    assert "legacy-item" in resp.text
    # Nobody owns it, so nobody may edit it, and no owner is named.
    assert 'href="/imagery/legacy-item"' not in resp.text
    assert "nobody" not in resp.text


def test_manage_answers_are_never_cached(
    client, account, signed_in, member_of, imagery, published
):
    """The same URL answers a page or a fragment, so a cached one could be wrong."""
    signed_in(account)
    member_of()
    imagery["items"] = [published(account["sub"])]

    with client:
        for path in ("/imagery", "/imagery/item-1", "/imagery/item-1/transfer"):
            assert client.get(path).headers["cache-control"] == "no-store", path
