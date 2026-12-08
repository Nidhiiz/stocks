from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from sqlalchemy import text
from backend.database import SessionLocal
import asyncio

router = APIRouter(tags=["F&O P&L"])

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

@router.get("/fno/pnl/{user_id}")
async def get_fno_pnl(user_id: int, start_date: str = Query(None), end_date: str = Query(None), db: Session = Depends(get_db)):
    def _fetch():
        query = "SELECT * FROM fno_pnl WHERE user_id=:uid"
        params = {"uid": user_id}
        if start_date:
            query += " AND (CASE WHEN buy_date > sell_date THEN buy_date ELSE sell_date END) >= :start_date"
            params["start_date"] = start_date
        if end_date:
            query += " AND (CASE WHEN buy_date > sell_date THEN buy_date ELSE sell_date END) <= :end_date"
            params["end_date"] = end_date
        query += " ORDER BY (CASE WHEN buy_date > sell_date THEN buy_date ELSE sell_date END) DESC"

        rows = db.execute(
            text(query),
            params
        ).fetchall()
        return [dict(row._mapping) for row in rows]

    return await asyncio.to_thread(_fetch)
