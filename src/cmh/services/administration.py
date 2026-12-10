"""Owner governance, approval review and credential lifecycle."""

import json
import re
import secrets
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import text

from cmh.auth.context import PrincipalContext
from cmh.policy.evaluator import deny, evaluate, principal
from cmh.policy.scopes import envelope, expand
from cmh.services.accounts import digest
from cmh.services.management import create_principal, issue_credential


def namespace_create(service, context, payload):
    def preflight(connection):
        path = payload.get("path", "")
        if not re.fullmatch(r"(?:org|people)(?:\.[a-zA-Z0-9_-]+)+", path):
            return deny("NAMESPACE_FORBIDDEN", 5)

    def change(connection):
        row = connection.execute(text("""
          INSERT INTO namespaces(path,description,mode,created_by,owner_principal_id)
          VALUES(CAST(:path AS ltree),:description,:mode,:creator,:owner) RETURNING *
        """), {"path": payload["path"], "description": payload.get("description", ""),
               "mode": payload.get("mode", "flag"), "creator": context.id,
               "owner": payload.get("owner_principal_id")}).mappings().one()
        return {"namespace": dict(row)}
    return service.perform(context, "grants.admin", change=change, preflight=preflight,
                           audit_operation="namespaces.create")


def template_edit(service, context, name, payload):
    def change(connection):
        allowed = {
            "scopes", "target_role", "target_tier", "namespace_grants_template",
            "default_expiry_days", "requires_owner_approval", "active",
        }
        for field in allowed & payload.keys():
            value = payload[field]
            if field == "namespace_grants_template":
                value = json.dumps(value)
            connection.execute(text(
                f"UPDATE credential_templates SET {field}="
                + ("CAST(:value AS jsonb)" if field == "namespace_grants_template" else ":value")
                + " WHERE name=:name"
            ), {"value": value, "name": name})
        return {"outcome": "ALLOW"}
    return service.perform(context, "credentials.admin", change=change)


def import_legacy(service, context, payload):
    def change(connection):
        subject = principal(connection, payload["principal_id"])
        scopes = sorted(envelope(subject))
        if subject["slug"] == "legacy-rest":
            sponsor = principal(connection, subject["sponsor_id"])
            if subject["kind"] != "service" or not sponsor or sponsor["role"] != "owner":
                raise ValueError("Legacy REST requires its Owner-sponsored service principal")
            scopes = ["memory.read", "memory.write"]
        elif subject["slug"] == "legacy-mcp":
            sponsor = principal(connection, subject["sponsor_id"])
            if subject["kind"] != "service" or not sponsor or sponsor["role"] != "owner":
                raise ValueError("Legacy MCP requires an Owner-sponsored service")
            scopes = expand(connection.execute(text("""SELECT scopes FROM credential_templates
              WHERE name='openclaw-agent-standard' AND active""")).scalar_one())
        row = connection.execute(text("""
          INSERT INTO credentials(principal_id,token_hash,token_prefix,name,kind,
            ai_client,scopes,issued_by,created_at)
          VALUES(:principal,:hash,:prefix,:name,'legacy_shared',false,:scopes,:issuer,:now)
          RETURNING id,name,token_prefix
        """), {"principal": subject["id"], "hash": digest(payload["token"]),
               "prefix": payload["token"][:4], "name": payload["name"],
               "scopes": scopes, "issuer": context.id,
               "now": service.now()}).mappings().one()
        return dict(row)
    return service.perform(context, "credentials.admin", change=change)


def revoke(service, context, identity, payload):
    def change(connection):
        connection.execute(text("""
          UPDATE credentials SET revoked_at=:now,revoked_by=:actor,revoke_reason=:reason
          WHERE id=:id
        """), {"id": identity, "now": service.now(), "actor": context.id,
               "reason": payload.get("reason", "Owner revoked")})
        return {"outcome": "ALLOW"}
    return service.perform(context, "credentials.admin", change=change)


def rotate(service, context, identity):
    def preflight(connection):
        old = connection.execute(text(
            "SELECT kind,template_id FROM credentials WHERE id=:id FOR UPDATE"
        ), {"id": identity}).mappings().first()
        if not old or old["kind"] == "legacy_shared" or not old["template_id"]:
            return deny("VALIDATION_FAILED")

    def change(connection):
        old = connection.execute(text(
            "SELECT * FROM credentials WHERE id=:id FOR UPDATE"
        ), {"id": identity}).mappings().one()
        now = service.now()
        days = connection.execute(text(
            "SELECT default_expiry_days FROM credential_templates WHERE id=:id"
        ), {"id": old["template_id"]}).scalar_one()
        prefix = {"api": "cmh_ak_", "personal_ai_client": "cmh_pk_", "legacy_shared": ""}[old["kind"]]
        value = prefix + secrets.token_urlsafe(32)
        row = connection.execute(text("""
          INSERT INTO credentials(principal_id,token_hash,token_prefix,name,kind,client_label,
            ai_client,scopes,template_id,issued_by,created_at,expires_at,rate_limit)
          VALUES(:principal,:hash,:prefix,:name,:kind,:label,:ai,:scopes,:template,
            :issuer,:now,:expires,:limit)
          RETURNING id,principal_id,name,kind,scopes,token_prefix,template_id
        """), {"principal": old["principal_id"], "hash": digest(value), "prefix": value[:11],
               "name": old["name"], "kind": old["kind"], "label": old["client_label"],
               "ai": old["ai_client"], "scopes": old["scopes"], "template": old["template_id"],
               "issuer": context.id, "now": now, "expires": now + timedelta(days=days),
               "limit": old["rate_limit"]}).mappings().one()
        expiry = min(now + timedelta(hours=24), old["expires_at"]) if old["expires_at"] else (
            now + timedelta(hours=24)
        )
        connection.execute(text("UPDATE credentials SET expires_at=:at WHERE id=:id"),
                           {"at": expiry, "id": identity})
        return {**row, "token": value}
    return service.perform(context, "credentials.admin", change=change, preflight=preflight)


