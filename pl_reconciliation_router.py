"""
pl_reconciliation_router.py
===========================
API endpoints for 3-Way Broker P&L <---> Project FIFO P&L <---> Financial Ledger Reconciliation.
"""

import json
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
    apply_globally: str = Form("true"),
):
    """
    Saves user-confirmed scrip mappings into user_stock_symbol_mapping and global symbol_normalisation.
    Input mappings is a JSON string of {raw_broker_symbol: resolved_canonical_symbol}.
    If apply_globally is True, persists permanently in symbol_normalisation across all users and future accounts.
    """
    try:
        mapping_dict = json.loads(mappings or "{}")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid JSON for mappings: {e}")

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

            # 1. Lookup target_sym ISIN across stock_master_mapping, transactions, and scrip_master_cache (255k entries)
            isin_val = ""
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

            # 2. Always persist into global symbol_normalisation (server-wide permanent table!)
            db.execute(
                text("""
                    INSERT INTO symbol_normalisation (raw_symbol, canonical_symbol, last_used)
                    VALUES (:raw, :canon, NOW())
                    ON DUPLICATE KEY UPDATE canonical_symbol = VALUES(canonical_symbol), last_used = NOW()
                """),
                {"raw": raw_clean, "canon": target_clean},
            )

            # 3. If ISIN is resolved, ensure stock_master_mapping and user_stock_symbol_mapping are populated
            if isin_val:
                # Ensure stock_master_mapping has this canonical mapping
                db.execute(
                    text("""
                        INSERT INTO stock_master_mapping (isin, standard_name, canonical_symbol, updated_at)
                        VALUES (:isin, :sym, :sym, NOW())
                        ON DUPLICATE KEY UPDATE canonical_symbol = VALUES(canonical_symbol), updated_at = NOW()
                    """),
                    {"isin": isin_val, "sym": target_clean},
                )

                # Upsert into user_stock_symbol_mapping for current user
                db.execute(
                    text("""
                        INSERT INTO user_stock_symbol_mapping (user_id, isin, broker, symbol)
                        VALUES (:uid, :isin, :broker, :sym)
                        ON DUPLICATE KEY UPDATE isin = VALUES(isin), updated_at = NOW()
                    """),
                    {"uid": user_id, "isin": isin_val, "broker": broker, "sym": raw_clean},
                )

                # If global, also populate for all existing users on the server
                if is_global:
                    all_users = db.execute(text("SELECT id FROM users")).fetchall()
                    for u in all_users:
                        other_uid = u[0]
                        if other_uid != user_id:
                            db.execute(
                                text("""
                                    INSERT INTO user_stock_symbol_mapping (user_id, isin, broker, symbol)
                                    VALUES (:uid, :isin, :broker, :sym)
                                    ON DUPLICATE KEY UPDATE isin = VALUES(isin), updated_at = NOW()
                                """),
                                {"uid": other_uid, "isin": isin_val, "broker": broker, "sym": raw_clean},
                            )

            saved += 1

        db.commit()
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
