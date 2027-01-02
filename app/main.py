import logging
import sqlite3
from contextlib import asynccontextmanager
from time import monotonic

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse

from app.config import DISCLAIMER, Settings
from app.db import Database
from app.ledger import LedgerError
from app.routes import admin, admin_ui, identity, public, simulator, transactions

logger = logging.getLogger(__name__)


class RequestLimits:
    def __init__(self, app):
        self.app = app
        self.window = -1
        self.clients: dict[str, int] = {}
        self.cors_origins: tuple[str, ...] = ()
        self.http_app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        settings = scope["app"].state.settings
        minute = int(monotonic() // 60)
        if minute != self.window:
            self.window = minute
            self.clients.clear()
        client = scope.get("client")
        host = client[0] if client else "unknown"
        count = self.clients.get(host, 0)
        if count >= settings.rate_limit_per_minute or (not count and len(self.clients) >= 4096):
            response = JSONResponse({"detail": "Rate limit exceeded"}, 429, headers={"Retry-After": "60"})
            await response(scope, receive, send)
            return
        self.clients[host] = count + 1

        max_body = (
            settings.identity_max_body_bytes
            if scope.get("path", "").startswith("/identity/")
            else settings.max_body_bytes
        )
        too_large = JSONResponse({"detail": "Request body too large"}, 413)
        for name, value in scope["headers"]:
            if name == b"content-length":
                digits = value.lstrip(b"0") or b"0"
                if value.isdigit() and (len(digits) > 20 or int(digits) > max_body):
                    await too_large(scope, receive, send)
                    return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > max_body:
                await too_large(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break

        sent = False

        async def buffered_receive():
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        if settings.cors_origins != self.cors_origins:
            self.cors_origins = settings.cors_origins
            self.http_app = CORSMiddleware(
                self.app, allow_origins=list(self.cors_origins), allow_methods=["GET", "POST", "DELETE"],
                allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
            ) if self.cors_origins else self.app
        await self.http_app(scope, buffered_receive, send)


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings if settings is not None else Settings.from_env()
        app.state.db = Database(app.state.settings.db_path)
        app.state.db.initialize()
        yield

    app = FastAPI(
        title="Libre Guild Sandbox",
        version="0.1.0",
        description=f"{DISCLAIMER}. A play-money double-entry ledger; no real currency, payments, or compute services.",
        lifespan=lifespan,
    )
    app.add_middleware(RequestLimits)
    app.include_router(public.router)
    app.include_router(admin.router)
    app.include_router(admin_ui.router)
    app.include_router(simulator.router)
    app.include_router(transactions.router)
    app.include_router(identity.router)

    @app.exception_handler(LedgerError)
    async def ledger_error(request: Request, exc: LedgerError):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        errors = [{"loc": error["loc"], "msg": error["msg"], "type": error["type"]} for error in exc.errors()]
        return JSONResponse({"detail": errors}, status_code=422)

    @app.exception_handler(sqlite3.OperationalError)
    async def sqlite_error(request: Request, exc: sqlite3.OperationalError):
        code = getattr(exc, "sqlite_errorcode", 0) & 0xff
        if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            return JSONResponse({"detail": "Ledger busy; retry with the same Idempotency-Key"}, 503,
                                headers={"Retry-After": "1"})
        logger.error("Unexpected SQLite error", exc_info=exc)
        return JSONResponse({"detail": "Ledger database error"}, 500)

    return app


app = create_app()
