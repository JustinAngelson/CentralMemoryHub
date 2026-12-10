"""Static Admin UI v1 files served under /admin with strict CSP and no-store."""
from pathlib import Path

from fastapi import APIRouter
from starlette.responses import HTMLResponse, Response

ADMIN_UI_DIR = Path(__file__).parents[1] / "admin_ui"


def admin_ui_router() -> APIRouter:
    router = APIRouter(include_in_schema=False)

    @router.get("/admin", response_class=HTMLResponse)
    @router.get("/admin/", response_class=HTMLResponse)
    def admin_index():
        return HTMLResponse((ADMIN_UI_DIR / "index.html").read_text(encoding="utf-8"))

    @router.get("/admin/styles.css")
    def admin_styles():
        return Response(
            (ADMIN_UI_DIR / "styles.css").read_text(encoding="utf-8"),
            media_type="text/css; charset=utf-8",
        )

    @router.get("/admin/app.js")
    def admin_script():
        return Response(
            (ADMIN_UI_DIR / "app.js").read_text(encoding="utf-8"),
            media_type="application/javascript; charset=utf-8",
        )

    return router
