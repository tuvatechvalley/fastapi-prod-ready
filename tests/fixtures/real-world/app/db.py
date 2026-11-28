from __future__ import annotations

from sqlalchemy.ext.asyncio import create_async_engine

# DECOY (P2.2): engine kwargs passed via **_kwargs dict unpacking must NOT trigger missing pool_pre_ping / statement_timeout!
_kwargs = {
    "pool_pre_ping": True,
    "pool_size": 10,
    "max_overflow": 10,
    "connect_args": {"server_settings": {"statement_timeout": "30000"}},
}
engine = create_async_engine("postgresql+asyncpg://app:change-me@localhost:5432/appdb", **_kwargs)
