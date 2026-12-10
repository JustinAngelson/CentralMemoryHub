"""Stage B admin UI static serving, strict CSP/header, and hygiene tests."""
import re
from pathlib import Path

import pytest

ADMIN_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
    "form-action 'self'; object-src 'none'"
)
PUBLIC_CSP = "frame-ancestors 'none'; object-src 'none'; base-uri 'self'"

ADMIN_UI_DIR = Path(__file__).resolve().parents[2] / "src" / "cmh" / "admin_ui"

# Fictional-only guard: ensure no secrets or browser storage leak into static files.
FORBIDDEN_PATTERNS = [
    re.compile(r"cmh_[pa]k_[A-Za-z0-9_-]{16,}"),
    re.compile(r"localStorage", re.IGNORECASE),
    re.compile(r"sessionStorage", re.IGNORECASE),
]


def test_admin_ui_routes_serve_static_files_with_strict_csp_and_no_store(identity):
    # Confirm /admin/api/* is never shadowed by the /admin UI routes (also records audit event).
    whoami = identity.request(identity.owner_client, "GET", "/admin/api/whoami")
    assert whoami.status_code == 200

    expected_routes = [
        ("/admin", "text/html"),
        ("/admin/", "text/html"),
        ("/admin/styles.css", "text/css"),
        ("/admin/app.js", "javascript"),
    ]
    for path, content_type_part in expected_routes:
        response = identity.owner_client.get(path)
        assert response.status_code == 200, f"Expected 200 on {path}, got {response.status_code}"
        assert content_type_part in response.headers.get("content-type", "").lower()
        assert response.headers.get("cache-control") == "no-store"
        assert response.headers.get("x-frame-options") == "DENY"
        assert response.headers.get("x-content-type-options") == "nosniff"
        assert response.headers.get_list("content-security-policy") == [ADMIN_CSP]
        assert len(response.text.strip()) > 0

    # Public landing page keeps its default CSP and is not affected.
    landing = identity.owner_client.get("/")
    assert landing.status_code == 200
    assert landing.headers.get_list("content-security-policy") == [PUBLIC_CSP]
    assert landing.headers.get("cache-control") != "no-store"


@pytest.mark.no_app_operation(reason="Static HTML/CSS/JS hygiene inspection; no HTTP or service calls")
def test_admin_ui_files_have_no_inline_script_or_style_and_no_cdn():
    index_path = ADMIN_UI_DIR / "index.html"
    css_path = ADMIN_UI_DIR / "styles.css"
    js_path = ADMIN_UI_DIR / "app.js"
    assert index_path.is_file(), "src/cmh/admin_ui/index.html must exist"
    assert css_path.is_file(), "src/cmh/admin_ui/styles.css must exist"
    assert js_path.is_file(), "src/cmh/admin_ui/app.js must exist"

    html = index_path.read_text(encoding="utf-8")
    # No <style> blocks or inline style="" attributes.
    assert not re.search(r"<style\b", html, re.IGNORECASE)
    assert not re.search(r"\sstyle\s*=", html, re.IGNORECASE)
    # No inline event handlers (onclick=, onsubmit=, onchange=, etc.).
    assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
    # Every <script> tag must have a local src="/admin/..." and an empty body.
    scripts = re.findall(r"<script\b([^>]*)>(.*?)</script>", html, re.IGNORECASE | re.DOTALL)
    assert scripts, "index.html should load /admin/app.js"
    for attrs, body in scripts:
        assert body.strip() == "", "Inline script body is forbidden under strict CSP"
        src_match = re.search(r'src\s*=\s*"([^"]+)"', attrs)
        assert src_match and src_match.group(1).startswith("/admin/"), (
            f"Script src must be self-hosted under /admin/, got: {attrs!r}"
        )
    # Every <link> stylesheet must be self-hosted under /admin/.
    links = re.findall(r"<link\b([^>]*)>", html, re.IGNORECASE)
    assert links, "index.html should load /admin/styles.css"
    for attrs in links:
        href_match = re.search(r'href\s*=\s*"([^"]+)"', attrs)
        assert href_match and href_match.group(1).startswith("/admin/"), (
            f"Link href must be self-hosted under /admin/, got: {attrs!r}"
        )

    # Check all files in admin_ui for forbidden storage/secret patterns and external imports.
    for file_path in sorted(ADMIN_UI_DIR.rglob("*")):
        if not file_path.is_file():
            continue
        text = file_path.read_text(encoding="utf-8")
        for pattern in FORBIDDEN_PATTERNS:
            assert not pattern.search(text), f"Forbidden pattern {pattern.pattern} in {file_path.name}"
        if file_path.suffix == ".css":
            assert "@import" not in text.lower(), "External @import is forbidden under strict CSP"
            assert "http://" not in text.lower() and "https://" not in text.lower()


@pytest.mark.no_app_operation(reason="Static HTML/JS contract inspection; no HTTP or service calls")
def test_admin_ui_html_and_js_cover_required_screens_and_auth_code_handling():
    html = (ADMIN_UI_DIR / "index.html").read_text(encoding="utf-8")
    js = (ADMIN_UI_DIR / "app.js").read_text(encoding="utf-8")

    # Required screens present in the UI shell.
    for marker in (
        "Overview",
        "People",
        "Tokens",
        "Access",
        "Activity",
        "Account",
        "Owner only",
    ):
        assert marker.lower() in html.lower(), f"Missing UI section/text: {marker}"

    # Connector guidance in show-once dialog.
    assert "https://centralmemoryhub.com/mcp" in (html + js)
    assert "API key" in (html + js)

    # Route- and code-aware 401 handling + same-password warning.
    for code in ("AUTH_INVALID", "AUTH_EXPIRED", "AUTH_REVOKED", "AUTH_MISSING", "AUTH_LOCKED"):
        assert code in js, f"Expected explicit handling for {code} in app.js"
    assert "/admin/api/password" in js
    assert "Current password is wrong" in js
    assert "same as" in js.lower() or "different from" in js.lower()
