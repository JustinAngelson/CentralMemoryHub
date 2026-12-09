"""Test-DB integration and contract tests for v2/owner_reset.py."""
import importlib
import json
import os
import secrets
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command as alembic_command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "v2"))

from cmh import audit
from cmh.db.engine import guard_test_database, normalize_database_url
from cmh.services.accounts import digest, password_hasher

OLD_PASSWORD = "fictional-old-owner-password-123"
NEW_PASSWORD = "fictional-new-owner-password-456"


@pytest.fixture(scope="module")
def reset_db():
    url = os.environ.get("CMH_TEST_DATABASE_URL", "")
    guard_test_database(url, os.environ.get("CMH_DATABASE_URL"), os.environ.get("DATABASE_URL"))
    norm_url = normalize_database_url(url)
    admin_engine = create_engine(norm_url, hide_parameters=True)
    config = Config(str(ROOT / "v2/alembic.ini"))
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("CMH_DATABASE_URL", url)
        patch.setenv("CMH_MIGRATE_DATABASE_URL", url)
        alembic_command.upgrade(config, "head")

    app_engine = create_engine(norm_url, hide_parameters=True)

    @event.listens_for(app_engine, "connect")
    def _set_app_role(connection, _record):
        with connection.cursor() as cursor:
            cursor.execute("SET ROLE cmh_app")
        connection.commit()

    yield {"url": url, "admin": admin_engine, "app": app_engine}
    app_engine.dispose()
    admin_engine.dispose()


@pytest.fixture
def owner_reset_module():
    return importlib.import_module("owner_reset")


@pytest.fixture
def app_client(reset_db, monkeypatch):
    import cmh.app

    token = secrets.token_urlsafe(48)
    runtime_base = os.environ.get("CMH_DATABASE_URL", reset_db["url"])
    runtime_url = make_url(normalize_database_url(runtime_base)).set(
        database=make_url(normalize_database_url(reset_db["url"])).database,
    )
    monkeypatch.setenv("CMH_DATABASE_URL", runtime_url.render_as_string(hide_password=False))
    monkeypatch.setenv("CMH_PUBLIC_URL", "http://127.0.0.1:8008")
    monkeypatch.setenv("CMH_ENV", "test")
    monkeypatch.setenv("CMH_BOOTSTRAP_TOKEN", token)
    monkeypatch.setenv("CMH_ALLOWED_HOSTS", "")
    monkeypatch.setenv("CMH_EMBEDDING_PROVIDER", "fake")

    original = cmh.app.build_engine

    def factory(*args, **kwargs):
        engine = original(*args, **kwargs)

        @event.listens_for(engine, "connect")
        def _set_role(connection, _record):
            with connection.cursor() as cursor:
                cursor.execute("SET ROLE cmh_app")
            connection.commit()

        return engine

    monkeypatch.setattr(cmh.app, "build_engine", factory)
    with TestClient(cmh.app.create_app(), base_url="http://127.0.0.1") as client:
        yield client


def _insert_principal(conn, *, kind, role=None, tier=None, status="active",
                      sponsor_id=None, with_user=False, password=OLD_PASSWORD,
                      failed_logins=0, locked_until=None):
    suffix = secrets.token_hex(4)
    slug = f"reset-{kind}-{suffix}"
    pid = uuid4()
    conn.execute(text("""
        INSERT INTO principals(id, kind, slug, display_name, role, tier, sponsor_id, status)
        VALUES(:id, :kind, :slug, :display, :role, :tier, :sponsor, :status)
    """), {
        "id": pid, "kind": kind, "slug": slug, "display": f"Test {slug}",
        "role": role, "tier": tier, "sponsor": sponsor_id, "status": status,
    })
    user_id = None
    email = None
    pw_hash = None
    if with_user:
        user_id = uuid4()
        email = f"{slug}@example.invalid"
        pw_hash = password_hasher().hash(password)
        conn.execute(text("""
            INSERT INTO users(id, principal_id, email, password_hash, failed_logins, locked_until)
            VALUES(:id, :pid, :email, :hash, :failed, :locked)
        """), {
            "id": user_id, "pid": pid, "email": email, "hash": pw_hash,
            "failed": failed_logins, "locked": locked_until,
        })
    return {
        "id": pid, "slug": slug, "user_id": user_id,
        "email": email, "password_hash": pw_hash,
    }


def _insert_session(conn, user_id, *, revoked_at=None):
    token = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    conn.execute(text("""
        INSERT INTO admin_sessions(id_hash, user_id, created_at, last_seen_at,
                                   expires_at, revoked_at, ip, user_agent)
        VALUES(:hash, :uid, :now, :now, :exp, :revoked, '127.0.0.1', 'pytest')
    """), {
        "hash": digest(token), "uid": user_id, "now": now,
        "exp": now + timedelta(hours=12), "revoked": revoked_at,
    })
    return token


def _audit_count(conn):
    return conn.execute(text("SELECT COUNT(*) FROM audit_events")).scalar_one()


def _prompt_seq(*answers):
    iterator = iter(answers)
    return lambda _label: next(iterator)


