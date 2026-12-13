"""
pl_reconciliation_router.py
===========================
API endpoints for 3-Way Broker P&L <---> Project FIFO P&L <---> Financial Ledger Reconciliation.
"""

import json
import re
import asyncio
import logging
from typing import Optional
from fastapi import APIRouter, UploadFile, File, Form, HTTPException, Response
from fastapi.responses import Response
from sqlalchemy import text
from backend.database import SessionLocal
from backend.services.pl_reconciliation_service import (
    reconcile_broker_pl,
    export_reconciliation_excel,
    apply_pl_corrections,
    resolve_proven_causes,
    undo_recon_batch,
    save_recon_acceptances,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["3-Way P&L Reconciliation"])


@router.post("/reconciliation/broker-pl-reconcile")
async def reconcile_broker_pl_endpoint(
    user_id: int = Form(...),
    broker: str = Form("5paisa"),
    segment: str = Form("ALL"),
    file: UploadFile = File(...),
    manual_mappings: Optional[str] = Form("{}"),
    period_from: Optional[str] = Form(""),
    period_to: Optional[str] = Form(""),
):
    """
    Accepts an uploaded broker P&L report (Excel), parses Equity & FNO sheets,
    and performs 3-way reconciliation against Project FIFO P&L and Financial Ledger.
    Supports user manual symbol overrides.
    """
    if not file:
        raise HTTPException(status_code=400, detail="No file uploaded")

    filename = file.filename or "unknown.xls"
    if not (
        filename.lower().endswith(".xls")
        or filename.lower().endswith(".xlsx")
        or filename.lower().endswith(".csv")
        or filename.lower().endswith(".html")
    ):
        raise HTTPException(
            status_code=400,
            detail="Only Excel/HTML/CSV files (.xls, .xlsx, .csv) are supported for Broker P&L reconciliation.",
        )

    parsed_mappings = {}
    if manual_mappings:
        try:
            parsed_mappings = json.loads(manual_mappings)
        except Exception:
            parsed_mappings = {}

    try:
        file_bytes = await file.read()
        res = await asyncio.to_thread(
            reconcile_broker_pl,
            user_id,
            file_bytes,
            broker=broker,
            segment=segment,
            manual_mappings=parsed_mappings,
            period_from=period_from or None,
            period_to=period_to or None,
            source_file=filename,
        )
        if res.get("status") == "error":
            raise HTTPException(status_code=400, detail=res.get("message", "Reconciliation error"))
        return res
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to reconcile broker P&L file '{filename}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/reconciliation/save-symbol-mapping")
def save_symbol_mapping_endpoint(
    user_id: int = Form(...),
    broker: str = Form("5paisa"),
    mappings: str = Form("{}"),
    broker_isins: str = Form("{}"),
    apply_globally: str = Form("false"),
):
    """
    Saves user-confirmed scrip mappings into user_stock_symbol_mapping and optionally symbol_normalisation.
    Input mappings is a JSON string of {raw_broker_symbol: resolved_canonical_symbol}.
    Optional broker_isins is a JSON string of {raw_broker_symbol: broker_isin}.
    If apply_globally is True, persists permanently in symbol_normalisation across all users and future accounts.
    """
    try:
        mapping_dict = json.loads(mappings or "{}")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid JSON for mappings: {e}")

    try:
        broker_isin_raw = json.loads(broker_isins or "{}")
        broker_isin_dict = {
            str(k or "").strip().upper(): str(v or "").strip().upper()
            for k, v in (broker_isin_raw or {}).items()
        }
    except Exception:
        broker_isin_dict = {}

    if not mapping_dict:
        return {"status": "success", "message": "No mappings to save", "count": 0}

    is_global = str(apply_globally).strip().lower() in ("true", "1", "yes")

    db = SessionLocal()
    saved = 0
    try:
        for raw_sym, target_sym in mapping_dict.items():
            raw_clean = str(raw_sym or "").strip().upper()
            target_clean = str(target_sym or "").strip().upper()

            if not raw_clean or target_clean in ("<UNMAP>", "<IGNORE>", ""):
                continue

            b_isin = broker_isin_dict.get(raw_clean, "")
            if not re.match(r"^IN[A-Z0-9]{10}$", b_isin):
                b_isin = ""

            # 1. Prefer explicit broker ISIN for this scrip; otherwise look up target_sym's ISIN
            isin_val = b_isin
            if not isin_val:
                isin_row = db.execute(
                    text("SELECT isin FROM stock_master_mapping WHERE canonical_symbol = :sym LIMIT 1"),
                    {"sym": target_clean},
                ).first()
                if isin_row and isin_row[0]:
                    isin_val = str(isin_row[0]).strip().upper()

            if not isin_val:
                isin_row = db.execute(
                    text("SELECT isin FROM transactions WHERE symbol = :sym AND isin IS NOT NULL AND isin != '' LIMIT 1"),
                    {"sym": target_clean},
                ).first()
                if isin_row and isin_row[0]:
                    isin_val = str(isin_row[0]).strip().upper()

            if not isin_val:
                isin_row = db.execute(
                    text("SELECT isin FROM scrip_master_cache WHERE (symbol_root = :sym OR name = :sym) AND isin IS NOT NULL AND isin != '' LIMIT 1"),
                    {"sym": target_clean},
                ).first()
                if isin_row and isin_row[0]:
                    isin_val = str(isin_row[0]).strip().upper()

            # 2. Server-wide alias only when explicitly requested
            if is_global:
                db.execute(
                    text("""
                        INSERT INTO symbol_normalisation (raw_symbol, canonical_symbol, last_used)
                        VALUES (:raw, :canon, NOW())
                        ON DUPLICATE KEY UPDATE canonical_symbol = VALUES(canonical_symbol), last_used = NOW()
                    """),
                    {"raw": raw_clean, "canon": target_clean},
                )

            # 3. This user's mapping. Never overwrite another target stock's ISIN row,
            #    but DO repair this scrip's own broker_isin row if its canonical_symbol was mis-set
            #    (e.g. Rights Entitlement UPL-RE / INE628A20010 wrongly stored with canonical='UPL').
            if isin_val:
                existing_smm = db.execute(
                    text("SELECT standard_name, canonical_symbol FROM stock_master_mapping WHERE isin = :isin LIMIT 1"),
                    {"isin": isin_val},
                ).first()
                if not existing_smm:
                    db.execute(
                        text("""
                            INSERT IGNORE INTO stock_master_mapping (isin, standard_name, canonical_symbol, updated_at)
                            VALUES (:isin, :std, :sym, NOW())
                        """),
                        {"isin": isin_val, "std": raw_clean or target_clean, "sym": target_clean},
                    )
                elif b_isin and isin_val == b_isin:
                    cur_std = str(existing_smm[0] or "").strip().upper()
                    cur_can = str(existing_smm[1] or "").strip().upper()
                    if cur_can != target_clean and (
                        is_global
                        or target_clean == raw_clean
                        or cur_std == raw_clean
                        or raw_clean.endswith(("-RE", "_RE"))
                    ):
                        db.execute(
                            text("""
                                UPDATE stock_master_mapping
                                SET canonical_symbol = :sym, updated_at = NOW()
                                WHERE isin = :isin
                            """),
                            {"isin": isin_val, "sym": target_clean},
                        )

                db.execute(
                    text("""
                        INSERT INTO user_stock_symbol_mapping (user_id, isin, broker, symbol)
                        VALUES (:uid, :isin, :broker, :sym)
                        ON DUPLICATE KEY UPDATE isin = VALUES(isin), updated_at = NOW()
                    """),
                    {"uid": user_id, "isin": isin_val, "broker": broker, "sym": raw_clean},
                )

            saved += 1

        db.commit()
        if saved > 0:
            try:
                from backend.services.symbol_resolver import reload_cache
                reload_cache()
            except Exception:
                pass
            try:
                from backend.services.engine import recalculate_derived
                recalculate_derived(user_id, db)
            except Exception:
                pass
        return {"status": "success", "message": f"Saved {saved} symbol mapping(s) successfully (Global={is_global})", "count": saved}
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to save symbol mappings: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        db.close()


