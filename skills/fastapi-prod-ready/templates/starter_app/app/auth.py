from __future__ import annotations

from dataclasses import dataclass
from fastapi import Header, HTTPException, status


@dataclass(frozen=True)
class CurrentUser:
    id: int


async def get_current_user(x_user_id: str | None = Header(default=None)) -> CurrentUser:
    """Replace with real JWT/OAuth2 verification before deploying."""
    if not x_user_id or not x_user_id.isdigit():
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    return CurrentUser(id=int(x_user_id))
