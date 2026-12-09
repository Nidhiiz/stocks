from fastapi import APIRouter
import asyncio
from backend.services.screener_service import screener_service

router = APIRouter(tags=["Screener"])

import json

@router.get("/screener/all")
async def get_all_screen(user_id: int = 0, weights_json: str = None, lookbacks_json: str = None):
    try:
        weights = json.loads(weights_json) if weights_json else {}
        lookbacks = json.loads(lookbacks_json) if lookbacks_json else {}
        data = await asyncio.to_thread(screener_service.get_screened_stocks, user_id, weights, lookbacks)
        return {"status": "success", "rows": len(data), "data": data}
    except Exception as e:
        return {"status": "error", "message": str(e)}

from fastapi.responses import StreamingResponse

@router.get("/screener/stream/all")
async def stream_all_screen(user_id: int = 0, weights_json: str = None, lookbacks_json: str = None):
    weights = json.loads(weights_json) if weights_json else {}
    lookbacks = json.loads(lookbacks_json) if lookbacks_json else {}
    return StreamingResponse(
        screener_service.stream_screened_stocks(user_id, weights, lookbacks), 
        media_type="text/event-stream"
    )
