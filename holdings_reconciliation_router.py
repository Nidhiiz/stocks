"""
Holdings Reconciliation Router
================================
Endpoints for uploading broker holdings and reconciling with transaction-derived holdings.

Endpoints:
  POST /holdings/reconcile/upload — upload broker holdings file
  GET /holdings/reconcile/diff/{user_id} — get reconciliation diff
  POST /holdings/reconcile/apply — apply user-confirmed corrections
"""
from fastapi import APIRouter, File, UploadFile, Depends, HTTPException, Form, Body
from sqlalchemy.orm import Session
from sqlalchemy import text
from backend.database import SessionLocal
from backend.services.holdings_reconciliation import compare_holdings, apply_corrections, save_symbol_mapping
from backend.services.task_status import start_task, finish_task
from io import BytesIO
import asyncio
import logging

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Holdings Reconciliation"])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def detect_holdings_broker(filename: str) -> str | None:
    """Detect broker from holdings filename."""
    fn = filename.lower()
    if "zerodha" in fn or "holdings" in fn:
        return "Zerodha"
    if "iifl" in fn or "portfolio" in fn:
        return "IIFL"
    if "5paisa" in fn or "paisa" in fn:
        return "5paisa"
    return None


@router.post("/holdings/reconcile/upload")
async def upload_holdings(
    file: UploadFile = File(...),
    user_id: int = Form(...),
    broker: str = Form(...),          # 👈 NEW required field
    db: Session = Depends(get_db),
):
    """
    Upload a broker holdings statement (CSV/Excel).
    Auto-detects broker from filename.
    Returns reconciliation diff (matched, extra, missing).
    """
    if not start_task(user_id, "holdings_reconcile", f"Uploading {file.filename}..."):
        return {
            "status": "busy",
            "message": "A holdings reconciliation is already in progress for this user.",
        }

    try:
        file_bytes = await file.read()
        if broker not in ("Zerodha", "IIFL", "5paisa"):
            raise HTTPException(status_code=400, )

        # Select parser based on broker
        if broker == "Zerodha":
            from backend.parsers.zerodha_holdings import parse
        elif broker == "IIFL":
            from backend.parsers.iifl_holdings import parse
        elif broker == "5paisa":
            from backend.parsers.fivepaisa_holdings import parse
        else:
            finish_task(user_id, "holdings_reconcile")
            raise HTTPException(
                status_code=400,
                detail=f"Unknown broker: {broker}. Supported: Zerodha, IIFL, 5paisa."
            )

        # Parse the file
        buf = BytesIO(file_bytes)
        buf.name = file.filename
        broker_holdings = await asyncio.to_thread(parse, buf, broker)

        from backend.services.provisional_lots_service import store_holding_snapshot
        snap = await asyncio.to_thread(store_holding_snapshot, user_id, broker, file_bytes, file.filename, broker_holdings)

        # Extract statement as_of_date from parsed broker holdings
        as_of_date = next((h.get("as_of_date") for h in broker_holdings if h.get("as_of_date")), None)

        # Compare with transaction-derived holdings up to as_of_date
        diff = await asyncio.to_thread(compare_holdings, user_id, broker_holdings, as_of_date)

        finish_task(user_id, "holdings_reconcile")
        return {
            "status": "success",
            "broker_detected": broker,
            "file_name": file.filename,
            "as_of_date": as_of_date,
            "snapshot": snap,
            "date_check": diff.get("date_check"),
            "diff": diff,
        }

    except Exception as e:
        logger.error(f"Holdings upload failed for user {user_id}: {e}", exc_info=True)
        finish_task(user_id, "holdings_reconcile", error=str(e))
        raise HTTPException(status_code=400, detail=f"Upload failed: {e}")


