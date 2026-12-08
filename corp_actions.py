from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from backend.database import SessionLocal
from backend.services.corp_actions_service import (
    seed_from_transactions,
    get_corporate_actions,
    get_corporate_actions_fy,
    add_manual_corp_action,
    sync_nse_for_user,
    update_corp_action_price,
    resolve_corporate_action,
)
from pydantic import BaseModel
from typing import Optional, List
from fastapi import Query
import asyncio

router = APIRouter(tags=["Corporate Actions"])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@router.post("/corp-actions/seed/{user_id}")
async def seed(user_id: int, db: Session = Depends(get_db)):
    return await asyncio.to_thread(seed_from_transactions, user_id)


@router.get("/corp-actions/{user_id}")
def list_corp_actions(user_id: int, db: Session = Depends(get_db)):
    return get_corporate_actions(user_id)


@router.get("/corp-actions/fy/{user_id}")
def list_corp_actions_fy(
    user_id: int, 
    fy_start: str = Query(...), 
    fy_end: str = Query(...), 
    action_types: List[str] = Query(...),
    db: Session = Depends(get_db)
):
    return get_corporate_actions_fy(user_id, fy_start, fy_end, action_types)


class ManualCA(BaseModel):
    symbol: str
    isin: Optional[str] = ""
    company_name: Optional[str] = ""
    action_type: str
    ex_date: str
    record_date: Optional[str] = None
    action_details: Optional[dict] = {}
    notes: Optional[str] = ""
    actual_tendered_price: Optional[float] = None


@router.post("/corp-actions/manual/{user_id}")
def add_manual(user_id: int, data: ManualCA, db: Session = Depends(get_db)):
    return add_manual_corp_action(user_id, data.dict())


@router.post("/corp-actions/sync-nse/{user_id}")
async def sync_nse(user_id: int, force_refresh: bool = False, db: Session = Depends(get_db)):
    """
    Fetches corporate actions from NSE for every symbol the user holds.
    Uses DB-first cache copy across users by default; passes force_refresh=True
    to force an external re-query to NSE.
    """
    return await asyncio.to_thread(sync_nse_for_user, user_id, force_refresh)


class UpdatePriceRequest(BaseModel):
    price: float

@router.put("/corp-actions/update-price/{user_id}/{ca_id}")
def update_price(user_id: int, ca_id: int, req: UpdatePriceRequest, db: Session = Depends(get_db)):
    return update_corp_action_price(user_id, ca_id, req.price)


class ResolveCARequest(BaseModel):
    target_symbol: str
    target_isin: str
    cost_split_pct: Optional[float] = 0.0
    apply_to_all_users: Optional[bool] = True


@router.put("/corp-actions/resolve/{user_id}/{ca_id}")
def resolve_ca_endpoint(user_id: int, ca_id: int, req: ResolveCARequest, db: Session = Depends(get_db)):
    return resolve_corporate_action(
        user_id=user_id,
        ca_id=ca_id,
        target_symbol=req.target_symbol,
        target_isin=req.target_isin,
        cost_split_pct=req.cost_split_pct,
        apply_to_all_users=req.apply_to_all_users
    )

@router.get("/corp-actions/upcoming/{user_id}")
async def get_upcoming_corporate_actions(user_id: int, days: int = 30, refresh: bool = False):
    """
    Returns upcoming corporate actions (Board meetings, quarterly results, dividends,
    bonus, splits, announcements) for stocks the user holds as equity or active open F&O positions.
    Fast, indexed DB query.
    """
    from backend.services.corp_actions_service import get_upcoming_corporate_events_for_user
    return await asyncio.to_thread(get_upcoming_corporate_events_for_user, user_id, days, refresh)


@router.post("/corp-actions/upcoming/sync")
async def sync_upcoming_events_endpoint():
    """Trigger manual sync of upcoming corporate events from NSE."""
    from backend.services.corp_actions_service import sync_upcoming_corporate_events
    return await asyncio.to_thread(sync_upcoming_corporate_events)


class UpcomingEventsBySymbolsRequest(BaseModel):
    symbols: List[str]
    days: int = 30

@router.post("/corp-actions/upcoming-by-symbols")
async def get_upcoming_by_symbols_endpoint(req: UpcomingEventsBySymbolsRequest):
    """
    Returns upcoming corporate events map for any list of symbols (e.g. wishlist, screener).
    """
    from backend.services.corp_actions_service import get_upcoming_events_map_for_symbols
    return await asyncio.to_thread(get_upcoming_events_map_for_symbols, req.symbols, req.days)
