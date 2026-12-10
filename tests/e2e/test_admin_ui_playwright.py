"""Playwright smoke test for Admin UI v1 against the compose stack.

Runs in CI against http://localhost:8080 (matching docker-compose CMH_PUBLIC_URL)
with fictional data only. Never prints tokens in logs; masks the show-once token
in the DOM before capturing a screenshot.
"""
import os
import secrets
from pathlib import Path

import httpx
from playwright.sync_api import sync_playwright

BASE_URL = os.environ.get("CMH_PLAYWRIGHT_BASE_URL", "http://localhost:8080").rstrip("/")
BOOTSTRAP_TOKEN = os.environ.get("CMH_BOOTSTRAP_TOKEN", "")
SCREENSHOT_DIR = Path(os.environ.get("CMH_SCREENSHOT_DIR", "generated-artifacts/admin-ui-screenshots"))


def _setup_fictional_stack():
    assert BOOTSTRAP_TOKEN, "CMH_BOOTSTRAP_TOKEN must be set for Playwright smoke test"
    owner_email = "morgan.avery@example.invalid"
    owner_password = "fictional-owner-pass-" + secrets.token_hex(8)
    headers = {"Origin": BASE_URL}

    with httpx.Client(base_url=BASE_URL, timeout=15.0) as client:
        boot = client.post(
            "/admin/api/bootstrap",
            headers={**headers, "Authorization": f"Bearer {BOOTSTRAP_TOKEN}"},
            json={
                "slug": "morgan-owner",
                "display_name": "Morgan Avery",
                "email": owner_email,
                "password": owner_password,
            },
        )
        assert boot.status_code == 201, f"Bootstrap failed: {boot.status_code} {boot.text}"
        # httpx refuses to auto-send Secure cookies over http://localhost; forward the
        # bootstrap session cookie explicitly for setup only (Chromium handles localhost
        # Secure cookies natively as a Potentially Trustworthy Origin).
        session_cookie = boot.cookies.get("cmh_session")
        assert session_cookie, "Bootstrap did not set cmh_session cookie"
        setup_headers = {**headers, "Cookie": f"cmh_session={session_cookie}"}

        # Create a fictional human principal so the UI has a target for token issuance.
        created = client.post(
            "/admin/api/principals",
            headers=setup_headers,
            json={
                "kind": "human",
                "slug": "alex-rivera",
                "display_name": "Alex Rivera",
                "role": "partner",
                "tier": 3,
                "email": "alex.rivera@example.invalid",
                "password": "fictional-partner-pw-" + secrets.token_hex(6),
            },
        )
        assert created.status_code == 201, f"Create principal failed: {created.status_code} {created.text}"

        # Create a fictional namespace and grant Alex read access so Access screen has rows.
        ns = client.post(
            "/admin/api/namespaces",
            headers=setup_headers,
            json={"path": "org.demo", "mode": "flag", "description": "Fictional demo workspace"},
        )
        assert ns.status_code == 201, f"Namespace create failed: {ns.status_code} {ns.text}"

        granted = client.post(
            "/admin/api/grants",
            headers=setup_headers,
            json={
                "principal_id": created.json()["principal"]["id"],
                "namespace": "org.demo",
                "permission": "read",
            },
        )
        assert granted.status_code == 201, f"Grant failed: {granted.status_code} {granted.text}"

        # Sign out setup client so Chromium starts cleanly.
        client.post("/admin/api/logout", headers=setup_headers)

    return owner_email, owner_password


