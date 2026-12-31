import hmac
from hashlib import sha256
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.db import Database

bearer = HTTPBearer(auto_error=False)
Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[!-~]+$")]


def database(request: Request) -> Database:
    return request.app.state.db


DB = Annotated[Database, Depends(database)]


def unauthorized():
    return HTTPException(401, "Invalid bearer credentials", headers={"WWW-Authenticate": "Bearer"})


def key_hash(secret: str) -> str:
    return sha256(secret.encode()).hexdigest()


def require_admin(request: Request, credentials: Credentials):
    if credentials is None or not hmac.compare_digest(
        credentials.credentials.encode(), request.app.state.settings.admin_api_key.encode()
    ):
        raise unauthorized()


def require_agent(db: DB, credentials: Credentials) -> int:
    if credentials is None:
        raise unauthorized()
    with db.connect() as conn:
        row = conn.execute("SELECT id FROM accounts WHERE kind = 'agent' AND api_key_hash = ?",
                           (key_hash(credentials.credentials),)).fetchone()
    if row is None:
        raise unauthorized()
    return row["id"]


AgentID = Annotated[int, Depends(require_agent)]
