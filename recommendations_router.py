from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from backend.database import SessionLocal
import asyncio
from backend.services.signal_generator_service import signal_generator

router = APIRouter(tags=["Recommendations"])

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

@router.get("/ce-pe-screener/{user_id}")
async def ce_pe_screener(user_id: int, db: Session = Depends(get_db)):
    """
    Legacy endpoint mapped to the new unified Signal Generator (Analyst Report).
    """
    try:
        data = await asyncio.to_thread(signal_generator.get_analyst_report, user_id)
        return {"status": "success", "rows": len(data), "data": data}
    except Exception as e:
        return {"status": "error", "message": str(e)}

@router.get("/covered-call-analysis/{user_id}")
async def covered_call_analysis(user_id: int, db: Session = Depends(get_db)):
    """
    Legacy endpoint mapped to the new unified Signal Generator (Analyst Report).
    """
    try:
        data = await asyncio.to_thread(signal_generator.get_analyst_report, user_id)
        return {"status": "success", "data": data}
    except Exception as e:
        return {"status": "error", "message": str(e)}

@router.get("/advanced-options-screener/{user_id}")
async def advanced_options_screener(user_id: int, db: Session = Depends(get_db)):
    """
    Legacy endpoint mapped to the new unified Signal Generator (Analyst Report).
    """
    try:
        data = await asyncio.to_thread(signal_generator.get_analyst_report, user_id)
        return {"status": "success", "rows": len(data), "data": data}
    except Exception as e:
        return {"status": "error", "message": str(e)}
