"""Clean FastAPI + SQLAlchemy 2.0 (async) fixture with decoys.

Docstring decoys that AST must ignore:
    time.sleep(10)
    requests.get("https://example.com")
    print("debug")
    allow_origins=["*"]
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
import os

import bcrypt
import httpx
import requests
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import ForeignKey, Index, Integer, String, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

logger = logging.getLogger(__name__)

ALLOWED_ROLES = {"admin", "member"}
# Decoy comment: time.sleep(5) requests.post("https://bad") print("nope")

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql+asyncpg://app:change-me@localhost:5432/appdb")

engine = create_async_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=10,
    connect_args={"server_settings": {"statement_timeout": "30000"}},
)

AsyncSessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    orders: Mapped[list["Order"]] = relationship(back_populates="owner", lazy="raise")


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (Index("ix_accounts_owner_currency", "owner_id", "currency"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    balance: Mapped[int] = mapped_column(Integer, nullable=False)


class Product(Base):
    __tablename__ = "products"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    stock: Mapped[int] = mapped_column(Integer, nullable=False)


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    owner: Mapped[User] = relationship(back_populates="orders", lazy="raise")


class OrderOut(BaseModel):
    id: int
    owner_id: int


class AccountOut(BaseModel):
    id: int
    balance: int


class HealthOut(BaseModel):
    status: str


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session


async def get_current_user():
    return User(id=1)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _app.state.http = httpx.AsyncClient(timeout=5.0)
    try:
        yield
    finally:
        await _app.state.http.aclose()
        await engine.dispose()


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://app.example.com"],
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
)


@app.exception_handler(Exception)
async def safe_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled error path=%s err=%s", request.url.path, str(exc))
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


@app.get("/healthz", response_model=HealthOut)
async def healthz() -> HealthOut:
    return HealthOut(status="ok")


@app.get("/readyz", response_model=HealthOut)
async def readyz(db: AsyncSession = Depends(get_db)) -> HealthOut:
    try:
        await db.execute(text("SELECT 1"))
    except Exception:
        raise HTTPException(status_code=503, detail="Database unavailable")
    return HealthOut(status="ready")


@app.get("/api/sync-ping", response_model=HealthOut)
def sync_ping() -> HealthOut:
    resp = requests.get("https://status.example.com/health", timeout=3.0)
    return HealthOut(status=str(resp.status_code))


async def send_receipt(order_id: int) -> None:
    async with AsyncSessionLocal() as db:
        await db.get(Order, order_id)


@app.post("/api/orders", response_model=OrderOut)
async def create_order(
    background_tasks: BackgroundTasks,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Order:
    await app.state.http.get("https://rates.example.com/quote")

    order = Order(owner_id=current_user.id, idempotency_key=idempotency_key)
    db.add(order)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Duplicate order")

    background_tasks.add_task(send_receipt, order.id)
    logger.info("Created order user_id=%s order_id=%s", current_user.id, order.id)
    return order


@app.get("/api/orders/{order_id}", response_model=OrderOut)
async def get_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Order:
    order = await db.scalar(select(Order).where(Order.id == order_id, Order.owner_id == current_user.id))
    if order is None:
        raise HTTPException(status_code=404, detail="Not found")
    return order


@app.post("/api/accounts/{account_id}/withdraw", response_model=AccountOut)
async def withdraw(
    account_id: int,
    amount: int,
    pin: str,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Account:
    await asyncio.to_thread(bcrypt.checkpw, pin.encode(), b"$2b$12$dummyhash")
    account = await db.scalar(
        select(Account)
        .where(Account.id == account_id, Account.owner_id == current_user.id)
        .with_for_update()
    )
    if account is None or account.balance < amount:
        raise HTTPException(status_code=409, detail="Insufficient balance")
    existing = await db.scalar(select(Order).where(Order.idempotency_key == idempotency_key))
    if existing is not None:
        return account
    account.balance -= amount
    await db.commit()
    return account


@app.post("/api/products/{product_id}/reserve", response_model=HealthOut)
async def reserve_stock(
    product_id: int,
    qty: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> HealthOut:
    _ = current_user
    updated = await db.scalar(
        update(Product)
        .where(Product.id == product_id, Product.stock >= qty)
        .values(stock=Product.stock - qty)
        .returning(Product.id)
    )
    if updated is None:
        raise HTTPException(status_code=409, detail="Out of stock")
    await db.commit()
    return HealthOut(status="reserved")


if __name__ == "__main__":
    print("clean fixture cli")
