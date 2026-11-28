# DECOY: the documented PgBouncer setup. NullPool needs no pool_pre_ping;
# command_timeout is the timeout PgBouncer accepts.
from uuid import uuid4
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
engine = create_async_engine("postgresql+asyncpg://h/db", poolclass=NullPool, connect_args={"statement_cache_size": 0, "prepared_statement_cache_size": 0, "prepared_statement_name_func": lambda: f"__asyncpg_{uuid4()}__", "command_timeout": 30})
