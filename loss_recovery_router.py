from fastapi import APIRouter, Depends, HTTPException
from typing import List, Dict
import logging
from backend.services.loss_recovery_service import loss_recovery_service

router = APIRouter(prefix="/loss_recovery", tags=["Loss_Recovery"])
logger = logging.getLogger(__name__)

import json

@router.get("/{user_id}", response_model=List[dict])
def get_loss_recovery(user_id: int, weights_json: str = None, lookbacks_json: str = None):
    try:
        weights = json.loads(weights_json) if weights_json else {}
        lookbacks = json.loads(lookbacks_json) if lookbacks_json else {}
        results = loss_recovery_service.process_loss_recovery(user_id, weights, lookbacks)
        return results
    except Exception as e:
        logger.error(f"Error fetching loss recovery: {e}")
        raise HTTPException(status_code=500, detail=str(e))

from fastapi.responses import StreamingResponse

@router.get("/stream/{user_id}")
async def stream_loss_recovery_route(user_id: int, weights_json: str = None, lookbacks_json: str = None):
    try:
        weights = json.loads(weights_json) if weights_json else {}
        lookbacks = json.loads(lookbacks_json) if lookbacks_json else {}
    except Exception as e:
        logger.error(f"Error parsing json params for stream_loss_recovery_route: {e}")
        weights = {}
        lookbacks = {}
        
    return StreamingResponse(
        loss_recovery_service.stream_loss_recovery(user_id, weights, lookbacks), 
        media_type="text/event-stream"
    )
