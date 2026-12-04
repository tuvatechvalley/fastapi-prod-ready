# API Security & Live Operations

## 1. Explicit `response_model` on every data endpoint

Returning a SQLAlchemy ORM instance without `response_model` (or a Pydantic output return annotation `-> UserOut`) risks serializing `hashed_password`, internal flags, or billing metadata.

```python
@router.get("/me", response_model=UserOut)
async def read_me(current_user: User = Depends(get_current_user)) -> User:
    return current_user
```

## 2. Prevent IDOR on `/{id}` endpoints

Every `GET`, `PUT`, `PATCH`, and `DELETE` route accepting an object ID (`/{item_id}`, `/{order_id}`, etc.) must:
1. Require authentication (`Depends(get_current_user)` or router-level auth dependency).
2. Enforce ownership or tenant scope **in the query** (or explicit RBAC policy):

```python
stmt = select(Order).where(Order.id == order_id, Order.owner_id == current_user.id)
order = await db.scalar(stmt)
if order is None:
    raise HTTPException(status_code=404, detail="Order not found")
```

Returning `404` instead of `403` prevents object-ID enumeration.

## 3. Safe CORS configuration

Never combine `allow_origins=["*"]` with `allow_credentials=True` (whether in `app.add_middleware(CORSMiddleware, ...)`, `Middleware(CORSMiddleware, ...)`, or direct `CORSMiddleware(app, ...)`). Browsers reject this combination per the Fetch spec, silently breaking authentication in production even when local `curl` tests pass. Load an explicit allowlist from environment settings (`CORS_ORIGINS=https://app.example.com`).

## 4. Safe exception handling (no `str(e)` or tracebacks to clients)

Register global exception handlers that log full details server-side with a request/correlation ID and return a generic client-safe payload:

```python
@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    request_id = getattr(request.state, "request_id", "unknown")
    logger.exception("Unhandled error request_id=%s path=%s", request_id, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "request_id": request_id},
    )
```

## 5. Explicit timeouts on all outbound HTTP calls

Unbounded `httpx` / `requests` calls hang worker slots indefinitely when an upstream stalls:

```python
async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=2.0)) as client:
    resp = await client.get(url)
```

Never pass `verify=False`.

## 6. Structured logging, secret redaction & `.env` hygiene

- Replace raw `print()` with `logging.getLogger(__name__)`.
- Never log passwords, JWTs, `Authorization` headers, API keys, or PII (`ssn`, `tc_no`, credit card numbers).
- Never commit `.env`, `*.pem`, or `*.key` files. Keep only `.env.example` with placeholder values and validate required environment variables at startup via `pydantic-settings`.

## 7. Container & orchestrator readiness (`/healthz` vs `/readyz`)

- **Non-root `Dockerfile`:** create an unprivileged user and switch via `USER appuser` before `CMD`.
- **Liveness (`/healthz`):** returns `200 {"status": "ok"}` with **zero DB/external calls** so a transient database blip does not trigger a restart loop across all pods.
- **Readiness (`/readyz`):** executes `await db.execute(text("SELECT 1"))` and returns `503` on failure so load balancers stop routing traffic until PostgreSQL recovers.
- **Graceful shutdown:** dispose the async SQLAlchemy engine in FastAPI's `lifespan` context manager (`await engine.dispose()`).
