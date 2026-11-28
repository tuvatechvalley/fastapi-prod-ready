from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import APIRouter, FastAPI, Header, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from slowapi import Limiter
from sqlalchemy import select, text

from app.deps import DB, Editor
from app.security import verify_password

# REAL (P1.4): Limiter without storage_uri and never attached via middleware or @limiter.limit()
limiter = Limiter(key_func=lambda r: "ip")

app = FastAPI()  # REAL (P1.6): missing lifespan + engine.dispose()

# REAL (P1.2): 1-hop CORS variable falling back to ["*"] with allow_credentials=True
origins = ["https://app.example.com"] if False else ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class OkOut(BaseModel):
    ok: bool


class NotificationClient:
    async def send_to_tokens(self, tokens: list[str]) -> None:
        _ = tokens


fcm = NotificationClient()


@app.get("/healthz", response_model=OkOut)
async def healthz() -> OkOut:
    return OkOut(ok=True)


# REAL (P1.6): /readyz executes DB query without try/except -> returns 500 instead of 503
@app.get("/readyz", response_model=OkOut)
async def readyz(db: DB) -> OkOut:
    await db.execute(text("SELECT 1"))
    return OkOut(ok=True)


# REAL (P1.1): 2-pass blocking helper call (`verify_password` calls `bcrypt.checkpw`) inside async def
@app.post("/auth/login", response_model=OkOut)
async def login_blocking(password: str) -> OkOut:
    ok = verify_password(password, b"$2b$12$dummyhash")
    return OkOut(ok=ok)


# DECOY (P1.1): same helper offloaded with asyncio.to_thread must NOT trigger!
@app.post("/auth/login-safe", response_model=OkOut)
async def login_safe(password: str) -> OkOut:
    ok = await asyncio.to_thread(verify_password, password, b"$2b$12$dummyhash")
    return OkOut(ok=ok)


# REAL (P1.3): SQLAlchemy 2.0 autobegin transaction holding connection open across external HTTP call
@app.post("/notify", response_model=OkOut)
async def notify_users(db: DB) -> OkOut:
    tokens = await db.scalars(select(text("1")))
    await fcm.send_to_tokens(list(tokens))
    await db.commit()
    return OkOut(ok=True)


# DECOY (P1.3): HTTP call happens AFTER db.commit() -> safe!
@app.post("/notify-safe", response_model=OkOut)
async def notify_safe(db: DB) -> OkOut:
    tokens = await db.scalars(select(text("1")))
    await db.commit()
    await fcm.send_to_tokens(list(tokens))
    return OkOut(ok=True)


# REAL (P1.5): check-then-insert race without IntegrityError or ON CONFLICT
@app.post("/profiles", response_model=OkOut)
async def ensure_profile(user_id: int, db: DB) -> OkOut:
    existing = await db.scalar(select(text("1")))
    if existing is None:
        db.add(object())
        await db.commit()
    return OkOut(ok=True)


# REAL (P1.5): unbounded UploadFile.read() + Path.rglob inside async def
@app.post("/upload-bad", response_model=OkOut)
async def upload_bad(file: UploadFile) -> OkOut:
    _data = await file.read()
    _files = list(Path("/tmp").rglob("*.txt"))
    return OkOut(ok=bool(_data) and bool(_files))


# DECOY (P1.5): bounded chunked UploadFile.read(65536) must NOT trigger!
@app.post("/upload-safe", response_model=OkOut)
async def upload_safe(file: UploadFile) -> OkOut:
    _chunk = await file.read(65536)
    return OkOut(ok=bool(_chunk))


# REAL (P1.6): fake idempotency (`_ = idempotency_key` does not actually deduplicate!)
@app.post("/api/wallet/withdraw", response_model=OkOut)
async def fake_idemp_withdraw(
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
) -> OkOut:
    _ = idempotency_key
    return OkOut(ok=True)


# DECOY (P2.1): RBAC Editor route on /{item_id} must NOT trigger idor-missing-ownership!
@app.delete("/catalog/{item_id}", response_model=OkOut)
async def delete_catalog_item(item_id: int, user: Editor) -> OkOut:
    _ = (item_id, user)
    return OkOut(ok=True)
