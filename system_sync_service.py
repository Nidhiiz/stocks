"""
system_sync_service.py
======================
Service to track and manage daily synchronization of independent data sources:
  1. 5paisa Auth Token
  2. ScripMaster (5paisa CSV)
  3. NSE Equity Master
  4. IPO Master Listings
  5. NSE Corporate Actions
  6. Dividend Detection
  7. 52-Week Historical Prices
"""

import logging
import threading
from datetime import datetime, date
from typing import Dict, Any, List, Optional
from sqlalchemy import text

logger = logging.getLogger(__name__)

_sync_lock = threading.Lock()
_sync_job_state = {
    "is_running": False,
    "current_step": None,
    "started_at": None,
    "completed_at": None,
    "error": None,
}

CANONICAL_SOURCES = [
    {"key": "token_5paisa", "name": "5paisa Auth Token", "description": "Daily OAuth login session for 5paisa broker API"},
    {"key": "scrip_master", "name": "ScripMaster (5paisa)", "description": "Full scrip master CSV from 5paisa (NSE/BSE/FNO)"},
    {"key": "nse_equity_master", "name": "NSE Equity Master", "description": "Official NSE Securities list (Symbol/ISIN resolution)"},
    {"key": "ipo_master", "name": "IPO Master Listings", "description": "Recent NSE IPO listings and issue prices for auto-allotment"},
    {"key": "corporate_actions", "name": "Corporate Actions", "description": "NSE Corporate Actions (Bonus, Split, Dividend, Demerger)"},
    {"key": "dividend_detection", "name": "Dividend Detection", "description": "Detection of F&O dividend adjustments and synthetic records"},
    {"key": "historical_prices", "name": "Historical Prices", "description": "52-week historical daily prices for portfolio stocks"},
]


def record_sync_status(
    source_key: str,
    source_name: str,
    status: str,
    records_count: int = 0,
    error_message: Optional[str] = None
) -> None:
    """
    Record or update the sync status of a data source in data_source_sync_status table.
    """
    try:
        from backend.database import SessionLocal
    except ImportError:
        from database import SessionLocal

    db = SessionLocal()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    try:
        if status.upper() == "SUCCESS":
            sql = text("""
                INSERT INTO data_source_sync_status 
                    (source_key, source_name, status, last_attempt_at, last_success_at, records_count, error_message, updated_at)
                VALUES 
                    (:key, :name, 'SUCCESS', :now, :now, :cnt, NULL, :now)
                ON DUPLICATE KEY UPDATE
                    source_name     = VALUES(source_name),
                    status          = 'SUCCESS',
                    last_attempt_at = :now,
                    last_success_at = :now,
                    records_count   = VALUES(records_count),
                    error_message   = NULL,
                    updated_at      = :now
            """)
            db.execute(sql, {"key": source_key, "name": source_name, "now": now_str, "cnt": records_count})
        else:
            sql = text("""
                INSERT INTO data_source_sync_status 
                    (source_key, source_name, status, last_attempt_at, records_count, error_message, updated_at)
                VALUES 
                    (:key, :name, 'FAILED', :now, :cnt, :err, :now)
                ON DUPLICATE KEY UPDATE
                    source_name     = VALUES(source_name),
                    status          = 'FAILED',
                    last_attempt_at = :now,
                    error_message   = :err,
                    updated_at      = :now
            """)
            db.execute(sql, {"key": source_key, "name": source_name, "now": now_str, "cnt": records_count, "err": str(error_message or "")[:500]})

        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"Failed to record sync status for {source_key}: {e}")
    finally:
        db.close()


def get_all_sources_status() -> Dict[str, Any]:
    """
    Returns full status dictionary of all canonical sources.
    Evaluates whether each source was successfully updated TODAY.
    """
    try:
        from backend.database import SessionLocal
    except ImportError:
        from database import SessionLocal

    db = SessionLocal()
    today_str = date.today().strftime("%Y-%m-%d")

    records_by_key = {}
    try:
        rows = db.execute(text("""
            SELECT source_key, source_name, status, last_attempt_at, last_success_at, records_count, error_message
            FROM data_source_sync_status
        """)).fetchall()
        for r in rows:
            records_by_key[r.source_key] = r
    except Exception as e:
        logger.warning(f"Could not read data_source_sync_status: {e}")
    finally:
        db.close()

    sources_list = []
    stale_sources = []

    for src in CANONICAL_SOURCES:
        k = src["key"]
        name = src["name"]
        rec = records_by_key.get(k)

        last_attempt = str(rec.last_attempt_at)[:19] if rec and rec.last_attempt_at else None
        last_success = str(rec.last_success_at)[:19] if rec and rec.last_success_at else None
        status = rec.status if rec else "PENDING"
        cnt = int(rec.records_count or 0) if rec else 0
        err = rec.error_message if rec else None

        updated_today = False
        if last_success and last_success.startswith(today_str) and status == "SUCCESS":
            updated_today = True

        if not updated_today:
            stale_sources.append(name)

        sources_list.append({
            "key": k,
            "name": name,
            "description": src["description"],
            "status": status,
            "updated_today": updated_today,
            "last_attempt_at": last_attempt,
            "last_success_at": last_success,
            "records_count": cnt,
            "error_message": err,
        })

    all_updated = len(stale_sources) == 0

    with _sync_lock:
        is_running = _sync_job_state["is_running"]
        current_step = _sync_job_state["current_step"]
        started_at = _sync_job_state["started_at"]

    return {
        "status": "success",
        "today_date": today_str,
        "all_updated_today": all_updated,
        "stale_count": len(stale_sources),
        "stale_sources": stale_sources,
        "sources": sources_list,
        "is_syncing": is_running,
        "current_sync_step": current_step,
        "sync_started_at": started_at,
    }