def credential_list(service, context):
    def data(connection):
        return {"credentials": [dict(row) for row in connection.execute(text("""
          SELECT c.id,c.principal_id,c.token_prefix,c.name,c.kind,c.client_label,c.ai_client,
            c.scopes,c.template_id,t.name AS template_name,c.issued_by,c.created_at,c.expires_at,
            c.last_used_at,c.revoked_at,c.rate_limit
          FROM credentials c
          LEFT JOIN credential_templates t ON t.id = c.template_id
          ORDER BY c.created_at,c.id
        """)).mappings()]}
    return service.perform(context, "credentials.admin", change=data)


def principal_list(service, context):
    def data(connection):
        rows = connection.execute(text("""
          SELECT p.id,p.slug,p.display_name,p.kind,p.role,p.tier,p.status,
            s.slug AS sponsor_slug,p.created_at
          FROM principals p
          LEFT JOIN principals s ON s.id = p.sponsor_id
          ORDER BY p.created_at,p.id
        """)).mappings().all()
        return {"principals": [dict(row) for row in rows]}
    return service.perform(context, "principals.admin", change=data)


def grant_list(service, context, principal_id):
    def preflight(_connection):
        if not principal_id:
            return deny("VALIDATION_FAILED")
        try:
            UUID(str(principal_id))
        except ValueError:
            return deny("VALIDATION_FAILED")

    def data(connection):
        rows = connection.execute(text("""
          SELECT n.path::text AS namespace,ng.access,n.mode
          FROM namespace_grants ng
          JOIN namespaces n ON n.id = ng.namespace_id
          WHERE ng.principal_id = :pid
          ORDER BY n.path,ng.access
        """), {"pid": str(UUID(str(principal_id)))}).mappings().all()
        return {"grants": [dict(row) for row in rows]}
    return service.perform(context, "grants.admin", change=data, preflight=preflight)


def namespace_list(service, context):
    def data(connection):
        rows = connection.execute(text("""
          SELECT path::text AS path,mode,governed,description
          FROM namespaces
          ORDER BY path
        """)).mappings().all()
        return {"namespaces": [dict(row) for row in rows]}
    return service.perform(context, "grants.admin", change=data)


def audit_events_list(service, context, query_params):
    parsed = {}

    def preflight(_connection):
        raw_limit = query_params.get("limit", "50")
        try:
            limit = int(raw_limit)
        except ValueError:
            return deny("VALIDATION_FAILED")
        if not 1 <= limit <= 200:
            return deny("VALIDATION_FAILED")
        parsed["limit"] = limit

        if "before_seq" in query_params:
            try:
                before_seq = int(query_params["before_seq"])
            except ValueError:
                return deny("VALIDATION_FAILED")
            if before_seq < 1:
                return deny("VALIDATION_FAILED")
            parsed["before_seq"] = before_seq

        for field in ("principal_id", "sponsor_id"):
            if field in query_params:
                try:
                    parsed[field] = str(UUID(query_params[field]))
                except ValueError:
                    return deny("VALIDATION_FAILED")

        for field in ("from", "to"):
            if field in query_params:
                try:
                    parsed[field] = datetime.fromisoformat(query_params[field])
                except ValueError:
                    return deny("VALIDATION_FAILED")

        for field in ("outcome", "namespace", "operation", "principal"):
            if field in query_params:
                parsed[field] = query_params[field]

    def data(connection):
        filters = []
        params = {"fetch_limit": parsed["limit"] + 1}
        if "before_seq" in parsed:
            filters.append("e.seq < :before_seq")
            params["before_seq"] = parsed["before_seq"]
        for argument, column in (
            ("sponsor_id", "e.sponsor_id"),
            ("principal_id", "e.principal_id"),
            ("outcome", "e.outcome"),
            ("namespace", "e.namespace"),
            ("operation", "e.operation"),
            ("principal", "p.slug"),
        ):
            if argument in parsed:
                filters.append(f"{column} = :{argument}")
                params[argument] = parsed[argument]
        for argument, operator in (("from", ">="), ("to", "<=")):
            if argument in parsed:
                filters.append(f"e.occurred_at {operator} :{argument}")
                params[argument] = parsed[argument]
        where = " WHERE " + " AND ".join(filters) if filters else ""
        rows = connection.execute(text(f"""
          SELECT e.seq,e.occurred_at,p.slug AS principal_slug,e.actor,e.surface,
            e.operation,e.namespace,e.outcome,
            e.decision_trace->>'code' AS code,
            CASE WHEN e.decision_trace ? 'step' AND jsonb_typeof(e.decision_trace->'step') = 'number'
                 THEN (e.decision_trace->>'step')::integer
                 ELSE NULL END AS step
          FROM audit_events e
          LEFT JOIN principals p ON p.id = e.principal_id
          {where}
          ORDER BY e.seq DESC
          LIMIT :fetch_limit
        """), params).mappings().all()
        has_more = len(rows) > parsed["limit"]
        events = [dict(row) for row in rows[:parsed["limit"]]]
        return {
            "events": events,
            "has_more": has_more,
            "next_before_seq": events[-1]["seq"] if has_more and events else None,
        }
    return service.perform(context, "audit.read", change=data, preflight=preflight)


