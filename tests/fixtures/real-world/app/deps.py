from __future__ import annotations

from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession


def require_editor() -> str:
    return "editor-1"


async def get_db() -> AsyncSession:
    raise NotImplementedError


Editor = Annotated[str, Depends(require_editor)]
DB = Annotated[AsyncSession, Depends(get_db)]