def test_refuses_non_human_unknown_inactive_and_no_user_row(
    owner_reset_module, reset_db, monkeypatch, capsys,
):
    engine = reset_db["app"]
    with engine.begin() as conn:
        sponsor = _insert_principal(conn, kind="human", role="partner", tier=3, with_user=True)
        agent = _insert_principal(
            conn, kind="agent", role="delegated_agent", tier=2, sponsor_id=sponsor["id"],
        )
        service = _insert_principal(conn, kind="service", sponsor_id=sponsor["id"])
        inactive = _insert_principal(
            conn, kind="human", role="partner", tier=3, status="inactive", with_user=True,
        )
        no_user = _insert_principal(conn, kind="human", role="partner", tier=3, with_user=False)
        before_audit = _audit_count(conn)

    monkeypatch.setattr(owner_reset_module, "production_engine", lambda: engine)
    monkeypatch.setattr(engine, "dispose", lambda: None)
    monkeypatch.setattr(
        owner_reset_module.getpass, "getpass",
        lambda _label: pytest.fail("Must not prompt when principal is refused"),
    )

    for slug in (agent["slug"], service["slug"], f"unknown-{secrets.token_hex(4)}",
                 inactive["slug"], no_user["slug"]):
        assert owner_reset_module.main([slug]) == 1
        err = json.loads(capsys.readouterr().err)
        assert set(err) == {"error"}

    with engine.connect() as conn:
        assert _audit_count(conn) == before_audit
        stored = conn.execute(
            text("SELECT password_hash FROM users WHERE id = :id"),
            {"id": inactive["user_id"]},
        ).scalar_one()
        assert stored == inactive["password_hash"]


@pytest.mark.parametrize("pair", [
    (NEW_PASSWORD, "different-fictional-password-789"),
    ("too-short-13c", "too-short-13c"),
    ("", ""),
])
def test_refuses_mismatched_or_short_password_without_writing(
    owner_reset_module, reset_db, monkeypatch, capsys, pair,
):
    engine = reset_db["app"]
    with engine.begin() as conn:
        human = _insert_principal(conn, kind="human", role="partner", tier=3, with_user=True)
        before_audit = _audit_count(conn)

    monkeypatch.setattr(owner_reset_module, "production_engine", lambda: engine)
    monkeypatch.setattr(engine, "dispose", lambda: None)
    monkeypatch.setattr(owner_reset_module.getpass, "getpass", _prompt_seq(*pair))

    assert owner_reset_module.main([human["slug"]]) == 1
    out = capsys.readouterr()
    assert not out.out
    assert set(json.loads(out.err)) == {"error"}

    with engine.connect() as conn:
        assert _audit_count(conn) == before_audit
        stored = conn.execute(
            text("SELECT password_hash FROM users WHERE id = :id"),
            {"id": human["user_id"]},
        ).scalar_one()
        assert stored == human["password_hash"]


def test_happy_path_updates_hash_clears_lock_revokes_sessions_and_audits(
    owner_reset_module, reset_db, monkeypatch, capsys, caplog,
):
    engine = reset_db["app"]
    lock_until = datetime.now(UTC) + timedelta(minutes=15)
    with engine.begin() as conn:
        human = _insert_principal(
            conn, kind="human", role="partner", tier=3, with_user=True,
            failed_logins=10, locked_until=lock_until,
        )
        _insert_session(conn, human["user_id"])
        _insert_session(conn, human["user_id"])
        _insert_session(conn, human["user_id"], revoked_at=datetime.now(UTC) - timedelta(hours=1))
        before_audit = _audit_count(conn)

    monkeypatch.setattr(owner_reset_module, "production_engine", lambda: engine)
    monkeypatch.setattr(engine, "dispose", lambda: None)
    monkeypatch.setattr(
        owner_reset_module.getpass, "getpass", _prompt_seq(NEW_PASSWORD, NEW_PASSWORD),
    )

    assert owner_reset_module.main([human["slug"]]) == 0
    captured = capsys.readouterr()
    assert not captured.err
    payload = json.loads(captured.out)
    assert set(payload) == {
        "slug", "principal_id_prefix", "sessions_revoked",
        "audit_event_id_prefix", "timestamp",
    }
    assert payload["slug"] == human["slug"]
    assert payload["principal_id_prefix"] == str(human["id"])[:8]
    assert payload["sessions_revoked"] == 2
    assert len(payload["audit_event_id_prefix"]) == 8

    with engine.connect() as conn:
        user_row = conn.execute(
            text("SELECT password_hash, failed_logins, locked_until FROM users WHERE id = :id"),
            {"id": human["user_id"]},
        ).mappings().one()
        assert user_row["password_hash"] != human["password_hash"]
        assert password_hasher().verify(user_row["password_hash"], NEW_PASSWORD)
        assert user_row["failed_logins"] == 0
        assert user_row["locked_until"] is None

        # Sessions are revoked, not deleted, preserving history.
        sessions = conn.execute(
            text("SELECT revoked_at FROM admin_sessions WHERE user_id = :uid"),
            {"uid": human["user_id"]},
        ).mappings().all()
        assert len(sessions) == 3
        assert all(row["revoked_at"] is not None for row in sessions)

        # Exactly one audit event appended with expected metadata and valid hash chain.
        assert _audit_count(conn) == before_audit + 1
        event_row = conn.execute(
            text("SELECT * FROM audit_events ORDER BY seq DESC LIMIT 1"),
        ).mappings().one()
        assert str(event_row["id"])[:8] == payload["audit_event_id_prefix"]
        assert event_row["principal_id"] == human["id"]
        assert event_row["credential_id"] is None
        assert event_row["actor"] == "operator-shell"
        assert event_row["surface"] == "operator-shell"
        assert event_row["operation"] == "users.password_reset"
        assert event_row["resource_type"] == "principal"
        assert event_row["resource_id"] == human["id"]
        assert event_row["outcome"] == "ALLOW"

        serialized_event = json.dumps(dict(event_row), default=str)
        for secret in (
            human["email"], OLD_PASSWORD, NEW_PASSWORD,
            human["password_hash"], user_row["password_hash"],
        ):
            assert secret not in serialized_event

        assert audit.verify(conn)["valid"] is True

        combined = captured.out + captured.err + caplog.text
        for forbidden in (
            human["email"], OLD_PASSWORD, NEW_PASSWORD,
            human["password_hash"], user_row["password_hash"],
            str(human["id"]), str(event_row["id"]),
        ):
            assert forbidden not in combined