@router.get("/holdings/reconcile/diff/{user_id}")
async def get_reconciliation_diff(user_id: int, db: Session = Depends(get_db)):
    """
    Return the last reconciliation diff (if any cached in session).
    This is a read-only endpoint; use the upload endpoint to run a fresh comparison.
    """
    # For now, return empty — the upload endpoint provides the diff directly.
    # In a real app, you'd cache the diff in a DB table or Redis.
    return {"status": "no_diff_cached", "message": "Upload a holdings file to generate a diff."}


@router.post("/holdings/reconcile/apply")
async def apply_reconciliation_corrections(
    user_id: int = Form(...),
    corrections: str = Form(...),  # JSON string from frontend
    db: Session = Depends(get_db),
):
    """
    Apply user-confirmed corrections from reconciliation UI.

    corrections (JSON): [
        {
            "symbol": "TCS",
            "isin": "INE467B01014",
            "quantity": 10,
            "source": "IPO|BONUS|SPLIT|MERGER|DEMERGER|TRANSFER|MANUAL_BUY|SELL|IGNORE",
            "price": 2000 (optional)
        },
        ...
    ]
    """
    import json

    if not start_task(user_id, "apply_reconciliation", "Applying corrections..."):
        return {
            "status": "busy",
            "message": "A reconciliation correction is already in progress.",
        }

    try:
        # Parse corrections JSON
        try:
            corr_list = json.loads(corrections) if isinstance(corrections, str) else corrections
        except json.JSONDecodeError:
            finish_task(user_id, "apply_reconciliation")
            raise HTTPException(status_code=400, detail="Invalid corrections JSON")

        # Apply corrections
        result = await asyncio.to_thread(apply_corrections, user_id, corr_list)

        finish_task(user_id, "apply_reconciliation")
        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Apply corrections failed for user {user_id}: {e}", exc_info=True)
        finish_task(user_id, "apply_reconciliation", error=str(e))
        raise HTTPException(status_code=500, detail=f"Apply failed: {e}")

@router.post("/holdings/map_symbol")
async def map_symbol(
    user_id: int = Form(...),
    broker: str = Form(...),
    broker_symbol: str = Form(...),
    canonical_symbol: str = Form(...),
    isin: str = Form(None),
    db: Session = Depends(get_db),
):
    """
    Instantly saves a symbol mapping from a broker's custom text to our canonical ticker.
    """
    result = await asyncio.to_thread(
        save_symbol_mapping, user_id, broker, broker_symbol, canonical_symbol, isin
    )
    if result.get("status") == "error":
        raise HTTPException(status_code=400, detail=result.get("message"))
    return result


@router.get("/holdings/canonical-symbols")
def get_all_canonical_symbols(db: Session = Depends(get_db)):
    """
    Returns a list of all distinct canonical symbols for the UI dropdown.
    """
    try:
        sym_set = set()
        # 1. From stock_master_mapping
        rows1 = db.execute(text("SELECT DISTINCT canonical_symbol FROM stock_master_mapping WHERE canonical_symbol IS NOT NULL AND canonical_symbol != ''")).fetchall()
        for r in rows1:
            if r[0]: sym_set.add(str(r[0]).strip().upper())
            
        # 2. From transactions
        rows2 = db.execute(text("SELECT DISTINCT symbol FROM transactions WHERE symbol IS NOT NULL AND symbol != ''")).fetchall()
        for r in rows2:
            if r[0]: sym_set.add(str(r[0]).strip().upper())

        # 3. From nse_equity_master
        try:
            rows3 = db.execute(text("SELECT DISTINCT symbol FROM nse_equity_master WHERE symbol IS NOT NULL AND symbol != '' LIMIT 1000")).fetchall()
            for r in rows3:
                if r[0]: sym_set.add(str(r[0]).strip().upper())
        except Exception:
            pass

        symbols = sorted(list(sym_set))
        return {"symbols": symbols}
    except Exception as e:
        logger.error(f"Failed to fetch canonical symbols: {e}")
        raise HTTPException(status_code=500, detail=str(e))
