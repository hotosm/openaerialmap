"""Deleting imagery from Manage: `expires` on the stored Item (ADR 0012)."""

import copy
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import psycopg
import pytest
from jinja2 import Environment, FileSystemLoader
from litestar import Router
from litestar import status_codes as status
from litestar.di import Provide
from litestar.exceptions import HTTPException
from litestar.plugins.htmx import HTMXPlugin
from litestar.plugins.jinja import JinjaTemplateEngine
from litestar.template.config import TemplateConfig
from litestar.testing import RequestFactory, create_test_client
from psycopg import AsyncConnection

import app
from app.auth import auth_deps, organisations
from app.config import settings
from app.imagery import routes
from app.imagery.routes import EXPIRES_FIELD, GRACE_PERIOD_DAYS, OWNER_FIELD
from app.main import _configure_templates, _htmx_exception_handler
from app.uploads import pgstac

APP_DIR = Path(__file__).resolve().parents[1] / "app"

_WHEN = datetime(2026, 12, 23, 10, tzinfo=UTC)
_OWNER = "hotosm|owner"
_OTHER_EXTENSION = "https://stac-extensions.github.io/file/v2.1.0/schema.json"


class _Cursor:
    def __init__(self, row):
        self._row = row

    async def fetchone(self):
        return self._row


class _Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Catalogue:
    """One stored Item behind a fake pgstac connection; keeps what was written."""

    def __init__(self, item: dict | None):
        self.item = item
        self.written: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def transaction(self):
        return _Transaction()

    async def execute(self, query, params=None):
        if "get_item" in query:
            return _Cursor((copy.deepcopy(self.item),) if self.item else None)
        if "update_item" in query:
            self.item = params["item"].obj
            self.written.append(self.item)
        return _Cursor(None)


@pytest.fixture
def stored(monkeypatch):
    """A stored Item with an owner, one asset and another extension."""
    catalogue = _Catalogue(
        {
            "id": "item-1",
            "stac_extensions": [_OTHER_EXTENSION],
            "properties": {"oam:owner_id": _OWNER},
            "assets": {"pmtiles": {"href": "s3://bucket/u/item-1/item-1.pmtiles"}},
        }
    )

    async def connect(*args, **kwargs):
        return catalogue

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", connect)
    return catalogue


@pytest.mark.asyncio
async def test_marking_sets_expires_and_declares_timestamps(stored):
    item = await pgstac.set_expires("item-1", _WHEN, expect={"oam:owner_id": _OWNER})

    assert item["properties"]["expires"] == "2026-12-23T10:00:00Z"
    assert pgstac.TIMESTAMPS_EXTENSION in item["stac_extensions"]
    assert stored.written == [item]


@pytest.mark.asyncio
async def test_marking_twice_declares_the_extension_once(stored):
    await pgstac.set_expires("item-1", _WHEN, expect={})
    item = await pgstac.set_expires("item-1", _WHEN, expect={})

    assert item["stac_extensions"].count(pgstac.TIMESTAMPS_EXTENSION) == 1


@pytest.mark.asyncio
async def test_a_changed_owner_refuses_the_mark(stored):
    with pytest.raises(pgstac.ItemChanged):
        await pgstac.set_expires(
            "item-1", _WHEN, expect={"oam:owner_id": "hotosm|someone-else"}
        )

    assert stored.written == []


@pytest.mark.asyncio
async def test_tilepack_assets_survive_a_mark(stored):
    before = copy.deepcopy(stored.item["assets"])

    item = await pgstac.set_expires("item-1", _WHEN, expect={})

    assert item["assets"] == before


@pytest.mark.asyncio
async def test_an_item_that_is_not_stored_is_none(stored):
    stored.item = None

    assert await pgstac.set_expires("item-1", _WHEN, expect={}) is None


class _RecordingCursor:
    def __init__(self, queries: list[str]):
        self._queries = queries

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, query, params=None):
        self._queries.append(query)

    async def fetchone(self):
        return None


class _RecordingConnection:
    def __init__(self):
        self.queries: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def cursor(self):
        return _RecordingCursor(self.queries)


@pytest.mark.asyncio
async def test_the_duplicate_check_ignores_deleted_imagery(monkeypatch):
    conn = _RecordingConnection()

    async def connect(*args, **kwargs):
        return conn

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", connect)

    assert await pgstac.find_item_by_checksum("1220abcd") is None
    assert "NOT (content->'properties' ? 'expires')" in conn.queries[0]


_ORG = organisations.Organisation(id="org-1", name="Mappers", role="manager")
_HTMX = {"HX-Request": "true"}


@pytest.fixture
def account() -> dict:
    return {"sub": f"hotosm|{uuid.uuid4()}", "name": "A Name"}