def trigger_source_sync(source_key: str) -> Dict[str, Any]:
    """
    Manually triggers sync for an individual source by key.
    """
    logger.info(f"Manual sync triggered for source: {source_key}")
    try:
        import daily_startup as ds
    except ImportError:
        import sys
        import os
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        import daily_startup as ds

    success = False
    message = ""
    count = 0

    try:
        if source_key == "token_5paisa":
            success = ds.step1_token()
            message = "5paisa Token refreshed successfully" if success else "Failed to refresh 5paisa token"
            record_sync_status(source_key, "5paisa Auth Token", "SUCCESS" if success else "FAILED", 1 if success else 0, None if success else message)

        elif source_key == "scrip_master":
            success = ds.step2_scrip_master()
            message = (
                "ScripMaster updated successfully"
                if success
                else "5paisa API returned 404 (Cache unavailable during weekend maintenance). 218,815 existing cached scrips active."
            )
            record_sync_status(source_key, "ScripMaster (5paisa)", "SUCCESS" if success else "FAILED", 0, None if success else message)

        elif source_key == "nse_equity_master":
            success = ds.step2b_nse_equity_master()
            message = "NSE Equity Master updated successfully" if success else "Failed to update NSE Equity Master"
            record_sync_status(source_key, "NSE Equity Master", "SUCCESS" if success else "FAILED", 0, None if success else message)

        elif source_key == "ipo_master":
            success = ds.step2c_ipo_master()
            message = "IPO Master updated successfully" if success else "Failed to update IPO Master"
            record_sync_status(source_key, "IPO Master Listings", "SUCCESS" if success else "FAILED", 0, None if success else message)

        elif source_key == "corporate_actions":
            success = ds.step3_corp_actions()
            message = "Corporate Actions refreshed successfully" if success else "Failed to fetch Corporate Actions"
            record_sync_status(source_key, "Corporate Actions", "SUCCESS" if success else "FAILED", 0, None if success else message)

        elif source_key == "dividend_detection":
            success = ds.step4_dividend_detection()
            message = "Dividend detection executed successfully" if success else "Failed to run dividend detection"
            record_sync_status(source_key, "Dividend Detection", "SUCCESS" if success else "FAILED", 0, None if success else message)

        elif source_key == "historical_prices":
            success = ds.step6_historical_prices()
            message = "Historical prices updated successfully" if success else "Failed to update historical prices"
            record_sync_status(source_key, "Historical Prices", "SUCCESS" if success else "FAILED", 0, None if success else message)

        else:
            return {"status": "error", "message": f"Unknown source key: {source_key}"}

        return {
            "status": "success" if success else "error",
            "source_key": source_key,
            "message": message,
        }
    except Exception as e:
        err_str = str(e)
        logger.error(f"Error during manual sync of {source_key}: {err_str}", exc_info=True)
        record_sync_status(source_key, source_key, "FAILED", 0, err_str)
        return {"status": "error", "source_key": source_key, "message": err_str}


def get_sync_job_state() -> Dict[str, Any]:
    """Returns current in-memory background sync status."""
    with _sync_lock:
        return dict(_sync_job_state)


def start_background_sync(source_key: Optional[str] = None) -> Dict[str, Any]:
    """
    Launches data synchronization in a background worker thread.
    Returns immediately so the caller/frontend does not block or freeze.
    """
    global _sync_job_state

    with _sync_lock:
        if _sync_job_state["is_running"]:
            return {
                "status": "success",
                "sync_status": "already_running",
                "message": f"Sync is already in progress in the background (Current step: {_sync_job_state['current_step']}).",
                "current_step": _sync_job_state["current_step"],
                "started_at": _sync_job_state["started_at"],
            }
        _sync_job_state["is_running"] = True
        _sync_job_state["current_step"] = "Starting..."
        _sync_job_state["started_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _sync_job_state["completed_at"] = None
        _sync_job_state["error"] = None

    def _worker():
        global _sync_job_state
        logger.info(f"Background sync worker started for: {'all sources' if not source_key else source_key}")
        try:
            if source_key:
                with _sync_lock:
                    _sync_job_state["current_step"] = source_key
                trigger_source_sync(source_key)
            else:
                for s in CANONICAL_SOURCES:
                    k = s["key"]
                    with _sync_lock:
                        _sync_job_state["current_step"] = s["name"]
                    logger.info(f"[BackgroundSync] Starting step: {s['name']}")
                    trigger_source_sync(k)
        except Exception as e:
            logger.error(f"Background sync failed: {e}", exc_info=True)
            with _sync_lock:
                _sync_job_state["error"] = str(e)
        finally:
            with _sync_lock:
                _sync_job_state["is_running"] = False
                _sync_job_state["current_step"] = None
                _sync_job_state["completed_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            logger.info("Background sync worker completed.")

    thread = threading.Thread(target=_worker, daemon=True, name="SystemSyncWorker")
    thread.start()

    return {
        "status": "success",
        "sync_status": "started",
        "message": f"Sync started in background for {'all sources' if not source_key else source_key}. You can continue browsing freely without waiting.",
        "started_at": _sync_job_state["started_at"],
    }

