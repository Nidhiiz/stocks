"""
nse_equity_master.py — Router
===============================
Exposes manual trigger + stats endpoints for the NSE Equity Master table
(the authoritative SYMBOL / NAME OF COMPANY / ISIN / SERIES list used to
resolve symbols the 5paisa ScripMaster is missing).

Endpoints:
  POST /api/v1/nse-equity-master/download   — download NSE CSV, upsert into DB
  GET  /api/v1/nse-equity-master/stats      — row counts, populated flag, last update
"""

from fastapi import APIRouter
from backend.services.nse_equity_master_service import (
    download_and_upsert_nse_equity_master,
    get_stats,
    is_populated,
)
import asyncio
import logging

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/nse-equity-master", tags=["NSE Equity Master"])


@router.post("/download")
async def download_nse_equity_master():
    """Download NSE's official equity list and upsert into nse_equity_master."""
    try:
        result = await asyncio.to_thread(download_and_upsert_nse_equity_master)
        if result.get("error"):
            return {"status": "error", "message": result["error"], **result}
        return {
            "status": "success",
            "message": f"NSE equity master refreshed — {result.get('inserted', 0)} rows upserted",
            **result,
        }
    except Exception as e:
        logger.error(f"[NseEquityMaster] download failed: {e}", exc_info=True)
        return {"status": "error", "message": str(e)}


@router.get("/stats")
async def nse_equity_master_stats():
    """Row counts and populated status for the nse_equity_master table."""
    try:
        stats = await asyncio.to_thread(get_stats)
        stats["populated"] = await asyncio.to_thread(is_populated)
        return stats
    except Exception as e:
        logger.error(f"[NseEquityMaster] stats failed: {e}", exc_info=True)
        return {"status": "error", "message": str(e)}


@router.get("/symbols")
async def nse_equity_master_symbols():
    """Get all symbols and ISINs for dropdowns."""
    from backend.database import SessionLocal
    from sqlalchemy import text
    db = SessionLocal()
    try:
        rows = db.execute(
            text("SELECT symbol, company_name, isin FROM nse_equity_master ORDER BY symbol")
        ).fetchall()
        return [{"symbol": r.symbol, "company_name": r.company_name, "isin": r.isin} for r in rows]
    except Exception as e:
        logger.error(f"[NseEquityMaster] get symbols failed: {e}", exc_info=True)
        return []
    finally:
        db.close()