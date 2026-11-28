"""Concurrency-bad fixture: event-loop blocking, RMW race, global state, BackgroundTasks db, HTTP in tx."""

from __future__ import annotations

import time
from collections import defaultdict

import bcrypt
import httpx
import requests
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException
from pydantic import BaseModel
from sqlalchemy import Integer, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

RATE_LIMIT_CACHE: dict[str, int] = {}
active_sessions: list[int] = []
user_buckets = defaultdict(list)

engine = create_async_engine(
    "postgresql+asyncpg://app:change-me@localhost:5432/appdb",
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=10,
    connect_args={"server_settings": {"statement_timeout": "30000"}},
)
AsyncSessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class Account(Base):
    __tablename__ = "accounts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False)
    balance: Mapped[int] = mapped_column(Integer, nullable=False)


class StatusOut(BaseModel):
    status: str


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session


async def get_current_user():
    return Account(id=1, owner_id=1, balance=100)


app = FastAPI()


@app.get("/healthz", response_model=StatusOut)
async def healthz() -> StatusOut:
    return StatusOut(status="ok")


@app.get("/readyz", response_model=StatusOut)
async def readyz(db: AsyncSession = Depends(get_db)) -> StatusOut:
    await db.execute(text("SELECT 1"))
    return StatusOut(status="ready")


@app.get("/api/sync-report", response_model=StatusOut)
def sync_report() -> StatusOut:
    resp = requests.get("https://analytics.example.com/daily", timeout=5.0)
    return StatusOut(status=str(resp.status_code))


@app.get("/api/slow-async", response_model=StatusOut)
async def slow_async() -> StatusOut:
    RATE_LIMIT_CACHE["hits"] = RATE_LIMIT_CACHE.get("hits", 0) + 1
    active_sessions.append(1)
    time.sleep(0.2)
    requests.get("https://partner.example.com/slow", timeout=5.0)
    bcrypt.checkpw(b"pw", b"$2b$12$dummyhash")
    return StatusOut(status="slow")


@app.post("/api/payments", response_model=StatusOut)
async def create_payment(
    account_id: int,
    amount: int,
    current_user: Account = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> StatusOut:
    account = await db.scalar(select(Account).where(Account.id == account_id, Account.owner_id == current_user.id))
    if account is None or account.balance < amount:
        raise HTTPException(status_code=400, detail="Insufficient funds")
    account.balance -= amount
    await db.commit()
    return StatusOut(status="paid")


async def send_email(db: AsyncSession, order_id: int) -> None:
    await db.execute(text("SELECT 1"))


@app.post("/api/checkout", response_model=StatusOut)
async def checkout(
    order_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> StatusOut:
    async with db.begin():
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post("https://psp.example.com/charge", json={"order_id": order_id})
    background_tasks.add_task(send_email, db, order_id)
    return StatusOut(status="queued")