@pytest.fixture
def member_of(monkeypatch):
    def _set(*orgs: organisations.Organisation):
        async def fake(user_sub, session_token):
            return list(orgs)

        monkeypatch.setattr(organisations, "user_organisations", fake)

    return _set


@pytest.fixture
def published(monkeypatch, new_upload):
    """Publish an upload's Item in a fake pgstac; returns its id and properties."""

    async def _publish(owner: str | None, *, uploaded: bool = True, **props):
        item_id = (await new_upload()).id if uploaded else str(uuid.uuid4())
        if owner is not None:
            props[OWNER_FIELD] = owner
        item = {"id": item_id, "properties": props}

        async def get_item(wanted):
            return item if wanted == item_id else None

        async def set_expires(wanted, expires, *, expect):
            if wanted != item_id:
                return None
            for key, value in expect.items():
                if props.get(key) != value:
                    raise pgstac.ItemChanged(key)
            props[EXPIRES_FIELD] = pgstac.expires_value(expires)
            return item

        async def patch_properties(wanted, changes, *, expect):
            if wanted != item_id:
                return None
            for key, value in expect.items():
                if props.get(key) != value:
                    raise pgstac.ItemChanged(key)
            props.update(changes)
            return item

        monkeypatch.setattr(pgstac, "get_item", get_item)
        monkeypatch.setattr(pgstac, "set_expires", set_expires)
        monkeypatch.setattr(pgstac, "patch_properties", patch_properties)
        return item_id, props

    return _publish


def _request(headers=_HTMX):
    return RequestFactory().post("/", headers={"cookie": "hanko=tok", **headers})


async def _delete(db, account, item_id, headers=_HTMX):
    return await routes.delete_imagery.fn(
        item_id=item_id,
        auth_user=account,
        db=db,
        request=_request(headers),
    )


async def _history(db, item_id) -> list[tuple]:
    async with db.cursor() as cur:
        await cur.execute(
            "SELECT field, old_value, new_value, actor_sub FROM imagery_changes "
            "WHERE item_id = %s ORDER BY id;",
            [item_id],
        )
        return await cur.fetchall()


def _ago(**delta) -> str:
    return (datetime.now(UTC) - timedelta(**delta)).isoformat()


@pytest.mark.asyncio
async def test_the_owner_deletes_and_expires_is_30_days_out(
    db, account, member_of, published
):
    member_of()
    item_id, props = await published(account["sub"])

    resp = await _delete(db, account, item_id)

    expires = datetime.fromisoformat(props[EXPIRES_FIELD])
    left = expires - datetime.now(UTC)
    assert timedelta(days=GRACE_PERIOD_DAYS - 1) < left <= timedelta(GRACE_PERIOD_DAYS)
    assert resp.context["deletion_notice"] == "deleted"
    assert resp.headers["HX-Retarget"] == "#imagery-deletion"
    # The list behind the dialog asks again, and the imagery drops out of it.
    assert "imagery-changed" in resp.headers["HX-Trigger"]
    assert await _history(db, item_id) == [
        (EXPIRES_FIELD, None, props[EXPIRES_FIELD], account["sub"])
    ]


@pytest.mark.asyncio
async def test_a_manager_deletes_organisation_imagery(
    db, account, member_of, published
):
    member_of(_ORG)
    item_id, props = await published(_ORG.owner_id)

    await _delete(db, account, item_id)

    assert EXPIRES_FIELD in props


@pytest.mark.asyncio
async def test_a_member_who_is_not_a_manager_cannot_delete(
    db, account, member_of, published
):
    member_of(organisations.Organisation(id="org-1", name="Mappers", role="member"))
    item_id, props = await published(_ORG.owner_id)

    with pytest.raises(HTTPException) as err:
        await _delete(db, account, item_id)
    assert err.value.status_code == status.HTTP_403_FORBIDDEN
    assert EXPIRES_FIELD not in props


@pytest.mark.asyncio
async def test_an_unowned_item_needs_an_admin(db, account, member_of, published):
    member_of()
    item_id, props = await published(None)

    with pytest.raises(HTTPException) as err:
        await _delete(db, account, item_id)
    assert err.value.status_code == status.HTTP_403_FORBIDDEN

    await _delete(db, {**account, "is_admin": True}, item_id)
    assert EXPIRES_FIELD in props


@pytest.mark.asyncio
async def test_an_item_without_an_upload_cannot_be_deleted(
    db, account, member_of, published
):
    member_of()
    item_id, props = await published(account["sub"], uploaded=False)

    with pytest.raises(HTTPException) as err:
        await _delete(db, account, item_id)
    assert err.value.status_code == status.HTTP_404_NOT_FOUND
    assert EXPIRES_FIELD not in props


