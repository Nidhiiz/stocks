"""
ledger.py  — FastAPI router
Updated: added broker Form param, /ledger/periods endpoint,
and background-thread processing so uploads don't block other users.
"""

from fastapi import APIRouter, File, UploadFile, Form, Depends, BackgroundTasks
from sqlalchemy.orm import Session
from typing import Optional
from backend.database import SessionLocal
from backend.services.ledger_service import (
    process_ledger_file,
    get_ledger_entries,
    get_ledger_periods,
)
import asyncio

router = APIRouter(tags=["Ledger"])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@router.post("/ledger/upload")
async def upload_ledger(
    file: UploadFile = File(...),
    user_id: int = Form(...),
    broker: str = Form("auto"),  # ← "5paisa" | "IIFL" | "Zerodha" | "auto"
    db: Session = Depends(get_db),
):
    """
    Upload a broker ledger file.
    Pass broker='auto' to let the service detect from filename,
    or explicitly pass broker='IIFL' / '5paisa' / 'Zerodha'.
    Runs in a background thread so other users aren't blocked.
    """
    file_bytes = await file.read()
    from io import BytesIO

    buf = BytesIO(file_bytes)

    result = await asyncio.to_thread(
        process_ledger_file, buf, user_id, file.filename, broker
    )
    return result


@router.get("/ledger/{user_id}")
def get_entries(user_id: int, from_date: Optional[str] = None, to_date: Optional[str] = None, broker: Optional[str] = None):
    try:
        entries = get_ledger_entries(user_id, from_date, to_date, broker)
        return entries
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/ledger/reconciliation/{user_id}")
def get_ledger_reconciliation_endpoint(
    user_id: int,
    broker: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
):
    try:
        from backend.services.ledger_service import get_ledger_reconciliation
        res = get_ledger_reconciliation(user_id, broker, from_date, to_date)
        return res
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/ledger/brokers/{user_id}")
def get_brokers_endpoint(user_id: int):
    from backend.services.ledger_service import get_user_brokers
    try:
        return get_user_brokers(user_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/ledger/periods/{user_id}")
def get_periods(user_id: int, db: Session = Depends(get_db)):
    """Return per-upload period summaries (opening/closing balance per file)."""
    return get_ledger_periods(user_id)


from pydantic import BaseModel

class ReasonUpdateRequest(BaseModel):
    reason: str

@router.post("/ledger/{entry_id}/reason")
def update_reason(entry_id: int, req: ReasonUpdateRequest, db: Session = Depends(get_db)):
    from backend.services.ledger_service import update_ledger_reason
    success = update_ledger_reason(entry_id, req.reason, db)
    if success:
        return {"status": "success"}
    return {"status": "error", "message": "Failed to update reason"}


@router.post("/ledger/reprocess/{user_id}")
async def reprocess_reasons(user_id: int, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    from backend.services.ledger_service import reprocess_ledger_reasons

    # Run in background to avoid blocking
    background_tasks.add_task(reprocess_ledger_reasons, user_id, db)
    return {"status": "processing", "message": "Reprocessing started in background"}



class BucketUpdateRequest(BaseModel):
    bucket: str

@router.post("/ledger/{entry_id}/bucket")
def update_bucket(entry_id: int, req: BucketUpdateRequest):
    """Update the account_bucket for a single ledger entry (user override)."""
    from backend.services.ledger_service import update_ledger_bucket
    success = update_ledger_bucket(entry_id, req.bucket)
    if success:
        return {"status": "success"}
    return {"status": "error", "message": "Failed to update bucket"}



@router.get("/ledger/intent-report/{user_id}")
def get_monthly_intent_report(user_id: int, month: str = None, db: Session = Depends(get_db)):
    """
    Generate a Monthly Intent Report.
    month format: 'YYYY-MM'
    """
    if not month:
        from datetime import datetime
        month = datetime.now().strftime("%Y-%m")
        
    start_date = f"{month}-01"
    # Hack to get end of month
    import calendar
    year, m = map(int, month.split('-'))
    end_date = f"{month}-{calendar.monthrange(year, m)[1]}"
    
    from sqlalchemy import text
    from backend.utils.trade_reason import _smart_note, get_pre_holdings_for_date, get_fno_pnl_map_for_date, _build_canon_map
    from collections import defaultdict
    import re
    
    # Fetch all buys in this month
    rows = db.execute(
        text("""
            SELECT symbol, trade_type, quantity, price, trade_date
            FROM transactions
            WHERE user_id = :uid
              AND segment = 'EQ'
              AND trade_type = 'BUY'
              AND trade_date >= :sd
              AND trade_date <= :ed
        """),
        {"uid": user_id, "sd": start_date, "ed": end_date}
    ).fetchall()
    
    if not rows:
        return {"total_buy_value": 0, "breakdown": {}}
        
    canon_map = _build_canon_map(db)
    
    # To be perfectly accurate, we should get pre_holdings and fno_pnl right before each trade, 
    # but for a monthly summary, getting it at the start of the month is a good enough approximation 
    # and much faster than querying per trade.
    pre_holdings = get_pre_holdings_for_date(user_id, end_date, db)
    fno_pnl_map = get_fno_pnl_map_for_date(user_id, end_date, db)
    
    total_buy_value = 0
    breakdown = defaultdict(float)
    
    # Group by symbol to evaluate intent per stock
    grouped_buys = defaultdict(list)
    for r in rows:
        can = canon_map.get(r.symbol.strip().upper(), r.symbol.strip().upper())
        grouped_buys[can].append(r)
        
    for can, trades in grouped_buys.items():
        qty = sum(float(t.quantity) for t in trades)
        val = sum(float(t.quantity) * float(t.price) for t in trades)
        dates = [str(t.trade_date) for t in trades]
        
        note = _smart_note(can, qty, dates, pre_holdings, fno_pnl_map, db)
        clean_note = re.sub(r'^[🔴🔵⚪]\s*', '', note).split('—')[0].strip()
        
        total_buy_value += val
        breakdown[clean_note] += val
        
    # Sort breakdown by value descending
    sorted_breakdown = dict(sorted(breakdown.items(), key=lambda item: item[1], reverse=True))
    
    return {
        "month": month,
        "total_buy_value": round(total_buy_value, 4),
        "breakdown": {k: round(v, 4) for k, v in sorted_breakdown.items()}
    }


