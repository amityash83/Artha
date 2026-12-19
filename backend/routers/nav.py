"""Opt-in Mutual Fund NAV refresh route (logic lives in backend/nav_refresh.py)."""
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.db import get_db_connection
from backend.nav_refresh import NavRefreshError, refresh_mutual_fund_navs

router = APIRouter()


class NavRefreshRequest(BaseModel):
    asset_id: Optional[int] = None


@router.post("/api/assets/refresh-navs")
def refresh_navs(req: NavRefreshRequest = NavRefreshRequest()):
    conn = get_db_connection()
    try:
        return refresh_mutual_fund_navs(conn, asset_id=req.asset_id)
    except NavRefreshError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    finally:
        conn.close()
