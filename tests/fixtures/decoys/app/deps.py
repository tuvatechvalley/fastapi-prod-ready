from typing import Annotated

from fastapi import Depends


def get_current_user() -> str:
    return "user-1"


def aktif_kullanici() -> str:
    return "kullanici-1"


# Auth carried by a type alias, used in another module as `user: CurrentUser`.
CurrentUser = Annotated[str, Depends(get_current_user)]

from sqlalchemy.ext.asyncio import AsyncSession

async def get_db() -> AsyncSession:
    raise NotImplementedError

# DB session carried by an Annotated alias whose name does not end with 'Session'.
DB = Annotated[AsyncSession, Depends(get_db)]
