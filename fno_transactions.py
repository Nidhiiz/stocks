from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session
from backend.database import SessionLocal
import asyncio
from pydantic import BaseModel
from typing import List, Optional
import logging

logger = logging.getLogger(__name__)

router = APIRouter(tags=["F&O Transactions"])

class FnoTxnUpdateItem(BaseModel):
    id: int
    trade_date: Optional[str] = None
    remarks: Optional[str] = None

class BatchUpdateFnoTxnRequest(BaseModel):
    updates: List[FnoTxnUpdateItem]

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

@router.get("/fno/transactions/{user_id}")
async def get_fno_transactions(user_id: int, db: Session = Depends(get_db)):
    def _fetch():
        rows = db.execute(
            text("SELECT * FROM fno_transactions WHERE user_id = :uid ORDER BY trade_date DESC, id DESC"),
            {"uid": user_id}
        ).fetchall()
        return [dict(row._mapping) for row in rows]

    return await asyncio.to_thread(_fetch)


@router.post("/fno/transactions/{user_id}/batch-update")
@router.put("/fno/transactions/{user_id}/batch-update")
async def batch_update_fno_transactions(
    user_id: int,
    req: BatchUpdateFnoTxnRequest,
    db: Session = Depends(get_db)
):
    """Batch update trade_date and remarks for F&O transactions."""
    def _do():
        updated_count = 0
        date_changed = False
        try:
            for item in req.updates:
                curr = db.execute(
                    text("SELECT trade_date, remarks FROM fno_transactions WHERE id=:id AND user_id=:uid"),
                    {"id": item.id, "uid": user_id}
                ).fetchone()
                if not curr:
                    continue

                curr_date = str(curr.trade_date) if curr.trade_date else ""
                curr_remarks = curr.remarks or ""

                new_date = str(item.trade_date).strip() if item.trade_date is not None else curr_date
                new_remarks = str(item.remarks) if item.remarks is not None else curr_remarks

                if new_date != curr_date or new_remarks != curr_remarks:
                    if new_date != curr_date:
                        date_changed = True
                    db.execute(
                        text("UPDATE fno_transactions SET trade_date=:td, remarks=:rem WHERE id=:id AND user_id=:uid"),
                        {"td": new_date, "rem": new_remarks, "id": item.id, "uid": user_id}
                    )
                    updated_count += 1

            db.commit()

            if date_changed:
                try:
                    from backend.services.fno_dividend_adjustment_service import rebuild_fno_pnl_with_synthetic
                    rebuild_fno_pnl_with_synthetic(user_id, db)
                except Exception as rb_err:
                    logger.error(f"[FNO Update] rebuild_fno_pnl_with_synthetic failed: {rb_err}", exc_info=True)
                    try:
                        from backend.services.fno_engine import rebuild_fno_pnl
                        rebuild_fno_pnl(user_id, db)
                    except Exception as fallback_err:
                        logger.error(f"[FNO Update] fallback rebuild_fno_pnl failed: {fallback_err}", exc_info=True)

            return {"status": "success", "updated_count": updated_count, "recalculated": date_changed}
        except Exception as e:
            db.rollback()
            return {"status": "error", "message": str(e)}

    return await asyncio.to_thread(_do)