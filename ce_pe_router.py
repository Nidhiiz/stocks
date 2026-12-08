from fastapi import APIRouter, Depends, HTTPException
from typing import List, Dict
import logging
from backend.services.ce_pe_service import ce_pe_service, get_master_reference_positions, get_group_master_reference_positions
from backend.database import get_db
from sqlalchemy.orm import Session
import asyncio
from backend.dependencies.auth import get_current_account

router = APIRouter(prefix="/ce_pe", tags=["CE_PE"])
logger = logging.getLogger(__name__)

import json

@router.get("/active_covered_calls/{user_id}", response_model=List[dict])
def get_active_covered_calls(user_id: int):
    try:
        results = ce_pe_service.get_active_covered_calls(user_id)
        return results
    except Exception as e:
        logger.error(f"Error fetching active covered calls: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/covered_calls/{user_id}", response_model=List[dict])
def get_covered_calls(user_id: int, weights_json: str = None, lookbacks_json: str = None):
    try:
        weights = json.loads(weights_json) if weights_json else {}
        lookbacks = json.loads(lookbacks_json) if lookbacks_json else {}
        pool = ce_pe_service.get_covered_call_pool(user_id)
        results = ce_pe_service.score_ce_pool(pool, weights, lookbacks)
        return results
    except Exception as e:
        logger.error(f"Error fetching covered calls: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/new_positions/{user_id}", response_model=List[dict])
def get_new_pe_positions(user_id: int, weights_json: str = None, lookbacks_json: str = None):
    try:
        weights = json.loads(weights_json) if weights_json else {}
        lookbacks = json.loads(lookbacks_json) if lookbacks_json else {}
        pool = ce_pe_service.get_new_pe_pool(user_id)
        results = ce_pe_service.score_pe_pool(pool, weights, lookbacks)
        return results
    except Exception as e:
        logger.error(f"Error fetching new PE positions: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/master-reference-positions/{requesting_account_id}")
async def master_reference_positions(
    requesting_account_id: int, db: Session = Depends(get_db)
):
    try:
        data = await asyncio.to_thread(
            get_master_reference_positions, requesting_account_id
        )
        return {"status": "success", "data": data}
    except Exception as e:
        return {"status": "error", "message": str(e)}

@router.get("/group/{gid}/master-reference-positions")
async def group_master_reference_positions(
    gid: str,
    account_id: int = Depends(get_current_account),
    db: Session = Depends(get_db)
):
    try:
        data = await asyncio.to_thread(
            get_group_master_reference_positions, gid, account_id
        )
        return data
    except Exception as e:
        return {"error": str(e), "status": "error"}


from fastapi.responses import StreamingResponse

@router.get("/stream/covered_calls/{user_id}")
async def stream_covered_calls_route(user_id: int, weights_json: str = None, lookbacks_json: str = None):
    weights = json.loads(weights_json) if weights_json else {}
    lookbacks = json.loads(lookbacks_json) if lookbacks_json else {}
    return StreamingResponse(
        ce_pe_service.stream_covered_calls(user_id, weights, lookbacks), 
        media_type="text/event-stream"
    )

@router.get("/stream/new_positions/{user_id}")
async def stream_new_positions_route(user_id: int, weights_json: str = None, lookbacks_json: str = None):
    weights = json.loads(weights_json) if weights_json else {}
    lookbacks = json.loads(lookbacks_json) if lookbacks_json else {}
    return StreamingResponse(
        ce_pe_service.stream_new_pe_positions(user_id, weights, lookbacks), 
        media_type="text/event-stream"
    )
