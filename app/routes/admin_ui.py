"""Serve the self-contained landing page and admin web UI (no external assets)."""

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter(tags=["ui"])
_STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
}


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def index_page():
    return HTMLResponse(content=(_STATIC_DIR / "index.html").read_text(encoding="utf-8"), headers=_SECURITY_HEADERS)


@router.get("/admin-ui", response_class=HTMLResponse, include_in_schema=False)
def admin_ui():
    return HTMLResponse(content=(_STATIC_DIR / "admin.html").read_text(encoding="utf-8"), headers=_SECURITY_HEADERS)


@router.get("/simulator", response_class=HTMLResponse, include_in_schema=False)
def simulator_ui():
    return HTMLResponse(content=(_STATIC_DIR / "simulator.html").read_text(encoding="utf-8"), headers=_SECURITY_HEADERS)
