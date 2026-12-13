from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from sqlalchemy import text
from backend.database import SessionLocal
from backend.services.stock_master_service import (
    auto_populate,
    update_custom_name,
    get_user_stock_grid,
)
from pydantic import BaseModel
from fastapi import HTTPException
from backend.models import User
import asyncio

router = APIRouter(tags=["Stock Master"])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@router.post("/stock-master/auto-populate/{user_id}")
async def trigger_auto_populate(user_id: int, db: Session = Depends(get_db)):
    result = await asyncio.to_thread(auto_populate, user_id)
    return result


@router.get("/stock-master/grid/{user_id}")
def stock_master_grid(user_id: int):
    return get_user_stock_grid(user_id)


@router.get("/stock-master/unmatched/{user_id}")
def get_unmatched(user_id: int, db: Session = Depends(get_db)):
    rows = db.execute(
        text(
            "SELECT * FROM unmatched_symbols WHERE user_id=:uid AND resolved=0 ORDER BY broker, raw_symbol"
        ),
        {"uid": user_id},
    ).fetchall()
    return [dict(row._mapping) for row in rows]


from pydantic import BaseModel
from typing import List

class BulkMappingItem(BaseModel):
    raw_symbol: str
    broker: str
    isin: str

class BulkMappingRequest(BaseModel):
    user_id: int
    mappings: List[BulkMappingItem]

@router.post("/stock-master/link-bulk")
def link_symbol_bulk(request: BulkMappingRequest, db: Session = Depends(get_db)):
    for mapping in request.mappings:
        # Ensure the ISIN exists in stock_master_mapping
        existing = db.execute(
            text("SELECT isin FROM stock_master_mapping WHERE isin=:isin"), {"isin": mapping.isin}
        ).first()
        if not existing:
            db.execute(
                text(
                    "INSERT INTO stock_master_mapping (isin, standard_name, canonical_symbol, fno_available, lot_size) VALUES (:isin, :name, :can, 0, 0)"
                ),
                {"isin": mapping.isin, "name": mapping.raw_symbol, "can": mapping.raw_symbol},
            )

        # Create the per-user-broker mapping
        db.execute(
            text("""
                INSERT INTO user_stock_symbol_mapping (user_id, isin, broker, symbol)
                VALUES (:uid, :isin, :br, :sym)
                ON DUPLICATE KEY UPDATE isin = VALUES(isin)
            """),
            {"uid": request.user_id, "isin": mapping.isin, "br": mapping.broker, "sym": mapping.raw_symbol},
        )

        db.execute(
            text(
                "UPDATE unmatched_symbols SET is_resolved=1, resolved_isin=:isin, resolved_at=NOW() WHERE user_id=:uid AND broker=:br AND raw_symbol=:sym"
            ),
            {"uid": request.user_id, "isin": mapping.isin, "br": mapping.broker, "sym": mapping.raw_symbol},
        )
    db.commit()
    return {"status": "success", "updated": len(request.mappings)}

@router.post("/stock-master/link")
def link_symbol(
    user_id: int,
    raw_symbol: str,
    broker: str,
    isin: str,
    canonical_symbol: str = "",
    db: Session = Depends(get_db),
):
    raw_clean = str(raw_symbol or "").strip().upper()
    isin_clean = str(isin or "").strip().upper()
    req_canon = str(canonical_symbol or "").strip().upper()

    # 1. Ensure the ISIN exists in stock_master_mapping (and update canonical if edited)
    existing = db.execute(
        text("SELECT isin, canonical_symbol FROM stock_master_mapping WHERE isin=:isin"),
        {"isin": isin_clean},
    ).first()

    if not existing:
        canon = req_canon or raw_clean
        db.execute(
            text(
                "INSERT INTO stock_master_mapping (isin, standard_name, canonical_symbol, fno_available, lot_size) VALUES (:isin, :name, :can, 0, 0)"
            ),
            {"isin": isin_clean, "name": raw_clean, "can": canon},
        )
    else:
        canon = req_canon or str(existing.canonical_symbol or raw_clean).strip().upper()
        if req_canon and req_canon != str(existing.canonical_symbol or "").strip().upper():
            db.execute(
                text(
                    "UPDATE stock_master_mapping SET canonical_symbol = :can, updated_at = NOW() WHERE isin = :isin"
                ),
                {"can": canon, "isin": isin_clean},
            )

    # 1.5. Populate the global symbol_normalisation table so ALL users benefit
    db.execute(
        text("""
            INSERT INTO symbol_normalisation (raw_symbol, canonical_symbol)
            VALUES (:raw, :canon)
            ON DUPLICATE KEY UPDATE canonical_symbol = :canon
        """),
        {"raw": raw_clean, "canon": canon}
    )

    # 2. Create the per-user-broker mapping
    db.execute(
        text("""
            INSERT INTO user_stock_symbol_mapping (user_id, isin, broker, symbol)
            VALUES (:uid, :isin, :br, :sym)
            ON DUPLICATE KEY UPDATE isin = VALUES(isin)
        """),
        {"uid": user_id, "isin": isin_clean, "br": broker, "sym": raw_symbol},
    )

    # 3. Mark old unmatched_symbols entry as resolved if exists (optional)
    db.execute(
        text(
            "UPDATE unmatched_symbols SET resolved=1, resolved_isin=:isin WHERE user_id=:uid AND raw_symbol=:sym AND broker=:br"
        ),
        {"uid": user_id, "sym": raw_symbol, "br": broker, "isin": isin_clean},
    )

    # 4. Synchronize transactions and pnl tables for this user & symbol
    db.execute(
        text("""
            UPDATE transactions
            SET isin = :isin
            WHERE user_id = :uid AND UPPER(symbol) = UPPER(:sym)
        """),
        {"uid": user_id, "sym": raw_symbol, "isin": isin_clean},
    )
    db.execute(
        text("""
            UPDATE pnl
            SET isin = :isin
            WHERE user_id = :uid AND UPPER(symbol) = UPPER(:sym)
        """),
        {"uid": user_id, "sym": raw_symbol, "isin": isin_clean},
    )
    # 5. Non-destructively refresh auto-synced wishlist canonical/ISIN metadata & scrip cache
    try:
        db.execute(
            text("""
                UPDATE wishlists
                SET isin = :isin,
                    canonical_symbol = CASE
                        WHEN is_auto_added = 1 AND :canon != '' THEN :canon
                        ELSE canonical_symbol
                    END,
                    updated_at = NOW()
                WHERE user_id = :uid AND UPPER(symbol) = UPPER(:sym)
            """),
            {"uid": user_id, "sym": raw_symbol, "isin": isin_clean, "canon": canon},
        )
    except Exception:
        pass
    db.commit()
    try:
        from backend.services.symbol_resolver import reload_cache
        reload_cache()
    except Exception:
        pass
    try:
        from backend.routers.impact_router import clear_scrip_code_cache
        clear_scrip_code_cache([raw_symbol, canon])
    except Exception:
        pass
    try:
        from backend.services.engine import recalculate_derived
        recalculate_derived(user_id, db)
    except Exception:
        pass
    return {"message": f"Linked {raw_symbol} to {isin_clean} ({canon})"}