def test_old_password_rejected_old_session_revoked_and_new_password_logs_in(
    owner_reset_module, reset_db, app_client, monkeypatch,
):
    engine = reset_db["app"]
    with engine.begin() as conn:
        human = _insert_principal(conn, kind="human", role="partner", tier=3, with_user=True)

    login_before = app_client.post(
        "/admin/api/login", json={"email": human["email"], "password": OLD_PASSWORD},
    )
    assert login_before.status_code == 200
    old_cookie = login_before.cookies.get("cmh_session")
    assert old_cookie

    whoami_before = app_client.get("/admin/api/whoami", cookies={"cmh_session": old_cookie})
    assert whoami_before.status_code == 200

    monkeypatch.setattr(owner_reset_module, "production_engine", lambda: engine)
    monkeypatch.setattr(engine, "dispose", lambda: None)
    monkeypatch.setattr(
        owner_reset_module.getpass, "getpass", _prompt_seq(NEW_PASSWORD, NEW_PASSWORD),
    )
    assert owner_reset_module.main([human["slug"]]) == 0

    # Old session cookie must now receive AUTH_REVOKED.
    app_client.cookies.clear()
    whoami_after = app_client.get("/admin/api/whoami", cookies={"cmh_session": old_cookie})
    assert whoami_after.status_code == 401
    assert whoami_after.json().get("code") == "AUTH_REVOKED"

    # Old password fails login.
    old_login = app_client.post(
        "/admin/api/login", json={"email": human["email"], "password": OLD_PASSWORD},
    )
    assert old_login.status_code == 401

    # New password logs in cleanly.
    new_login = app_client.post(
        "/admin/api/login", json={"email": human["email"], "password": NEW_PASSWORD},
    )
    assert new_login.status_code == 200
    new_whoami = app_client.get("/admin/api/whoami")
    assert new_whoami.status_code == 200
    assert new_whoami.json()["principal"] == human["slug"]


def test_mid_transaction_failure_rolls_back_all_changes(
    owner_reset_module, reset_db, monkeypatch, capsys, caplog,
):
    engine = reset_db["app"]
    lock_until = datetime.now(UTC) + timedelta(minutes=15)
    with engine.begin() as conn:
        human = _insert_principal(
            conn, kind="human", role="partner", tier=3, with_user=True,
            failed_logins=7, locked_until=lock_until,
        )
        _insert_session(conn, human["user_id"])
        before_audit = _audit_count(conn)

    monkeypatch.setattr(owner_reset_module, "production_engine", lambda: engine)
    monkeypatch.setattr(engine, "dispose", lambda: None)
    monkeypatch.setattr(
        owner_reset_module.getpass, "getpass", _prompt_seq(NEW_PASSWORD, NEW_PASSWORD),
    )
    monkeypatch.setattr(
        audit, "append",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("simulated audit failure")),
    )

    assert owner_reset_module.main([human["slug"]]) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert set(json.loads(captured.err)) == {"error"}
    for forbidden in (human["email"], NEW_PASSWORD, human["password_hash"]):
        assert forbidden not in captured.out + captured.err + caplog.text

    with engine.connect() as conn:
        user_row = conn.execute(
            text("SELECT password_hash, failed_logins, locked_until FROM users WHERE id = :id"),
            {"id": human["user_id"]},
        ).mappings().one()
        assert user_row["password_hash"] == human["password_hash"]
        assert user_row["failed_logins"] == 7
        assert user_row["locked_until"] is not None
        active_sessions = conn.execute(
            text("SELECT COUNT(*) FROM admin_sessions WHERE user_id = :uid AND revoked_at IS NULL"),
            {"uid": human["user_id"]},
        ).scalar_one()
        assert active_sessions == 1
        assert _audit_count(conn) == before_audit