def test_admin_ui_end_to_end_smoke():
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    owner_email, owner_password = _setup_fictional_stack()
    console_errors = []
    page_errors = []
    csp_violations = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 1280, "height": 840})
        page = context.new_page()

        def on_console(msg):
            if msg.type != "error":
                return
            # Chromium logs expected 401 responses (initial unauthenticated whoami and
            # the intentional wrong-password test) as network console errors.
            if "status of 401 (Unauthorized)" in msg.text:
                return
            console_errors.append(msg.text)

        page.on("console", on_console)
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.expose_function("recordCspViolation", lambda directive: csp_violations.append(directive))
        page.add_init_script(
            "document.addEventListener('securitypolicyviolation', "
            "(e) => window.recordCspViolation(e.violatedDirective));"
        )

        # 1. Load /admin/ and sign in.
        page.goto(f"{BASE_URL}/admin/", wait_until="networkidle")
        page.fill("#login-email", owner_email)
        page.fill("#login-password", owner_password)
        page.click("#login-submit")

        # 2. Overview loads with audit chain valid.
        page.wait_for_selector("#view-overview:not(.hidden)", timeout=10000)
        page.wait_for_selector("#chain-status-badge", timeout=10000)
        assert "valid" in page.inner_text("#chain-status-badge").lower()
        page.screenshot(path=str(SCREENSHOT_DIR / "01-overview.png"), full_page=True)

        # 3. Account: client-side same-password warning + 401 AUTH_INVALID stays signed in.
        page.click('button[data-view="account"]')
        page.wait_for_selector("#view-account:not(.hidden)")

        page.fill("#pw-current", owner_password)
        page.fill("#pw-new", owner_password)
        page.fill("#pw-confirm", owner_password)
        page.click("#pw-submit")
        page.wait_for_selector("#pw-message:not(.hidden)")
        assert "same as" in page.inner_text("#pw-message").lower()
        assert page.is_visible("#app-nav"), "User must remain signed in after same-password warning"

        page.fill("#pw-current", "wrong-fictional-current-password-999")
        page.fill("#pw-new", "fictional-valid-replacement-pw-123")
        page.fill("#pw-confirm", "fictional-valid-replacement-pw-123")
        page.click("#pw-submit")
        page.wait_for_function(
            "() => document.querySelector('#pw-message')?.textContent?.toLowerCase().includes('current password is wrong')"
        )
        assert page.is_visible("#app-nav"), (
            "AUTH_INVALID on POST /admin/api/password must keep user signed in"
        )
        assert page.is_hidden("#view-login"), "Must not bounce to sign-in on wrong current password"

        # 4. People & agents shows fictional principal.
        page.click('button[data-view="principals"]')
        page.wait_for_selector("#view-principals:not(.hidden)")
        page.locator("#principals-table").filter(has_text="Alex Rivera").wait_for(timeout=10000)
        page.screenshot(path=str(SCREENSHOT_DIR / "02-principals.png"), full_page=True)

        # 5. Tokens: issue a token for Alex Rivera, verify show-once dialog, mask before screenshot, close & revoke.
        page.click('button[data-view="tokens"]')
        page.wait_for_selector("#view-tokens:not(.hidden)")
        page.wait_for_selector("#tokens-tbody tr", timeout=10000)
        page.click("#btn-new-token")
        page.wait_for_selector("#modal-new-token:not(.hidden)")

        # Select Alex Rivera by label.
        alex_value = page.eval_on_selector(
            "#new-token-principal",
            "(sel) => Array.from(sel.options).find((o) => o.textContent.includes('alex-rivera'))?.value || ''",
        )
        assert alex_value, "Alex Rivera should appear in principal selector"
        page.select_option("#new-token-principal", alex_value)
        page.select_option("#new-token-template", "personal-ai-client")
        page.fill("#new-token-name", "alex-claude-code")
        page.click("#new-token-submit")

        # Show-once dialog opens with a real cmh_pk_ token (never log the value).
        page.wait_for_selector("#modal-show-token:not(.hidden)", timeout=10000)
        token_ok = page.eval_on_selector(
            "#show-token-value",
            "(el) => /^cmh_pk_[A-Za-z0-9_-]{20,}$/.test(el.textContent.trim())",
        )
        assert token_ok, "Show-once dialog must display a newly minted cmh_pk_ token"
        assert "https://centralmemoryhub.com/mcp" in page.inner_text("#modal-show-token")
        assert "API key" in page.inner_text("#modal-show-token")

        # Mask token text in the DOM before taking the screenshot.
        page.eval_on_selector("#show-token-value", "(el) => { el.textContent = 'cmh_pk_••••••••••••••••••••••••••••••'; }")
        page.eval_on_selector(
            "#show-token-header",
            "(el) => { el.textContent = 'Authorization: Bearer cmh_pk_••••••••••••••••••••••••••••••'; }",
        )
        page.screenshot(path=str(SCREENSHOT_DIR / "03-token-dialog-masked.png"), full_page=True)

        # Close dialog and verify token value is cleared from DOM.
        page.click("#show-token-close")
        page.wait_for_selector("#modal-show-token", state="hidden", timeout=10000)
        assert page.inner_text("#show-token-value").strip() == ""
        page.locator("#tokens-table").filter(has_text="alex-claude-code").wait_for(timeout=10000)

        # Revoke the token via the UI.
        revoke_btn = page.locator("#tokens-table tr", has_text="alex-claude-code").locator('button[data-action="revoke"]')
        revoke_btn.click()
        page.wait_for_selector("#modal-revoke-token:not(.hidden)")
        assert "alex-claude-code" in page.inner_text("#revoke-token-label")
        page.fill("#revoke-token-reason", "Playwright smoke cleanup")
        page.click("#revoke-token-submit")
        page.wait_for_selector("#modal-revoke-token", state="hidden", timeout=10000)

        revoked_row = page.locator("#tokens-table tr", has_text="alex-claude-code")
        revoked_row.filter(has_text="Revoked").wait_for(timeout=10000)
        page.screenshot(path=str(SCREENSHOT_DIR / "04-tokens-revoked.png"), full_page=True)

        # 6. Access & Activity screens render cleanly.
        page.click('button[data-view="access"]')
        page.wait_for_selector("#view-access:not(.hidden)")
        page.locator("#namespaces-table").filter(has_text="org.demo").wait_for(timeout=10000)

        page.click('button[data-view="activity"]')
        page.wait_for_selector("#view-activity:not(.hidden)")
        page.locator("#activity-table").filter(has_text="ALLOW").wait_for(timeout=10000)

        # 7. Sign out returns to sign-in view.
        page.click("#btn-sign-out")
        page.wait_for_selector("#view-login:not(.hidden)", timeout=10000)

        browser.close()

    assert not csp_violations, f"CSP violations detected: {csp_violations}"
    assert not page_errors, f"Uncaught page errors detected: {page_errors}"
    assert not console_errors, f"Unexpected browser console errors detected: {console_errors}"
