"""
ipo_router.py
=============
FastAPI router for querying, adding, and syncing IPO master records.
"""

from fastapi import APIRouter, Depends, Query, Body, HTTPException
from typing import Optional, Dict, Any
import asyncio
import logging
from backend.services.ipo_service import (
    search_ipos,
    get_ipo_count,
    upsert_single_ipo,
    fetch_and_upsert_ipo_master,
    fetch_current_and_upcoming_ipos,
    fetch_ipo_bid_details,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ipo", tags=["IPO Master"])


@router.get("/current")
async def get_current_and_upcoming_ipos(refresh: bool = Query(False, description="Force refresh from live exchange")):
    """
    Fetch live current and upcoming IPO issues directly from exchange feed.
    """
    try:
        items = await asyncio.to_thread(fetch_current_and_upcoming_ipos, force_refresh=refresh)
        return {
            "status": "success",
            "count": len(items),
            "ipos": items,
        }
    except Exception as e:
        logger.error(f"[IpoRouter] get_current_and_upcoming_ipos failed: {e}", exc_info=True)
        return {"status": "error", "message": str(e), "count": 0, "ipos": []}


@router.get("/detail/{symbol}")
async def get_ipo_detail(symbol: str):
    """
    Fetch detailed bidding breakdown (QIB, NII, RII) for a specific IPO.
    """
    try:
        details = await asyncio.to_thread(fetch_ipo_bid_details, symbol=symbol)
        return {
            "status": "success",
            "symbol": symbol.upper(),
            "data": details,
        }
    except Exception as e:
        logger.error(f"[IpoRouter] get_ipo_detail failed: {e}", exc_info=True)
        return {"status": "error", "message": str(e), "data": {}}


@router.get("/list")
async def list_ipos(
    q: Optional[str] = Query(None, description="Search query by symbol, company name, or ISIN"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """
    Search and retrieve IPO listings from ipo_master table.
    """
    try:
        query_str = (q or "").strip()
        items = await asyncio.to_thread(search_ipos, query=query_str, limit=limit, offset=offset)
        total = await asyncio.to_thread(get_ipo_count, query=query_str)
        return {
            "status": "success",
            "total": total,
            "count": len(items),
            "ipos": items,
        }
    except Exception as e:
        logger.error(f"[IpoRouter] list failed: {e}", exc_info=True)
        return {"status": "error", "message": str(e), "total": 0, "ipos": []}


@router.post("/upsert")
async def upsert_ipo(payload: Dict[str, Any] = Body(...)):
    """
    Manually insert or update an individual IPO listing in ipo_master.
    """
    try:
        res = await asyncio.to_thread(upsert_single_ipo, payload)
        if res.get("status") == "error":
            raise HTTPException(status_code=400, detail=res.get("message", "Upsert failed"))
        return res
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[IpoRouter] upsert failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/sync")
async def sync_ipos():
    """
    Trigger download of recent NSE IPOs and seeding of 10-year historical IPO list.
    """
    try:
        res = await asyncio.to_thread(fetch_and_upsert_ipo_master)
        return res
    except Exception as e:
        logger.error(f"[IpoRouter] sync failed: {e}", exc_info=True)
        return {"status": "error", "error": str(e)}
