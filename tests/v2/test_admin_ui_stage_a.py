"""Stage A admin API read routes, password change, and /admin security headers."""
import json
import secrets

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from cmh import audit

ADMIN_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
    "form-action 'self'; object-src 'none'"
)
PUBLIC_CSP = "frame-ancestors 'none'; object-src 'none'; base-uri 'self'"


def _stage_a_calls(identity):
    return [
        ("GET", "/admin/api/principals", None),
        ("GET", f"/admin/api/grants?principal_id={identity.owner['id']}", None),
        ("GET", "/admin/api/namespaces", None),
        ("GET", "/admin/api/audit/events", None),
        ("GET", "/admin/api/audit/verify", None),
        ("POST", "/admin/api/password", {
            "current_password": "fictional-current-password-123",
            "new_password": "fictional-new-password-456",
        }),
    ]


def test_partner_session_denied_on_all_stage_a_routes(identity):
    for method, path, body in _stage_a_calls(identity):
        before = len(identity.body_audit())
        kwargs = {"json": body} if body is not None else {}
        response = identity.request(identity.client_a, method, path, **kwargs)
        assert response.status_code == 403, f"Expected 403 on {method} {path}, got {response.status_code}"
        assert response.json()["outcome"] == "DENY"
        events = identity.body_audit()
        assert len(events) == before + 1
        assert events[-1]["outcome"] == "DENY"
    with identity.engine.connect() as conn:
        assert audit.verify(conn)["valid"] is True


@pytest.mark.parametrize("token_source", ["owner_personal", "agent"])
def test_bearer_tokens_denied_on_all_stage_a_routes(identity, token_source):
    token = (
        identity.owner_token["token"]
        if token_source == "owner_personal"
        else identity.agent_a["credential"]["token"]
    )
    bare = TestClient(identity.app, base_url=identity.origin)
    try:
        for method, path, body in _stage_a_calls(identity):
            before = len(identity.body_audit())
            kwargs = {"headers": {"Authorization": f"Bearer {token}"}}
            if body is not None:
                kwargs["json"] = body
            response = identity.request(bare, method, path, **kwargs)
            assert response.status_code == 401, (
                f"Expected 401 on {method} {path} with {token_source} bearer, got {response.status_code}"
            )
            assert response.json()["code"] == "AUTH_MISSING"
            events = identity.body_audit()
            assert len(events) == before + 1
            assert events[-1]["outcome"] == "DENY"
    finally:
        bare.close()
    with identity.engine.connect() as conn:
        assert audit.verify(conn)["valid"] is True


def test_admin_principals_returns_metadata_without_emails(identity):
    before = len(identity.body_audit())
    response = identity.request(identity.owner_client, "GET", "/admin/api/principals")
    assert response.status_code == 200
    rows = response.json()["principals"]
    by_slug = {row["slug"]: row for row in rows}
    assert identity.owner["slug"] in by_slug
    assert identity.partner_a["slug"] in by_slug
    assert identity.agent_a["principal"]["slug"] in by_slug

    expected_keys = {
        "id", "slug", "display_name", "kind", "role", "tier",
        "status", "sponsor_slug", "created_at",
    }
    for row in rows:
        assert set(row) == expected_keys
    assert by_slug[identity.owner["slug"]]["sponsor_slug"] is None
    assert by_slug[identity.agent_a["principal"]["slug"]]["sponsor_slug"] == identity.partner_a["slug"]
    assert "example.invalid" not in response.text
    assert "email" not in response.text.lower()
    assert "password_hash" not in response.text.lower()

    events = identity.body_audit()
    assert len(events) == before + 1
    assert events[-1]["operation"] == "principals.admin"
    assert events[-1]["outcome"] == "ALLOW"
    with identity.engine.connect() as conn:
        assert audit.verify(conn)["valid"] is True


def test_admin_grants_returns_namespace_access_and_mode(identity):
    granted = identity.request(identity.owner_client, "POST", "/admin/api/grants", json={
        "principal_id": str(identity.partner_a["id"]),
        "namespace": identity.namespace,
        "permission": "read",
    })
    assert granted.status_code == 201
    before = len(identity.body_audit())

    response = identity.request(
        identity.owner_client,
        "GET",
        f"/admin/api/grants?principal_id={identity.partner_a['id']}",
    )
    assert response.status_code == 200
    grants = response.json()["grants"]
    assert any(
        item == {"namespace": identity.namespace, "access": "read", "mode": "flag"}
        for item in grants
    )
    for item in grants:
        assert set(item) == {"namespace", "access", "mode"}
    assert len(identity.body_audit()) == before + 1
    assert identity.body_audit()[-1]["operation"] == "grants.admin"

    bad = identity.request(identity.owner_client, "GET", "/admin/api/grants?principal_id=not-a-uuid")
    assert bad.status_code == 403
    assert bad.json()["code"] == "VALIDATION_FAILED"
    assert len(identity.body_audit()) == before + 2
    with identity.engine.connect() as conn:
        assert audit.verify(conn)["valid"] is True


