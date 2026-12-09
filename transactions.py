from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from sqlalchemy import text
from backend.database import SessionLocal
from backend.dependencies.auth import get_current_account, get_portfolio_user
from backend.models import User
from backend.services.fifo_calculator import enrich_transactions_with_fifo
import asyncio
from pydantic import BaseModel
from typing import List, Optional

router = APIRouter(tags=["Transactions"])

class TxnUpdateItem(BaseModel):
    id: int
    trade_date: Optional[str] = None
    price: Optional[float] = None
    remarks: Optional[str] = None

class BatchUpdateTxnRequest(BaseModel):
    updates: List[TxnUpdateItem]


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

@router.get("/transactions/{user_id}")
async def get_transactions(user_id: int,
                     db: Session = Depends(get_db),
                     _: User = Depends(get_portfolio_user)):
    """Get all transactions (backward compatible - returns all)"""
    def _fetch():
        rows = db.execute(
            text("SELECT * FROM transactions WHERE user_id=:uid ORDER BY trade_date ASC, id ASC"),
            {"uid": user_id}
        ).fetchall()
        dicts = [dict(row._mapping) for row in rows]
        enriched = enrich_transactions_with_fifo(dicts)
        return sorted(enriched, key=lambda x: x.get('trade_date', ''), reverse=True)

    return await asyncio.to_thread(_fetch)


@router.get("/transactions/{user_id}/fy/{fy_end_date}")
async def get_transactions_by_fy(user_id: int, 
                                fy_end_date: str,
                                db: Session = Depends(get_db),
                                _: User = Depends(get_portfolio_user)):
    """
    Get transactions for a specific financial year.
    fy_end_date should be in format 'YYYY-MM-DD' (e.g., '2025-03-31')
    """
    def _fetch():
        rows = db.execute(
            text("""
                SELECT * FROM transactions 
                WHERE user_id=:uid AND trade_date <= :fy_end 
                ORDER BY trade_date ASC, id ASC
            """),
            {"uid": user_id, "fy_end": fy_end_date}
        ).fetchall()
        dicts = [dict(row._mapping) for row in rows]
        enriched = enrich_transactions_with_fifo(dicts)
        return sorted(enriched, key=lambda x: x.get('trade_date', ''), reverse=True)

    return await asyncio.to_thread(_fetch)


@router.get("/transactions/{user_id}/fy-range/{fy_start}/{fy_end}")
async def get_transactions_by_fy_range(user_id: int, 
                                      fy_start: str, 
                                      fy_end: str,
                                      db: Session = Depends(get_db),
                                      _: User = Depends(get_portfolio_user)):
    """
    Get transactions within a financial year range.
    fy_start: format 'YYYY-MM-DD' (e.g., '2024-04-01')
    fy_end: format 'YYYY-MM-DD' (e.g., '2025-03-31')
    """
    def _fetch():
        rows = db.execute(
            text("""
                SELECT * FROM transactions 
                WHERE user_id=:uid 
                  AND trade_date >= :fy_start 
                  AND trade_date <= :fy_end 
                ORDER BY trade_date ASC, id ASC
            """),
            {"uid": user_id, "fy_start": fy_start, "fy_end": fy_end}
        ).fetchall()
        dicts = [dict(row._mapping) for row in rows]
        enriched = enrich_transactions_with_fifo(dicts)
        return sorted(enriched, key=lambda x: x.get('trade_date', ''), reverse=True)

    return await asyncio.to_thread(_fetch)


@router.get("/transactions/{user_id}/segment/{segment}")
async def get_transactions_by_segment(user_id: int,
                                    segment: str,
                                    db: Session = Depends(get_db),
                                    _: User = Depends(get_portfolio_user)):
    """Get transactions filtered by segment (e.g., 'EQ', 'FNO')"""
    def _fetch():
        rows = db.execute(
            text("""
                SELECT * FROM transactions 
                WHERE user_id=:uid AND segment=:seg 
                ORDER BY trade_date ASC, id ASC
            """),
            {"uid": user_id, "seg": segment}
        ).fetchall()
        dicts = [dict(row._mapping) for row in rows]
        if segment == 'EQ':
            enriched = enrich_transactions_with_fifo(dicts)
            return sorted(enriched, key=lambda x: x.get('trade_date', ''), reverse=True)
        return sorted(dicts, key=lambda x: x.get('trade_date', ''), reverse=True)

    return await asyncio.to_thread(_fetch)


@router.get("/transactions/{user_id}/segment/{segment}/fy/{fy_end_date}")
async def get_transactions_by_segment_fy(user_id: int,
                                        segment: str,
                                        fy_end_date: str,
                                        db: Session = Depends(get_db),
                                        _: User = Depends(get_portfolio_user)):
    """Get transactions filtered by segment and FY end date"""
    def _fetch():
        rows = db.execute(
            text("""
                SELECT * FROM transactions 
                WHERE user_id=:uid 
                  AND segment=:seg 
                  AND trade_date <= :fy_end 
                ORDER BY trade_date ASC, id ASC
            """),
            {"uid": user_id, "seg": segment, "fy_end": fy_end_date}
        ).fetchall()
        dicts = [dict(row._mapping) for row in rows]
        if segment == 'EQ':
            enriched = enrich_transactions_with_fifo(dicts)
            return sorted(enriched, key=lambda x: x.get('trade_date', ''), reverse=True)
        return sorted(dicts, key=lambda x: x.get('trade_date', ''), reverse=True)

    return await asyncio.to_thread(_fetch)


@router.post("/transactions/{user_id}/batch-update")
@router.put("/transactions/{user_id}/batch-update")
async def batch_update_transactions(
    user_id: int,
    req: BatchUpdateTxnRequest,
    db: Session = Depends(get_db),
    _: User = Depends(get_portfolio_user),
):
    """Batch update trade_date, price, and remarks for equity transactions."""
    def _do():
        updated_count = 0
        needs_recalc = False
        try:
            for item in req.updates:
                curr = db.execute(
                    text("SELECT trade_date, price, remarks FROM transactions WHERE id=:id AND user_id=:uid"),
                    {"id": item.id, "uid": user_id}
                ).fetchone()
                if not curr:
                    continue

                curr_date = str(curr.trade_date) if curr.trade_date else ""
                curr_price = float(curr.price) if curr.price is not None else 0.0
                curr_remarks = curr.remarks or ""

                new_date = str(item.trade_date).strip() if item.trade_date is not None else curr_date
                new_price = float(item.price) if item.price is not None else curr_price
                new_remarks = str(item.remarks) if item.remarks is not None else curr_remarks

                if new_date != curr_date or abs(new_price - curr_price) > 1e-6 or new_remarks != curr_remarks:
                    if new_date != curr_date or abs(new_price - curr_price) > 1e-6:
                        needs_recalc = True
                    db.execute(
                        text("UPDATE transactions SET trade_date=:td, price=:pr, remarks=:rem WHERE id=:id AND user_id=:uid"),
                        {"td": new_date, "pr": new_price, "rem": new_remarks, "id": item.id, "uid": user_id}
                    )
                    updated_count += 1

            db.commit()

            if needs_recalc:
                from backend.services.engine import recalculate_derived
                recalculate_derived(user_id, db)

            return {"status": "success", "updated_count": updated_count, "recalculated": needs_recalc}
        except Exception as e:
            db.rollback()
            return {"status": "error", "message": str(e)}

    return await asyncio.to_thread(_do)