class RenameRequest(BaseModel):
    isin: str
    new_name: str


@router.put("/stock-master/rename")
def rename_stock(data: RenameRequest, db: Session = Depends(get_db)):
    ok = update_custom_name(data.isin, data.new_name)
    if ok:
        return {"status": "success"}
    else:
        raise HTTPException(status_code=500, detail="Rename failed")


@router.post("/stock-master/rebuild-all")
async def rebuild_all_stock_master(db: Session = Depends(get_db)):
    db.execute(text("DELETE FROM stock_master_mapping"))
    db.execute(text("DELETE FROM unmatched_symbols"))
    db.commit()

    def _rebuild_all():
        users = db.query(User).all()
        for u in users:
            auto_populate(u.id)
        return len(users)

    count = await asyncio.to_thread(_rebuild_all)
    return {"status": "rebuilt", "users_processed": count}


@router.get("/stock-master/unresolved-holdings/{user_id}")
def get_unresolved_holdings(user_id: int, db: Session = Depends(get_db)):
    """Return holdings that have no ISIN mapping yet."""
    rows = db.execute(
        text("""
            SELECT h.symbol,
                   MAX(h.company_name) AS company_name,
                   SUM(h.quantity) AS quantity
            FROM holdings h
            LEFT JOIN user_stock_symbol_mapping usm
                ON usm.user_id = :uid AND usm.symbol = h.symbol
            WHERE h.user_id = :uid
              AND h.segment = 'EQ'
              AND usm.id IS NULL
            GROUP BY h.symbol
        """),
        {"uid": user_id},
    ).fetchall()
    return [dict(r._mapping) for r in rows]

@router.get("/stock-master/resolved-mappings/{user_id}")
def get_resolved_mappings(user_id: int, db: Session = Depends(get_db)):
    """Return all resolved manual mappings for the user."""
    rows = db.execute(
        text("""
            SELECT 
                usm.id as mapping_id,
                usm.broker,
                usm.symbol as raw_symbol,
                usm.isin,
                smm.standard_name,
                smm.canonical_symbol
            FROM user_stock_symbol_mapping usm
            LEFT JOIN stock_master_mapping smm ON usm.isin = smm.isin
            WHERE usm.user_id = :uid
            ORDER BY usm.symbol
        """),
        {"uid": user_id},
    ).fetchall()
    return [dict(r._mapping) for r in rows]



@router.post("/stock-master/refresh-all")
@router.post("/stock-master/refresh-fno-from-scrip-master")
async def refresh_all_assets(db: Session = Depends(get_db)):
    def _do_refresh():
        from backend.services.nse_data_service import get_fno_info_from_nse
        from backend.services.stock_master_service import _ticker_from_isin, _resolve_fno

        rows = db.execute(
            text("SELECT isin, canonical_symbol FROM stock_master_mapping")
        ).fetchall()
        updated = 0
        for r in rows:
            canonical_sym = _ticker_from_isin(r.isin) or r.canonical_symbol or ""
            fno_avail, lot_sz = _resolve_fno(canonical_sym)
            
            db.execute(
                text(
                    "UPDATE stock_master_mapping SET canonical_symbol=:can, fno_available=:fno, lot_size=:lot, updated_at=NOW() WHERE isin=:isin"
                ),
                {"can": canonical_sym, "fno": 1 if fno_avail else 0, "lot": lot_sz, "isin": r.isin},
            )
            updated += 1
            
            # Commit immediately so we don't hold locks during the next iteration's NSE API call
            db.commit()
            
        return updated

    updated = await asyncio.to_thread(_do_refresh)
    return {"refreshed": updated}