@pytest.mark.asyncio
async def test_a_legacy_id_is_not_an_upload(db):
    assert await routes._is_upload(db, "59e62b8a3d6412ef7220a51f") is False


@pytest.mark.asyncio
async def test_delete_without_htmx_is_refused(db, account, member_of, published):
    member_of()
    item_id, props = await published(account["sub"])

    with pytest.raises(HTTPException) as err:
        await _delete(db, account, item_id, headers={})
    assert err.value.status_code == status.HTTP_403_FORBIDDEN
    assert EXPIRES_FIELD not in props


@pytest.mark.asyncio
async def test_a_delete_racing_a_transfer_is_refused(
    db, account, member_of, published, monkeypatch
):
    member_of()
    item_id, props = await published(account["sub"])
    shown = dict(props)

    async def read_before_the_transfer(wanted):
        return {"id": item_id, "properties": shown}

    monkeypatch.setattr(pgstac, "get_item", read_before_the_transfer)
    props[OWNER_FIELD] = _ORG.owner_id

    with pytest.raises(HTTPException) as err:
        # The request's transaction, which an error rolls back.
        async with db.transaction():
            await _delete(db, account, item_id)
    assert err.value.status_code == status.HTTP_409_CONFLICT
    assert EXPIRES_FIELD not in props
    assert await _history(db, item_id) == []


@pytest.mark.asyncio
async def test_deleting_twice_keeps_the_first_date(db, account, member_of, published):
    member_of()
    first = (datetime.now(UTC) + timedelta(days=3)).isoformat()
    item_id, props = await published(account["sub"], expires=first)

    resp = await _delete(db, account, item_id)

    assert props[EXPIRES_FIELD] == first
    assert resp.context["deletion_notice"] is None
    assert "HX-Trigger" not in resp.headers
    assert await _history(db, item_id) == []


def test_deleted_imagery_cannot_be_restored_from_manage():
    paths = [route.path for route in routes.imagery_router.routes]
    assert not any(path.endswith("/restore") for path in paths)
    assert not hasattr(routes, "restore_imagery")


@pytest.mark.asyncio
async def test_a_deleted_item_cannot_be_transferred(db, account, member_of, published):
    member_of(_ORG)
    expires = (datetime.now(UTC) + timedelta(days=3)).isoformat()
    item_id, props = await published(account["sub"], expires=expires)

    with pytest.raises(HTTPException) as err:
        await routes.transfer_imagery.fn(
            item_id=item_id,
            data=routes.TransferForm(owner=_ORG.owner_id, current=account["sub"]),
            auth_user=account,
            db=db,
            request=_request(),
        )
    assert err.value.status_code == status.HTTP_409_CONFLICT
    assert props[OWNER_FIELD] == account["sub"]


@pytest.mark.asyncio
async def test_a_transfer_racing_a_delete_is_refused(
    db, account, member_of, published, monkeypatch
):
    member_of(_ORG)
    item_id, props = await published(account["sub"])
    shown = dict(props)

    async def read_before_the_delete(wanted):
        return {"id": item_id, "properties": shown}

    monkeypatch.setattr(pgstac, "get_item", read_before_the_delete)
    props[EXPIRES_FIELD] = (datetime.now(UTC) + timedelta(days=30)).isoformat()

    with pytest.raises(HTTPException) as err:
        async with db.transaction():
            await routes.transfer_imagery.fn(
                item_id=item_id,
                data=routes.TransferForm(owner=_ORG.owner_id, current=account["sub"]),
                auth_user=account,
                db=db,
                request=_request(),
            )
    assert err.value.status_code == status.HTTP_409_CONFLICT
    assert props[OWNER_FIELD] == account["sub"]
    assert await _history(db, item_id) == []


_ITEM_ID = "6a9561bc-aa8c-0b21-8b79-937a00000001"


def _no_db() -> AsyncConnection:
    return MagicMock(spec=AsyncConnection)


@pytest.fixture
def signed_in(monkeypatch):
    def _as(account: dict | None):
        async def current_user(request):
            return account

        monkeypatch.setattr(auth_deps, "_auth_disabled", lambda: False)
        monkeypatch.setattr(auth_deps, "get_current_user", current_user)
        monkeypatch.setattr(auth_deps, "get_current_user_optional", current_user)

    return _as