def test_admin_namespaces_returns_path_mode_governed_description(identity):
    before = len(identity.body_audit())
    response = identity.request(identity.owner_client, "GET", "/admin/api/namespaces")
    assert response.status_code == 200
    rows = response.json()["namespaces"]
    by_path = {row["path"]: row for row in rows}
    assert identity.namespace in by_path
    assert "org.finance" in by_path
    assert by_path["org.finance"]["mode"] == "queue"
    assert by_path["org.finance"]["governed"] is True
    for row in rows:
        assert set(row) == {"path", "mode", "governed", "description"}

    events = identity.body_audit()
    assert len(events) == before + 1
    assert events[-1]["operation"] == "grants.admin"
    assert events[-1]["outcome"] == "ALLOW"
    with identity.engine.connect() as conn:
        assert audit.verify(conn)["valid"] is True


def test_admin_credentials_includes_additive_template_name(identity):
    response = identity.request(identity.owner_client, "GET", "/admin/api/credentials")
    assert response.status_code == 200
    rows = response.json()["credentials"]
    match = next(row for row in rows if row["id"] == str(identity.owner_token["id"]))
    assert match["template_name"] == "personal-ai-client"
    assert "token_hash" not in match
    assert identity.owner_token["token"] not in response.text


def test_admin_audit_events_newest_first_stable_paging_filters_and_metadata_only(identity):
    # Generate a couple of distinct auditable events first.
    assert identity.request(identity.owner_client, "GET", "/admin/api/whoami").status_code == 200
    assert identity.request(identity.owner_client, "GET", "/admin/api/namespaces").status_code == 200

    first = identity.request(identity.owner_client, "GET", "/admin/api/audit/events?limit=3")
    assert first.status_code == 200
    body1 = first.json()
    page1 = body1["events"]
    assert len(page1) == 3
    seqs1 = [row["seq"] for row in page1]
    assert seqs1 == sorted(seqs1, reverse=True)

    expected_keys = {
        "seq", "occurred_at", "principal_slug", "actor", "surface",
        "operation", "namespace", "outcome", "code", "step",
    }
    for row in page1:
        assert set(row) == expected_keys
    assert "decision_trace" not in first.text
    assert "request_meta" not in first.text
    assert "example.invalid" not in first.text

    # Second page using before_seq must stay strictly older with zero overlap even though
    # page 1 itself appended an audit.read event.
    before_seq = page1[-1]["seq"]
    second = identity.request(
        identity.owner_client, "GET", f"/admin/api/audit/events?limit=3&before_seq={before_seq}",
    )
    assert second.status_code == 200
    page2 = second.json()["events"]
    assert len(page2) == 3
    seqs2 = [row["seq"] for row in page2]
    assert seqs2 == sorted(seqs2, reverse=True)
    assert max(seqs2) < min(seqs1)

    # Filter by operation and outcome.
    filtered = identity.request(
        identity.owner_client,
        "GET",
        f"/admin/api/audit/events?operation=identity.whoami&outcome=ALLOW&principal_id={identity.owner['id']}",
    )
    assert filtered.status_code == 200
    filtered_rows = filtered.json()["events"]
    assert filtered_rows
    for row in filtered_rows:
        assert row["operation"] == "identity.whoami"
        assert row["outcome"] == "ALLOW"
        assert row["principal_slug"] == identity.owner["slug"]

    # Limit > 200 must be refused.
    too_large = identity.request(identity.owner_client, "GET", "/admin/api/audit/events?limit=201")
    assert too_large.status_code == 403
    assert too_large.json()["code"] == "VALIDATION_FAILED"

    with identity.engine.connect() as conn:
        assert audit.verify(conn)["valid"] is True


def test_admin_audit_verify_returns_valid_and_head_hash(identity):
    before = len(identity.body_audit())
    response = identity.request(identity.owner_client, "GET", "/admin/api/audit/verify")
    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is True
    assert isinstance(body["head_hash"], str) and len(body["head_hash"]) == 64

    events = identity.body_audit()
    assert len(events) == before + 1
    assert events[-1]["operation"] == "audit.read"
    assert events[-1]["outcome"] == "ALLOW"
    with identity.engine.connect() as conn:
        assert audit.verify(conn)["valid"] is True