def approve(service, context, identity):
    with service.engine.begin() as connection:
        decision = evaluate(connection, context, "approvals.review")
        if context.principal["role"] != "owner":
            decision = deny("TIER_FORBIDDEN", 3)
        row = connection.execute(text(
            "SELECT * FROM approvals WHERE id=:id FOR UPDATE"
        ), {"id": identity}).mappings().first()
        if not row:
            decision = deny("APPROVAL_NOT_FOUND")
        elif row["status"] != "pending":
            decision = deny("APPROVAL_NOT_PENDING")
        elif row["expires_at"] <= service.now():
            connection.execute(text("UPDATE approvals SET status='expired' WHERE id=:id"),
                               {"id": identity})
            decision = deny("APPROVAL_EXPIRED")
        requester = principal(connection, row["requester_id"]) if row else None
    if decision["outcome"] != "ALLOW":
        return service.record(context, decision, "approvals.review")
    if not requester or requester["status"] != "active":
        return service.record(context, deny("PRINCIPAL_INACTIVE"), "approvals.review")
    requested_context = PrincipalContext(
        requester, request_meta={**context.request_meta, "reviewer_id": str(context.id)},
    )
    if row["payload"].get("slug"):
        return create_principal(service, requested_context, row["payload"], approved=True,
                                approval_id=identity, reviewer=context.id)
    # Credential approval uses the same issuer checks and template evaluation.
    return issue_credential(service, requested_context, row["payload"], approved=True,
                            approval_id=identity, reviewer=context.id)


def approval_list(service, context):
    def data(connection):
        connection.execute(text("""
          UPDATE approvals SET status='expired'
          WHERE required_reviewer_id=:id AND status='pending' AND expires_at <= :now
        """), {"id": context.id, "now": service.now()})
        rows = connection.execute(text("""
          SELECT id,requester_id,required_reviewer_id,operation,payload,status,created_at,
            expires_at,reviewed_at,reviewed_by FROM approvals
          WHERE required_reviewer_id=:id ORDER BY created_at,id
        """), {"id": context.id}).mappings().all()
        return {"approvals": [dict(row) for row in rows]}
    return service.perform(context, "approvals.review", change=data)


def reject_approval(service, context, identity):
    def preflight(connection):
        row = connection.execute(text("SELECT * FROM approvals WHERE id=:id FOR UPDATE"),
                                 {"id": identity}).mappings().first()
        if not row or row["required_reviewer_id"] != context.id or row["status"] != "pending":
            return deny("APPROVAL_NOT_PENDING")

    def change(connection):
        connection.execute(text("""
          UPDATE approvals SET status='denied',reviewed_at=:now,reviewed_by=:reviewer WHERE id=:id
        """), {"id": identity, "now": service.now(), "reviewer": context.id})
        return {"outcome": "ALLOW"}
    return service.perform(context, "approvals.review", change=change, preflight=preflight)


def template_create(service, context, payload):
    def change(connection):
        row = connection.execute(text("""
          INSERT INTO credential_templates(name,target_role,target_tier,scopes,
            namespace_grants_template,default_expiry_days,requires_owner_approval,created_by)
          VALUES(:name,:role,:tier,:scopes,CAST(:grants AS jsonb),:days,:approval,:creator)
          RETURNING *
        """), {"name": payload["name"], "role": payload.get("target_role"),
               "tier": payload.get("target_tier"), "scopes": payload["scopes"],
               "grants": json.dumps(payload.get("namespace_grants_template", [])),
               "days": payload.get("default_expiry_days", 90),
               "approval": payload.get("requires_owner_approval", False),
               "creator": context.id}).mappings().one()
        return {"template": dict(row)}
    return service.perform(context, "credentials.admin", change=change)