@pytest.fixture
def stored_item(monkeypatch):
    """One Item in a fake pgstac, uploaded here unless said otherwise."""

    def _store(owner: str, *, uploaded: bool = True, **props) -> dict:
        item = {
            "id": _ITEM_ID,
            "properties": {"title": "Ward 5 <ortho>", OWNER_FIELD: owner, **props},
        }

        async def get_item(item_id):
            return item if item_id == _ITEM_ID else None

        async def is_upload(db, item_id):
            return uploaded and item_id == _ITEM_ID

        monkeypatch.setattr(pgstac, "get_item", get_item)
        monkeypatch.setattr(routes, "_is_upload", is_upload)
        return item

    return _store


@pytest.fixture
def client():
    return create_test_client(
        route_handlers=[
            Router(
                path="/imagery",
                route_handlers=[routes.edit_dialog, routes.delete_dialog],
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


def test_the_edit_dialog_leads_to_deleting_uploaded_imagery(
    client, account, signed_in, member_of, stored_item
):
    signed_in(account)
    member_of()
    stored_item(account["sub"])

    with client:
        resp = client.get(f"/imagery/{_ITEM_ID}", headers=_HTMX)

    assert f'hx-get="/imagery/{_ITEM_ID}/delete"' in resp.text


def test_imagery_from_elsewhere_has_no_way_to_delete_it(
    client, account, signed_in, member_of, stored_item
):
    signed_in(account)
    member_of()
    stored_item(account["sub"], uploaded=False)

    with client:
        edit = client.get(f"/imagery/{_ITEM_ID}", headers=_HTMX)
        delete = client.get(f"/imagery/{_ITEM_ID}/delete", headers=_HTMX)

    assert "/delete" not in edit.text
    assert delete.status_code == status.HTTP_404_NOT_FOUND
    assert "Only imagery uploaded here can be deleted here." in delete.text
    assert "hx-post" not in delete.text


def test_the_delete_dialog_says_what_happens(
    client, account, signed_in, member_of, stored_item
):
    signed_in(account)
    member_of()
    stored_item(account["sub"])

    with client:
        resp = client.get(f"/imagery/{_ITEM_ID}/delete", headers=_HTMX)

    assert resp.status_code == status.HTTP_200_OK
    assert 'label="Delete imagery"' in resp.text
    assert f'hx-post="/imagery/{_ITEM_ID}/delete"' in resp.text
    assert "its files are deleted and those links stop working" in resp.text
    assert "You cannot undo this" in resp.text
    assert f'href="{settings.SUPPORT_URL}"' in resp.text
    assert "Ward 5 &lt;ortho&gt;" in resp.text
    assert "<wa-input" not in resp.text
    assert 'type="submit" variant="danger">Delete imagery' in resp.text
    # Cancel goes back to editing rather than closing.
    assert f'hx-get="/imagery/{_ITEM_ID}"' in resp.text
    assert "restore" not in resp.text.lower()


def test_a_link_to_deleted_imagery_says_when_it_goes_and_who_can_undo_it(
    client, account, signed_in, member_of, stored_item
):
    signed_in(account)
    member_of()
    stored_item(account["sub"], expires="2999-12-23T10:00:00Z")

    with client:
        resp = client.get(f"/imagery/{_ITEM_ID}", headers=_HTMX)

    assert resp.status_code == status.HTTP_200_OK
    assert 'label="Deleted imagery"' in resp.text
    assert "23 Dec 2999" in resp.text
    assert f'href="{settings.SUPPORT_URL}"' in resp.text
    assert "hx-post" not in resp.text
    assert "restore" not in resp.text.lower()


def test_the_delete_dialog_of_deleted_imagery_only_says_when_it_goes(
    client, account, signed_in, member_of, stored_item
):
    signed_in(account)
    member_of(_ORG)
    stored_item(account["sub"], expires="2999-12-23T10:00:00Z")

    with client:
        resp = client.get(f"/imagery/{_ITEM_ID}/delete", headers=_HTMX)

    assert 'label="Deleted imagery"' in resp.text
    assert "hx-post" not in resp.text


def test_imagery_past_its_grace_period_is_only_being_removed(
    client, account, signed_in, member_of, stored_item
):
    signed_in(account)
    member_of()
    stored_item(account["sub"], expires=_ago(minutes=1))

    with client:
        resp = client.get(f"/imagery/{_ITEM_ID}", headers=_HTMX)

    assert "being removed for good" in resp.text
    assert "hx-post" not in resp.text


def test_without_a_support_url_the_dialog_still_says_who_to_ask():
    env = Environment(loader=FileSystemLoader(APP_DIR / "templates"), autoescape=True)
    html = env.get_template("partials/imagery_deletion.html").render(
        item_id="x",
        title="Ward 5",
        removal_label="23 Dec 2026",
        expires_label=None,
        support_url="",
    )

    assert "contact the OAM team before 23 Dec 2026" in html
    assert "<a" not in html
