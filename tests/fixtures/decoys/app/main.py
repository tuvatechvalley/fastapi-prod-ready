import asyncio

import httpx
import requests
from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from app.deps import DB, CurrentUser, aktif_kullanici
from app.errors import AppError, TutarHatasi
from slowapi.errors import RateLimitExceeded

app = FastAPI()
korumali = APIRouter(dependencies=[Depends(aktif_kullanici)])

# DECOY: per-process caches and a task registry are fine with many workers.
_key_cache: dict = {"keys": {}, "fetched_at": 0.0}
_access_token: dict = {"value": None, "exp": 0.0}
_tasks: set[asyncio.Task] = set()

# REAL: a rate-limit counter per worker lets clients through N times the limit.
rate_limit_hits: dict[str, int] = {}


def remember(key: str) -> None:
    _key_cache["keys"][key] = 1
    _access_token["value"] = key
    rate_limit_hits[key] = rate_limit_hits.get(key, 0) + 1


def hesapla(tutar: int) -> dict:
    if tutar < 0:
        raise TutarHatasi("Tutar negatif olamaz.")
    return {"tutar": tutar}


@app.exception_handler(AppError)
async def app_error_handler(_: Request, exc: AppError) -> JSONResponse:
    # DECOY: the project's own error message and code are the public contract.
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail, "code": exc.code})


@app.exception_handler(HTTPException)
async def http_error_handler(_: Request, exc: HTTPException) -> JSONResponse:
    # DECOY: only the status code goes into the body.
    return JSONResponse({"hata": "İstek işlenemedi.", "kod": f"http_{exc.status_code}"}, status_code=exc.status_code)


@app.exception_handler(RateLimitExceeded)
async def rate_limited_handler(_: Request, exc: RateLimitExceeded) -> JSONResponse:
    # DECOY: a third-party exception, but only its status code is sent.
    return JSONResponse({"hata": "Çok fazla istek.", "kod": f"http_{exc.status_code}"}, status_code=429)


@app.get("/notes/{note_id}", response_model=dict)
async def get_note(note_id: int, user: CurrentUser) -> dict:
    # DECOY: authenticated through the CurrentUser alias.
    return {"id": note_id, "owner": user}


@korumali.get("/kayitlar/{kayit_id}", response_model=dict)
async def kayit_getir(kayit_id: int) -> dict:
    # DECOY: authenticated by the router-level Turkish dependency.
    return {"id": kayit_id}


@app.get("/public/{doc_id}", response_model=dict)
async def public_doc(doc_id: int) -> dict:
    # REAL: no auth at all on an /{id} route.
    return {"id": doc_id}


@app.put("/tutar", response_model=dict)
async def tutar_guncelle(tutar: int, user: CurrentUser) -> dict:
    try:
        return hesapla(tutar)
    except TutarHatasi as e:
        # DECOY: str() of a project-defined domain error is its user message.
        raise HTTPException(status_code=422, detail=str(e)) from None


@app.put("/import", response_model=dict)
async def import_rows(user: CurrentUser) -> dict:
    try:
        return hesapla(1)
    except Exception as e:
        # REAL: an arbitrary exception (DB driver text, hostnames) goes to the client.
        raise HTTPException(status_code=500, detail=str(e)) from None


async def fetch_keys() -> dict:
    # DECOY: httpx clients default to a 5 second timeout.
    async with httpx.AsyncClient() as client:
        return (await client.get("https://example.com/keys")).json()


def fetch_rates() -> dict:
    # REAL: requests waits forever without timeout=.
    return requests.get("https://example.com/rates").json()



odeme_router = APIRouter(prefix="/payments", dependencies=[Depends(aktif_kullanici)])


async def _bg_audit(arg: object) -> None:
    _ = arg


# REAL: router prefix makes this POST /payments/ (critical payment route without idempotency),
# and `db: DB` is an Annotated[AsyncSession, Depends(get_db)] alias passed into BackgroundTasks.
@odeme_router.post("/", response_model=dict)
async def create_charge(bg: BackgroundTasks, db: DB) -> dict:
    bg.add_task(_bg_audit, db)
    return {"ok": True}


# DECOY: passing primitive user string (not DB session) to BackgroundTasks on a non-critical route.
@korumali.post("/ping", response_model=dict)
async def safe_bg_ping(bg: BackgroundTasks, user: CurrentUser, db: DB) -> dict:
    _ = db
    bg.add_task(_bg_audit, user)
    return {"ok": True}

app.include_router(korumali)
app.include_router(odeme_router)


# DECOY: health probes on a prefixed router are still /healthz and /readyz.
saglik = APIRouter(prefix="/api/v1")


@saglik.get("/healthz", response_model=dict)
async def healthz() -> dict:
    return {"ok": True}


@saglik.get("/readyz", response_model=dict)
async def readyz(db: DB) -> dict:
    await db.execute("SELECT 1")
    return {"ok": True}


app.include_router(saglik)
