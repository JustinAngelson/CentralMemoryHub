"""Shell-only password reset for a human principal; Justin only, never run by Agent."""
import sys

sys.dont_write_bytecode = True

import argparse
import getpass
import json
import os
import re
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import c3_common as common
from argon2.exceptions import VerificationError
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy import create_engine, text

from cmh import audit
from cmh.db.engine import normalize_database_url
from cmh.policy.evaluator import allow
from cmh.services.accounts import password_hasher

MIN_PASSWORD_LENGTH = 14
VERIFICATION_ERROR = "Password reset could not be verified."


class Parser(argparse.ArgumentParser):
    def error(self, message):
        print(json.dumps({"error": "Invalid password reset arguments."}), file=sys.stderr)
        self.exit(2)


class _OperatorAuditContext:
    def __init__(self, principal):
        self.principal = principal
        self.credential = None
        self.actor = "operator-shell"
        self.request_meta = {"surface": "operator-shell"}


def production_engine():
    # Never fall back to an admin, migrate, v1, or development URL.
    try:
        raw = os.environ["CMH_PROD_DATABASE_URL"]
        parts = conninfo_to_dict(raw.replace("postgresql+psycopg://", "postgresql://", 1))
        if parts.get("dbname") != "cmh_v2" or parts.get("user") != "cmh_app":
            raise common.OperatorError("Password reset requires cmh_app on cmh_v2.")
        return create_engine(
            normalize_database_url(raw),
            hide_parameters=True,
            connect_args={"connect_timeout": 15},
        )
    except common.OperatorError:
        raise
    except Exception:  # noqa: BLE001 — suppress connection strings in driver errors
        raise common.OperatorError("Database connection setup failed.") from None


@contextmanager
def readonly_transaction(engine):
    with engine.connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        try:
            yield conn
        finally:
            conn.rollback()


def _validate_slug(slug):
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug):
        raise common.OperatorError("Invalid principal slug.")


def _lookup_target(conn, slug):
    principal = conn.execute(text("""
        SELECT id, slug, kind, sponsor_id, status
        FROM principals
        WHERE slug = :slug
    """), {"slug": slug}).mappings().first()
    if not principal:
        raise common.OperatorError("Principal not found.")
    if principal["kind"] != "human":
        raise common.OperatorError("Password reset is only permitted for human principals.")
    if principal["status"] != "active":
        raise common.OperatorError("Principal must be active.")
    user = conn.execute(text("""
        SELECT id, principal_id
        FROM users
        WHERE principal_id = :pid
    """), {"pid": principal["id"]}).mappings().first()
    if not user:
        raise common.OperatorError("Human principal has no user login record.")
    return dict(principal), dict(user)


def _prompt_password(prompt):
    first = prompt("New password (hidden): ")
    second = prompt("Confirm new password (hidden): ")
    try:
        if first != second:
            raise common.OperatorError("Passwords do not match.")
        if len(first) < MIN_PASSWORD_LENGTH:
            raise common.OperatorError(
                f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
            )
        return first
    finally:
        del second


def reset_password(engine, slug, *, prompt=None, now_fn=None):
    _validate_slug(slug)
    prompt_fn = prompt or getpass.getpass
    clock = now_fn or (lambda: datetime.now(UTC))

    # Pre-check in read-only mode before prompting or writing.
    with readonly_transaction(engine) as conn:
        principal, user = _lookup_target(conn, slug)

    password = _prompt_password(prompt_fn)
    hashed = None
    try:
        hasher = password_hasher()
        hashed = hasher.hash(password)
        now = clock()

        with engine.begin() as conn:
            locked = conn.execute(text("""
                SELECT p.id, p.slug, p.kind, p.sponsor_id, p.status, u.id AS user_id
                FROM principals p
                JOIN users u ON u.principal_id = p.id
                WHERE p.slug = :slug
                FOR UPDATE OF p, u
            """), {"slug": slug}).mappings().first()
            if (
                not locked
                or locked["kind"] != "human"
                or locked["status"] != "active"
                or locked["user_id"] != user["id"]
            ):
                raise common.OperatorError("Target principal state changed before reset.")

            conn.execute(text("""
                UPDATE users
                SET password_hash = :hash, failed_logins = 0, locked_until = NULL
                WHERE id = :uid
            """), {"hash": hashed, "uid": user["id"]})

            sessions_revoked = conn.execute(text("""
                UPDATE admin_sessions
                SET revoked_at = :now
                WHERE user_id = :uid AND revoked_at IS NULL
            """), {"now": now, "uid": user["id"]}).rowcount

            target_principal = {
                "id": locked["id"],
                "slug": locked["slug"],
                "sponsor_id": locked["sponsor_id"],
            }
            seq = audit.append(
                conn,
                _OperatorAuditContext(target_principal),
                allow(),
                "users.password_reset",
                now,
                resource_type="principal",
                resource_id=locked["id"],
            )
            audit_id = conn.execute(
                text("SELECT id FROM audit_events WHERE seq = :seq"),
                {"seq": seq},
            ).scalar_one()

        # Post-commit verification in read-only mode.
        with readonly_transaction(engine) as conn:
            verified_user = conn.execute(text("""
                SELECT password_hash, failed_logins, locked_until
                FROM users
                WHERE id = :uid
            """), {"uid": user["id"]}).mappings().first()
            active_sessions = conn.execute(text("""
                SELECT COUNT(*)
                FROM admin_sessions
                WHERE user_id = :uid AND revoked_at IS NULL
            """), {"uid": user["id"]}).scalar_one()

            if (
                not verified_user
                or verified_user["failed_logins"] != 0
                or verified_user["locked_until"] is not None
                or active_sessions != 0
            ):
                raise common.OperatorError(VERIFICATION_ERROR)
            try:
                hasher.verify(verified_user["password_hash"], password)
            except VerificationError:
                raise common.OperatorError(VERIFICATION_ERROR) from None

        return {
            "slug": principal["slug"],
            "principal_id_prefix": str(UUID(str(principal["id"])))[:8],
            "sessions_revoked": int(sessions_revoked),
            "audit_event_id_prefix": str(UUID(str(audit_id)))[:8],
            "timestamp": now.isoformat(),
        }
    finally:
        del password, hashed


def main(argv=None):
    common.quiet()
    parser = Parser(description=__doc__)
    parser.add_argument("slug")
    args = parser.parse_args(argv)
    engine = None
    try:
        engine = production_engine()
        result = reset_password(engine, args.slug)
        print(json.dumps(result))
        return 0
    except common.OperatorError as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 1
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 — never leak credentials or URLs
        print(json.dumps({"error": "Password reset failed."}), file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
