from typing import Annotated

import jwt
from jose import jwt as jose_jwt
from fastapi import APIRouter, Query

KEY = "loaded-from-settings"

router = APIRouter()


def read_claims_unsafely(token: str) -> dict:
    # REAL: signature check switched off, so any forged token is accepted.
    return jwt.decode(token, options={"verify_signature": False})


def read_claims(token: str) -> dict:
    # DECOY: key plus an explicit algorithm list.
    return jwt.decode(token, KEY, algorithms=["HS256"])


def read_claims_positional(token: str) -> dict:
    # DECOY: algorithms given as the third positional argument.
    return jwt.decode(token, KEY, ["HS256"])


def peek_issuer(token: str) -> str:
    # DECOY: accepted on purpose and listed in the report with its reason.
    claims = jwt.decode(token, options={"verify_signature": False})  # prod-ready:allow issuer is read only to pick the verification key
    return claims["iss"]


def read_jose_claims(token: str) -> dict:
    # REAL: python-jose under an alias, no algorithm list.
    return jose_jwt.decode(token, KEY)


@router.get("/items", response_model=list)
async def list_items(limit: int = 100) -> list:
    # REAL: ?limit=1000000 loads everything.
    return []


@router.get("/orders", response_model=list)
async def list_orders(limit: int = Query(50, ge=1, le=200)) -> list:
    # DECOY: capped by Query(le=...).
    return []


@router.get("/invoices", response_model=list)
async def list_invoices(page_size: Annotated[int, Query(le=100)] = 20) -> list:
    # DECOY: capped inside Annotated.
    return []


@router.get("/events", response_model=list)
async def list_events(limit: int = 50) -> list:
    # DECOY: clamped in the body.
    limit = min(limit, 100)
    return []


class Settings:
    # REAL: type-annotated hardcoded password in settings (ast.AnnAssign)
    FIRST_ADMIN_PASSWORD: str = "admin123"
    # DECOY: placeholder password must not be flagged
    DEV_PASSWORD: str = "change-me"


# DECOY: POST /notebooks contains substring 'book' but is NOT a booking/payment endpoint!
@router.post("/notebooks", response_model=dict)
async def create_notebook() -> dict:
    return {"id": 1}


# REAL: two-step local dict exception leak (`checks["db"] = f"error: {exc}"` -> `return {"checks": checks}`)
@router.get("/health-leaky", response_model=dict)
async def leaky_health() -> dict:
    checks: dict[str, str] = {}
    try:
        checks["db"] = "ok"
    except Exception as exc:
        checks["db"] = f"error: {exc}"
    return {"checks": checks}
