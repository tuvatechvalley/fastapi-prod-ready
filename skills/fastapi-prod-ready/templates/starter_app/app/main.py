from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import CurrentUser, get_current_user
from app.config import settings
from app.db import engine, get_db
from app.models import Account, Order, Withdrawal
from app.schemas import AccountOut, HealthOut, OrderCreate, OrderOut, WithdrawIn

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    await engine.dispose()


app = FastAPI(title="FastAPI Production Starter", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
)


@app.middleware("http")
async def attach_request_id(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    request.state.request_id = request_id
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    request_id = getattr(request.state, "request_id", "unknown")
    logger.exception("Unhandled error request_id=%s path=%s", request_id, request.url.path)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "Internal server error", "request_id": request_id},
    )


@app.get("/healthz", response_model=HealthOut)
async def healthz() -> HealthOut:
    return HealthOut(status="ok")


@app.get("/readyz", response_model=HealthOut)
async def readyz(db: AsyncSession = Depends(get_db)) -> HealthOut:
    try:
        await db.execute(text("SELECT 1"))
    except Exception:
        logger.exception("Readiness check failed")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Database unavailable")
    return HealthOut(status="ready")


@app.post("/api/orders", response_model=OrderOut, status_code=status.HTTP_201_CREATED)
async def create_order(
    payload: OrderCreate,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Order:
    order = Order(owner_id=current_user.id, idempotency_key=idempotency_key, amount=payload.amount)
    db.add(order)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await db.scalar(
            select(Order).where(Order.idempotency_key == idempotency_key, Order.owner_id == current_user.id)
        )
        if existing is not None:
            return existing
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Duplicate idempotency key")
    await db.refresh(order)
    return order


@app.get("/api/orders/{order_id}", response_model=OrderOut)
async def get_order(
    order_id: int,
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Order:
    order = await db.scalar(
        select(Order).where(Order.id == order_id, Order.owner_id == current_user.id)
    )
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    return order


@app.post("/api/accounts/{account_id}/withdraw", response_model=AccountOut)
async def withdraw(
    account_id: int,
    payload: WithdrawIn,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Account:
    # Works cleanly with SQLAlchemy 2.0 autobegin even when get_current_user queries the DB.
    account = await db.scalar(
        select(Account)
        .where(Account.id == account_id, Account.owner_id == current_user.id)
        .with_for_update()
    )
    if account is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")

    existing_tx = await db.scalar(
        select(Withdrawal).where(
            Withdrawal.owner_id == current_user.id,
            Withdrawal.idempotency_key == idempotency_key,
        )
    )
    if existing_tx is not None:
        return account

    if account.balance < payload.amount:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Insufficient balance")

    db.add(
        Withdrawal(
            owner_id=current_user.id,
            account_id=account.id,
            idempotency_key=idempotency_key,
            amount=payload.amount,
        )
    )
    account.balance -= payload.amount
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        refreshed = await db.scalar(
            select(Account).where(Account.id == account_id, Account.owner_id == current_user.id)
        )
        if refreshed is not None:
            return refreshed
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Duplicate withdrawal request")
    return account
