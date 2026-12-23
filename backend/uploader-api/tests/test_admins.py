"""Who is an OAM admin: a verified email in ADMIN_EMAILS, which hotosm-auth loads."""

import logging
from datetime import UTC, datetime

import pytest
from hotosm_auth.config import AuthConfig
from hotosm_auth.models import HankoUser
from hotosm_auth_litestar import dependencies

from app import main
from app.auth import auth_deps
from app.config import AuthProvider, get_settings

_NOW = datetime(2026, 12, 16, tzinfo=UTC)


@pytest.fixture
def admin_emails(monkeypatch):
    """Load ADMIN_EMAILS into hotosm-auth, as startup does."""

    def _set(value: str) -> None:
        config = AuthConfig(
            hanko_api_url="https://login.example.org",
            cookie_secret="x" * 32,
            admin_emails=value,
        )
        monkeypatch.setattr(dependencies, "_config", config)

    return _set


def _user(email: str, *, verified: bool = True) -> HankoUser:
    return HankoUser(
        id="5f0c1c0e-0000-4000-8000-000000000001",
        email=email,
        email_verified=verified,
        created_at=_NOW,
        updated_at=_NOW,
    )


def test_a_verified_email_in_admin_emails_is_an_admin(admin_emails):
    admin_emails("first@example.org, Admin@Example.org")

    assert auth_deps.is_admin(_user("admin@EXAMPLE.org"))


def test_an_email_off_the_list_is_not_an_admin(admin_emails):
    admin_emails("admin@example.org")

    assert not auth_deps.is_admin(_user("mapper@example.org"))


def test_an_unverified_email_is_not_an_admin(admin_emails):
    admin_emails("admin@example.org")

    assert not auth_deps.is_admin(_user("admin@example.org", verified=False))


def test_a_listed_admin_refused_as_unverified_is_logged(admin_emails, caplog):
    admin_emails("admin@example.org")
    user = _user("admin@example.org", verified=False)

    with caplog.at_level(logging.WARNING, logger=auth_deps.__name__):
        auth_deps.is_admin(user)

    assert user.id in caplog.text
    assert "admin@example.org" not in caplog.text


def test_an_unlisted_unverified_email_is_not_logged(admin_emails, caplog):
    admin_emails("admin@example.org")

    with caplog.at_level(logging.WARNING, logger=auth_deps.__name__):
        auth_deps.is_admin(_user("mapper@example.org", verified=False))

    assert caplog.text == ""


def test_a_verification_that_is_not_true_does_not_count(admin_emails):
    admin_emails("admin@example.org")
    account = {"sub": "hotosm|1", "email": "admin@example.org", "email_verified": "no"}

    assert not auth_deps.is_admin(account)


def test_without_admin_emails_nobody_is_an_admin(admin_emails):
    admin_emails("")

    assert not auth_deps.is_admin(_user("admin@example.org"))


def test_claiming_is_admin_does_not_make_an_admin(admin_emails):
    admin_emails("admin@example.org")
    account = {
        "sub": "hotosm|1",
        "email": "mapper@example.org",
        "email_verified": True,
        "is_admin": True,
    }

    assert not auth_deps.is_admin(account)


def test_the_local_user_is_an_admin_with_auth_disabled():
    assert auth_deps.is_admin(auth_deps._LOCAL_ADMIN)


def test_admin_emails_from_the_env_file_reaches_hotosm_auth(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text("ADMIN_EMAILS=admin@example.org\n")
    monkeypatch.chdir(tmp_path)
    # Set first: monkeypatch only undoes what it changed, and deleting a
    # variable that is not set changes nothing.
    monkeypatch.setenv("ADMIN_EMAILS", "")
    monkeypatch.delenv("ADMIN_EMAILS")
    monkeypatch.setenv("HANKO_API_URL", "https://login.example.org")

    get_settings.__wrapped__()

    assert AuthConfig.from_env().admin_email_list == ["admin@example.org"]


@pytest.fixture
def starting_with(monkeypatch):
    """Start the app signed in through HOT Login, with these ADMIN_EMAILS."""

    def _start(admin_emails: str) -> None:
        monkeypatch.setattr(main.settings, "AUTH_PROVIDER", AuthProvider.HOTOSM)
        monkeypatch.setattr(main.settings, "ADMIN_EMAILS", admin_emails)
        monkeypatch.setattr(main, "setup_auth", lambda: ({}, []))
        main.create_app()

    return _start


def test_starting_without_admins_says_so(starting_with, caplog):
    with caplog.at_level(logging.WARNING, logger=main.__name__):
        starting_with(" ")

    assert "ADMIN_EMAILS" in caplog.text


def test_starting_with_admins_does_not_name_them(starting_with, caplog):
    with caplog.at_level(logging.INFO, logger=main.__name__):
        starting_with("admin@example.org")

    assert "ADMIN_EMAILS" not in caplog.text
    assert "admin@example.org" not in caplog.text