@router.post("/reconciliation/export-excel")
async def export_excel_endpoint(recon_data: dict):
    """
    Exports a 3-way reconciliation audit result into a multi-sheet Excel file.
    """
    try:
        excel_bytes = await asyncio.to_thread(export_reconciliation_excel, recon_data)
        return Response(
            content=excel_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="3way_pl_reconciliation_audit.xlsx"'},
        )
    except Exception as e:
        logger.error(f"Failed to export reconciliation excel: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/reconciliation/apply-corrections")
async def apply_pl_corrections_endpoint(
    user_id: int = Form(...),
    broker: str = Form("5paisa"),
    corrections: str = Form("[]"),
):
    """
    Applies user-confirmed 1-click P&L reconciliation corrections:
    - Syncs purchase cost basis (e.g. dummy/unpriced buy price -> broker actual buy cost)
    - Auto-creates missing tradebook buy/sell trades
    - Maps scrip aliases
    Rebuilds FIFO holdings & P&L immediately.
    """
    try:
        corr_list = json.loads(corrections) if isinstance(corrections, str) else corrections
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid JSON for corrections: {e}")

    if not corr_list:
        return {"status": "success", "message": "No corrections provided", "actions_taken": []}

    try:
        res = await asyncio.to_thread(apply_pl_corrections, user_id, broker, corr_list)
        return res
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to apply P&L corrections: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/reconciliation/resolve-proven")
async def resolve_proven_endpoint(
    user_id: int = Form(...),
    broker: str = Form("IIFL"),
    file_hash: str = Form(""),
    from_date: str = Form(""),
    to_date: str = Form(""),
):
    """Applies all proven causes from stored broker_pnl_lots in one atomic batch."""
    try:
        return await asyncio.to_thread(
            resolve_proven_causes, user_id, broker, file_hash, from_date, to_date
        )
    except Exception as e:
        logger.error(f"Failed to resolve proven causes: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/reconciliation/undo-batch")
async def undo_batch_endpoint(
    user_id: int = Form(...),
    batch_id: str = Form(""),
):
    """Reverts the latest (or specified) Step 3 reconciliation batch atomically."""
    try:
        return await asyncio.to_thread(undo_recon_batch, user_id, batch_id)
    except Exception as e:
        logger.error(f"Failed to undo reconciliation batch: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/reconciliation/accept-rows")
async def accept_rows_endpoint(
    user_id: int = Form(...),
    broker: str = Form(...),
    period_from: str = Form(...),
    period_to: str = Form(...),
    items: str = Form("[]"),
):
    """Accept or revoke explained reconciliation differences. No trade data is changed."""
    try:
        lst = json.loads(items or "[]")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid JSON for items: {e}")
    return await asyncio.to_thread(save_recon_acceptances, user_id, broker, period_from, period_to, lst)


@router.post("/reconciliation/provisional-lots")
async def provisional_lots_endpoint(user_id: int = Form(...), broker: str = Form(...)):
    """Create / refresh provisional lots for shares with no dated record (holdings and P&L evidence)."""
    from backend.services.provisional_lots_service import rebuild_provisional_lots
    return await asyncio.to_thread(rebuild_provisional_lots, user_id, broker)