def test_admin_password_change_happy_path_revokes_other_sessions_and_keeps_current(identity):
    old_password = str(identity.password)
    new_password = "fictional-rotated-owner-pw-" + secrets.token_hex(6)

    other_client = TestClient(identity.app, base_url=identity.origin)
    check_client = TestClient(identity.app, base_url=identity.origin)
    try:
        other_login = identity.request(other_client, "POST", "/admin/api/login", json={
            "email": "owner@example.invalid", "password": old_password,
        })
        assert other_login.status_code == 200
        assert other_client.get("/admin/api/whoami").status_code == 200

        before = len(identity.body_audit())
        changed = identity.request(identity.owner_client, "POST", "/admin/api/password", json={
            "current_password": old_password,
            "new_password": new_password,
        })
        assert changed.status_code == 200
        identity.admin._test_owner_password = new_password
        identity.password = new_password
        body = changed.json()
        assert body["outcome"] == "ALLOW"
        assert body["sessions_revoked"] >= 1
        assert old_password not in changed.text
        assert new_password not in changed.text

        # Exactly one audit event for password change, with no secret leakage.
        events = identity.body_audit()
        assert len(events) == before + 1
        assert events[-1]["operation"] == "users.password_change"
        assert events[-1]["outcome"] == "ALLOW"
        serialized = json.dumps(dict(events[-1]), default=str)
        assert old_password not in serialized
        assert new_password not in serialized
        assert "owner@example.invalid" not in serialized

        # Current session stays active; other session is revoked.
        assert identity.owner_client.get("/admin/api/whoami").status_code == 200
        other_after = other_client.get("/admin/api/whoami")
        assert other_after.status_code == 401
        assert other_after.json()["code"] == "AUTH_REVOKED"

        # Old password fails login; new password succeeds.
        old_try = identity.request(check_client, "POST", "/admin/api/login", json={
            "email": "owner@example.invalid", "password": old_password,
        })
        assert old_try.status_code == 401
        new_try = identity.request(check_client, "POST", "/admin/api/login", json={
            "email": "owner@example.invalid", "password": new_password,
        })
        assert new_try.status_code == 200
    finally:
        other_client.close()
        check_client.close()

    with identity.engine.connect() as conn:
        assert audit.verify(conn)["valid"] is True


def test_admin_password_change_too_short_and_wrong_current_locks_account(identity):
    current = str(identity.password)
    try:
        # Too short new password refused and audited.
        before = len(identity.body_audit())
        short = identity.request(identity.owner_client, "POST", "/admin/api/password", json={
            "current_password": current,
            "new_password": "short-13-char",
        })
        assert short.status_code == 403
        assert short.json()["code"] == "VALIDATION_FAILED"
        assert len(identity.body_audit()) == before + 1
        assert identity.body_audit()[-1]["operation"] == "users.password_change"

        # 10 wrong current passwords count toward lockout and lock the account.
        for _ in range(10):
            wrong = identity.request(identity.owner_client, "POST", "/admin/api/password", json={
                "current_password": "wrong-fictional-password-999",
                "new_password": "fictional-valid-new-password-123",
            })
            assert wrong.status_code == 401
            assert wrong.json()["code"] == "AUTH_INVALID"

        locked = identity.request(identity.owner_client, "POST", "/admin/api/password", json={
            "current_password": current,
            "new_password": "fictional-valid-new-password-123",
        })
        assert locked.status_code == 401
        assert locked.json()["code"] == "AUTH_LOCKED"
    finally:
        with identity.admin.begin() as conn:
            conn.execute(text("""
                UPDATE users SET failed_logins = 0, locked_until = NULL
                WHERE principal_id = :pid
            """), {"pid": identity.owner["id"]})

    with identity.engine.connect() as conn:
        assert audit.verify(conn)["valid"] is True


def test_admin_headers_replace_csp_and_add_no_store_while_public_keeps_defaults(identity):
    admin_ok = identity.request(identity.owner_client, "GET", "/admin/api/whoami")
    assert admin_ok.status_code == 200
    assert admin_ok.headers.get("cache-control") == "no-store"
    assert admin_ok.headers.get("x-frame-options") == "DENY"
    assert admin_ok.headers.get("x-content-type-options") == "nosniff"
    assert admin_ok.headers.get_list("content-security-policy") == [ADMIN_CSP]

    admin_deny = identity.request(identity.client_a, "GET", "/admin/api/principals")
    assert admin_deny.status_code == 403
    assert admin_deny.headers.get("cache-control") == "no-store"
    assert admin_deny.headers.get_list("content-security-policy") == [ADMIN_CSP]

    landing = identity.owner_client.get("/")
    assert landing.status_code == 200
    assert landing.headers.get("x-frame-options") == "DENY"
    assert landing.headers.get("x-content-type-options") == "nosniff"
    assert landing.headers.get_list("content-security-policy") == [PUBLIC_CSP]
    assert landing.headers.get("cache-control") != "no-store"

    waitlist = identity.owner_client.post(
        "/api/waitlist",
        json={"first_name": "Example", "email": "example-waitlist@example.invalid"},
    )
    assert waitlist.status_code == 200
    assert waitlist.headers.get_list("content-security-policy") == [PUBLIC_CSP]
    assert waitlist.headers.get("cache-control") != "no-store"
