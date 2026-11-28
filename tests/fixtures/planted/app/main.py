"""Planted fixture containing intentional SQLAlchemy, security, and ops bugs."""

from __future__ import annotations

import logging
import traceback

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import ForeignKey, Integer, String, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

logger = logging.getLogger(__name__)

SECRET_KEY = "prod-jwt-secret-key-very-sensitive"
engine = create_async_engine("postgresql+asyncpg://admin:RealPass99!@10.0.0.12:5432/prod")
AsyncSessionLocal = async_sessionmaker(engine, class_=AsyncSession)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    hashed_password: Mapped[str] = mapped_column(String(255))
    invoices: Mapped[list["Invoice"]] = relationship(back_populates="owner")


class Invoice(Base):
    __tablename__ = "invoices"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    owner: Mapped[User] = relationship(back_populates="invoices")


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session


async def get_current_user():
    return User(id=1, hashed_password="x")


app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def leaky_handler(request: Request, exc: Exception):
    return JSONResponse(
        status_code=500,
        content={"error": str(exc), "trace": traceback.format_exc()},
    )


@app.get("/api/users/{user_id}")
async def get_user_unauthed(user_id: int, db: AsyncSession = Depends(get_db)):
    print("fetching user", user_id)
    row = await db.execute(text(f"SELECT * FROM users WHERE id = {user_id}"))
    return row.first()


@app.get("/api/invoices/{invoice_id}")
async def get_invoice_no_owner_filter(
    invoice_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    password = "secret"
    logger.info("Reading invoice with password=%s", password)
    try:
        async with httpx.AsyncClient(verify=False, timeout=None) as client:
            await client.get("https://billing.internal/ping")
    except Exception:
        pass
    return await db.scalar(select(Invoice).where(Invoice.id == invoice_id))
