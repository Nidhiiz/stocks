"""
intraday_5pct_router.py
========================
Router for the 5% Daily Intraday Dashboard.

Wire into main.py:

    from backend.routers import intraday_5pct
    app.include_router(intraday_5pct.router, prefix="/api/v1")

Frontend call (api_client.py):

    def get_5pct_dashboard(user_id: int, symbols: str = "") -> dict:
        params = {"symbols": symbols} if symbols else {}
        resp = _request("GET", f"{API_BASE}/intraday/5pct/{user_id}", params=params)
        resp.raise_for_status()
        return resp.json()
"""

from fastapi import APIRouter
import asyncio
import json
from pydantic import BaseModel
from typing import List, Dict, Optional
from sqlalchemy import text
from backend.database import SessionLocal

from backend.services.intraday_5pct_service import get_5pct_raw_pool, score_dashboard_pool

router = APIRouter(tags=["Intraday 5% Dashboard"])

class ScorePayload(BaseModel):
    raw_edges: List[Dict]
    weights: Dict
    lookbacks: Optional[Dict] = None

class FactorSettings(BaseModel):
    weights: Dict
    lookbacks: Dict

@router.get("/intraday/5pct/raw/{user_id}")
async def get_raw_pool(user_id: int, symbols: str = "", lookbacks_json: str = ""):
    """
    Returns unweighted raw factor data for the screening pool.
    """
    custom = [s.strip() for s in symbols.split(",") if s.strip()] if symbols else None
    lookbacks = json.loads(lookbacks_json) if lookbacks_json else {}
    return await asyncio.to_thread(get_5pct_raw_pool, user_id, custom, lookbacks)

@router.post("/intraday/5pct/score")
async def score_pool(payload: ScorePayload):
    """
    Scores the raw pool with user-provided weights.
    """
    rows = await asyncio.to_thread(score_dashboard_pool, payload.raw_edges, payload.weights, payload.lookbacks or {})
    return {"rows": rows}

@router.get("/intraday/5pct/settings/{user_id}")
def get_settings(user_id: int):
    db = SessionLocal()
    try:
        row = db.execute(
            text("SELECT weights_json, lookbacks_json FROM user_factor_settings WHERE user_id = :uid"),
            {"uid": user_id}
        ).fetchone()
        if row:
            return {
                "weights": json.loads(row.weights_json) if row.weights_json else {},
                "lookbacks": json.loads(row.lookbacks_json) if row.lookbacks_json else {}
            }
        return {"weights": {}, "lookbacks": {}}
    finally:
        db.close()

@router.post("/intraday/5pct/settings/{user_id}")
def save_settings(user_id: int, settings: FactorSettings):
    db = SessionLocal()
    try:
        db.execute(
            text("""
                INSERT INTO user_factor_settings (user_id, weights_json, lookbacks_json)
                VALUES (:uid, :wj, :lj)
                ON DUPLICATE KEY UPDATE weights_json=VALUES(weights_json), lookbacks_json=VALUES(lookbacks_json)
            """),
            {
                "uid": user_id,
                "wj": json.dumps(settings.weights),
                "lj": json.dumps(settings.lookbacks)
            }
        )
        db.commit()
        return {"status": "success"}
    finally:
        db.close()

from backend.services.intraday_5pct_service import get_historical_feature_table

@router.get("/intraday/5pct/history/{symbol}")
async def get_5pct_history(symbol: str, days_back: int = 30):
    """
    Returns historical data table for the given symbol.
    """
    return await asyncio.to_thread(get_historical_feature_table, symbol, days_back)



from fastapi.responses import StreamingResponse

@router.get("/intraday/5pct/stream/{user_id}")
async def stream_5pct_raw_pool_route(user_id: int, symbols: str = "", weights_json: str = "", lookbacks_json: str = ""):
    custom = [s.strip() for s in symbols.split(",") if s.strip()] if symbols else None
    lookbacks = json.loads(lookbacks_json) if lookbacks_json else {}
    weights = json.loads(weights_json) if weights_json else {}
    
    from backend.services.intraday_5pct_service import stream_5pct_pool
    return StreamingResponse(
        stream_5pct_pool(user_id, custom, weights, lookbacks), 
        media_type="text/event-stream"
    )
