# Agent Instructions

This FastAPI + PostgreSQL + SQLAlchemy 2.0 (async) + Alembic backend follows `fastapi-prod-ready` standards:

- Never run blocking sync calls (`requests`, `time.sleep`, sync DB/crypto) inside `async def`.
- Protect balance/stock/booking mutations with `.with_for_update()`, atomic `UPDATE ... WHERE`, or DB constraints + `IntegrityError`.
- Keep `expire_on_commit=False`, `lazy="raise"`, explicit `selectinload`/`joinedload`, indexed Foreign Keys, and no external HTTP calls inside DB transactions.
- Never pass `Depends(get_db)` into `BackgroundTasks`.
- Require `response_model`, auth + ownership filtering on `/{id}` routes, explicit HTTP timeouts, safe error handlers, and zero-downtime Alembic migrations (`postgresql_concurrently=True`, `lock_timeout`, reversible `downgrade()`).
- Before finishing any change, run `python tools/fastapi_prod_ready/verify.py .`.
