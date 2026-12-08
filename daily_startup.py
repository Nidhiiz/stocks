"""
daily_startup.py
================
Run once each morning before market open.  Runs INDEPENDENTLY — no uvicorn needed.

  python daily_startup.py
  python daily_startup.py --check    (diagnostics only, no actions)

Steps:
  1. Setup logging
  2. Refresh 5paisa token  (token_data.json)
  3. Download & UPSERT ScripMaster directly via service (no API call)
  4. Refresh corporate actions for all canonical symbols
  5. Run dividend-adjustment detection for all users  (NEW)

Key fixes vs previous version:
  • ScripMaster is now downloaded DIRECTLY by calling the service function,
    not by hitting the FastAPI endpoint.  This means uvicorn does NOT need
    to be running.
  • ScripMaster uses ON DUPLICATE KEY UPDATE so rows are UPDATED not re-inserted.
  • Logging is set up at the top of __main__ so all logger.* calls work.
  • Path setup is robust whether run from project root or from backend/.
  • Dividend detection runs for every user and logs a summary.
"""

from __future__ import annotations

import sys
import os
import time
import json
import logging

# ─── Path setup ──────────────────────────────────────────────────────────────
# Support three common working directories:
#   project root  (where v4/ lives)        →  python daily_startup.py
#   backend/      (flat layout)             →  python daily_startup.py
#   anywhere else with PYTHONPATH set

_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND = os.path.join(_HERE, "backend")

# Insert paths so imports like "from backend.database import …" resolve correctly.
# If running from within backend/ already, _BACKEND won't exist — that's fine.
if os.path.isdir(_BACKEND):
    if _BACKEND not in sys.path:
        sys.path.insert(0, _BACKEND)
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)
else:
    # We're already inside backend/ or flat layout
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)

# ─── Config ──────────────────────────────────────────────────────────────────
# API_BASE_URL is kept for optional HTTP-based steps but is NOT required.
API_BASE_URL = os.getenv("API_BASE_URL", "http://localhost:8001/api/v1")
SCRIP_MASTER_TIMEOUT = int(os.getenv("SCRIP_MASTER_TIMEOUT", "300"))

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Step 1 — Refresh 5paisa token
# ─────────────────────────────────────────────────────────────────────────────


def step1_token() -> bool:
    logger.info("\n[1/5] Refreshing 5paisa token…")
    try:
        # Try both flat and nested import paths
        try:
            from backend.auth_manager import login_and_save
        except ImportError:
            from auth_manager import login_and_save  # type: ignore

        client = login_and_save()
        if client:
            logger.info("     OK  Token saved to token_data.json")
            return True
        else:
            logger.warning(
                "     WARN  login_and_save() returned None — check credentials"
            )
            return False
    except Exception as e:
        logger.error("     FAIL  Token refresh: %s", e, exc_info=True)
        return False


# ─────────────────────────────────────────────────────────────────────────────
# Step 2 — Download & UPSERT ScripMaster (DIRECT — no uvicorn needed)
# ─────────────────────────────────────────────────────────────────────────────


def step2_scrip_master() -> bool:
    logger.info("\n[2/5] Downloading ScripMaster (direct, no uvicorn needed)…")

    try:
        from backend.services.stock_master_service import download_and_upsert_scrip_master
        download_fn = download_and_upsert_scrip_master
    except ImportError:
        download_fn = None

    if download_fn is not None:
        logger.info("     Using service function (direct DB upsert)…")
        try:
            result = download_fn()
            inserted = result.get("inserted", 0)
            updated = result.get("updated", 0)
            errors = result.get("errors", 0)
            size = result.get("download_size", "?")
            logger.info(
                "     OK  inserted=%d  updated=%d  errors=%d  size=%s",
                inserted, updated, errors, size,
            )
            if errors > 0:
                logger.warning("     WARN  %d rows had errors (usually non-fatal)", errors)
            _verify_scrip_master_db()
            return True
        except Exception as e:
            logger.error("     Direct function failed: %s", e, exc_info=True)
            if "404" in str(e) or "weekend maintenance" in str(e).lower():
                logger.warning("     5paisa ScripMaster API offline for weekend maintenance; skipping retries.")
                return False
            logger.info("     Falling back to HTTP endpoint…")
            return _step2_via_api()

    # If direct import fails, fallback
    logger.warning("     Service function not found — falling back to HTTP endpoint")
    return _step2_via_api()


def step2b_nse_equity_master() -> bool:
    """
    Download NSE's official 'Securities Available for Trading' list and
    upsert into nse_equity_master. This is the authoritative bridge table
    used to resolve symbols the 5paisa ScripMaster is missing.
    """
    logger.info("\n[2b/5] Downloading NSE Equity Master (SYMBOL/ISIN/NAME list)…")
    try:
        try:
            from backend.services.nse_equity_master_service import (
                download_and_upsert_nse_equity_master,
            )
        except ImportError:
            from backend.services.nse_equity_master_service import (
                download_and_upsert_nse_equity_master,
            )

        result = download_and_upsert_nse_equity_master()
        if result.get("error"):
            logger.warning(f"     WARN  {result['error']}")
            return False
        logger.info(
            "     OK  total=%d  upserted=%d  errors=%d  size=%s",
            result.get("total", 0),
            result.get("inserted", 0),
            result.get("errors", 0),
            result.get("download_size", "?"),
        )
        return True
    except Exception as e:
        logger.error("     FAIL  NSE equity master: %s", e, exc_info=True)
        return False


def step2c_ipo_master() -> bool:
    """
    Download and upsert recent NSE IPO listings into ipo_master table.
    """
    logger.info("\n[2c/5] Updating IPO Master listings (NSE IPOs)…")
    try:
        try:
            from backend.services.ipo_service import fetch_and_upsert_ipo_master
        except ImportError:
            from ipo_service import fetch_and_upsert_ipo_master  # type: ignore

        result = fetch_and_upsert_ipo_master()
        if result.get("status") == "error":
            logger.warning("     WARN  %s", result.get("error"))
            return False
        logger.info(
            "     OK  total=%d  inserted=%d  updated=%d",
            result.get("total", 0),
            result.get("inserted", 0),
            result.get("updated", 0),
        )
        return True
    except Exception as e:
        logger.error("     FAIL  IPO master: %s", e, exc_info=True)
        return False


def _step2_via_api() -> bool:
    """HTTP fallback — calls our own FastAPI endpoint (requires uvicorn running)."""
    import requests as _req

    url = f"{API_BASE_URL}/stock-master/download-from-5paisa"
    for attempt in range(1, 4):
        try:
            logger.info(
                "     HTTP %s (attempt %d, timeout=%ds)…",
                url,
                attempt,
                SCRIP_MASTER_TIMEOUT,
            )
            resp = _req.post(url, timeout=SCRIP_MASTER_TIMEOUT)
            if resp.status_code == 200:
                result = resp.json()
                logger.info(
                    "     OK  %s | inserted=%d | errors=%d | size=%s",
                    result.get("message", "Done"),
                    result.get("inserted", 0),
                    result.get("errors", 0),
                    result.get("download_size", "?"),
                )
                _verify_scrip_master_db()
                return True
            else:
                logger.error("     FAIL HTTP %d: %s", resp.status_code, resp.text[:200])
        except _req.exceptions.ConnectionError:
            logger.error("     FAIL  Cannot connect to %s — is uvicorn running?", url)
        except _req.exceptions.Timeout:
            logger.error(
                "     FAIL  Timeout (%ds) — try: export SCRIP_MASTER_TIMEOUT=600",
                SCRIP_MASTER_TIMEOUT,
            )
        except Exception as e:
            logger.error("     FAIL  attempt %d: %s", attempt, e, exc_info=True)

        if attempt < 3:
            logger.info("     Retrying in 15 s…")
            time.sleep(15)

    logger.error("     FAIL  ScripMaster update failed after 3 attempts")
    return False


def _verify_scrip_master_db() -> None:
    """Log row counts from scrip_master_cache for a quick sanity check."""
    try:
        try:
            from backend.database import SessionLocal
        except ImportError:
            from backend.database import SessionLocal  # type: ignore

        from sqlalchemy import text

        db = SessionLocal()
        try:
            total = (
                db.execute(text("SELECT COUNT(*) FROM scrip_master_cache")).scalar()
                or 0
            )
            nse_eq = (
                db.execute(
                    text(
                        "SELECT COUNT(*) FROM scrip_master_cache WHERE exch='N' AND exch_type='C'"
                    )
                ).scalar()
                or 0
            )
            nse_fno = (
                db.execute(
                    text(
                        "SELECT COUNT(*) FROM scrip_master_cache WHERE exch='N' AND exch_type='D'"
                    )
                ).scalar()
                or 0
            )
            with_isin = (
                db.execute(
                    text(
                        "SELECT COUNT(*) FROM scrip_master_cache "
                        "WHERE isin IS NOT NULL AND isin != '' AND exch='N' AND exch_type='C'"
                    )
                ).scalar()
                or 0
            )
            logger.info(
                "     DB  total=%d | NSE_EQ=%d | NSE_FNO=%d | with_isin=%d",
                total,
                nse_eq,
                nse_fno,
                with_isin,
            )
            if total < 50_000:
                logger.warning("     WARN  Row count seems low — check upsert logs")
        finally:
            db.close()
    except Exception as e:
        logger.error("     DB verify failed: %s", e, exc_info=True)


# ─────────────────────────────────────────────────────────────────────────────
# Step 3 — Corporate actions for all canonical symbols
# ─────────────────────────────────────────────────────────────────────────────


def step3_corp_actions() -> bool:
    logger.info("\n[3/5] Refreshing corporate actions…")

    try:
        from sqlalchemy import text

        try:
            from backend.database import SessionLocal
        except ImportError:
            from backend.database import SessionLocal  # type: ignore

        try:
            from backend.services.corp_actions_service import (
                fetch_nse_corp_actions,
                _normalise_action_type,
                _extract_details,
                _norm_date,
            )
        except ImportError:
            from corp_actions_service import (  # type: ignore
                fetch_nse_corp_actions,
                _normalise_action_type,
                _extract_details,
                _norm_date,
            )

    except Exception as e:
        logger.error("     FAIL  Import error: %s", e, exc_info=True)
        return False

    db = SessionLocal()
    try:
        sym_rows = db.execute(
            text(
                "SELECT DISTINCT canonical_symbol FROM stock_master_mapping "
                "WHERE canonical_symbol IS NOT NULL AND canonical_symbol != ''"
            )
        ).fetchall()
        symbols = [
            r.canonical_symbol.strip().upper() for r in sym_rows if r.canonical_symbol
        ]

        if not symbols:
            logger.info("     No symbols in stock_master_mapping — skipping")
            return True

        logger.info("     Fetching NSE corp actions for %d symbols…", len(symbols))

        # Get an NSE session (try service function first, fall back to local)
        try:
            try:
                from backend.services.nse_data_service import _get_session
            except ImportError:
                from backend.services.nse_data_service import _get_session  # type: ignore
            session = _get_session()
        except Exception:
            # Fallback: build session ourselves (same as corp_actions_service._nse_session)
            import requests as _req

            session = _req.Session()
            session.headers.update(
                {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Accept": "application/json, text/plain, */*",
                    "Referer": "https://www.nseindia.com/",
                }
            )
            try:
                session.get("https://www.nseindia.com/", timeout=10)
                time.sleep(1)
            except Exception:
                pass

        fetched: dict[str, list] = {}
        failed = 0
        import concurrent.futures

        def fetch_sym(s):
            try:
                return s, fetch_nse_corp_actions(s, session) or []
            except Exception as e:
                return s, e

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
            future_to_sym = {executor.submit(fetch_sym, sym): sym for sym in symbols}
            for i, future in enumerate(concurrent.futures.as_completed(future_to_sym), 1):
                sym, result = future.result()
                if isinstance(result, Exception):
                    logger.warning("     WARN  %s: %s", sym, result)
                    fetched[sym] = []
                    failed += 1
                else:
                    fetched[sym] = result
                if i % 25 == 0:
                    logger.info("     … %d/%d symbols fetched", i, len(symbols))

        logger.info(
            "     NSE fetch done — ok=%d  errors=%d", len(symbols) - failed, failed
        )

        user_rows = db.execute(text("SELECT id FROM users")).fetchall()
        user_ids = [r.id for r in user_rows]
        if not user_ids:
            logger.info("     No users found — skipping DB write")
            return True

        upserted = 0
        for uid in user_ids:
            for sym, actions in fetched.items():
                for r in actions:
                    purpose = str(r.get("purpose") or r.get("subject") or "").strip()
                    if not purpose:
                        continue
                    action_type = _normalise_action_type(purpose)
                    ex_date = _norm_date(
                        r.get("exDate") or r.get("exdate") or r.get("ex_date") or ""
                    )
                    if not ex_date:
                        continue
                    rec_date = _norm_date(
                        r.get("recordDate") or r.get("record_date") or ""
                    )
                    details = _extract_details(
                        purpose, action_type, str(r.get("faceVal") or "")
                    )
                    comp = str(r.get("comp") or r.get("companyName") or sym)
                    isin = str(r.get("isin") or "")
                    try:
                        db.execute(
                            text("""
                            INSERT INTO corporate_actions
                              (user_id, symbol, isin, company_name, action_type,
                               ex_date, record_date, action_details, source, is_verified, notes)
                            VALUES
                              (:uid, :sym, :isin, :comp, :act,
                               :ex,  :rec,  :det, 'nse_api', 1, :purp)
                            ON DUPLICATE KEY UPDATE
                              isin           = COALESCE(NULLIF(VALUES(isin),''), isin),
                              company_name   = COALESCE(NULLIF(VALUES(company_name),''), company_name),
                              record_date    = COALESCE(NULLIF(VALUES(record_date),''), record_date),
                              action_details = VALUES(action_details),
                              updated_at     = NOW()
                        """),
                            {
                                "uid": uid,
                                "sym": sym,
                                "isin": isin,
                                "comp": comp,
                                "act": action_type,
                                "ex": ex_date,
                                "rec": rec_date,
                                "det": json.dumps(details),
                                "purp": purpose,
                            },
                        )
                        upserted += 1
                    except Exception:
                        db.rollback()

        db.commit()
        logger.info(
            "     OK  %d symbols × %d users → %d rows upserted",
            len(symbols),
            len(user_ids),
            upserted,
        )

        try:
            from backend.services.corp_actions_service import sync_upcoming_corporate_events
            ue_res = sync_upcoming_corporate_events()
            logger.info("     OK  Upcoming corporate events, results & meetings synced: %s", ue_res)
        except Exception as _e_ue:
            logger.warning("     WARN  Upcoming corporate events sync: %s", _e_ue)

        return True

    except Exception as e:
        db.rollback()
        logger.error("     FAIL  Corp actions: %s", e, exc_info=True)
        return False
    finally:
        db.close()


# ─────────────────────────────────────────────────────────────────────────────
# Step 4 — Dividend adjustment detection for all users  (NEW)
# ─────────────────────────────────────────────────────────────────────────────


def step4_dividend_detection() -> bool:
    """
    Runs detect_pending_adjustments() for every user.
    By the time users log in, PENDING records are already in the DB so
    the UI notification appears instantly without a spinner.
    """
    logger.info("\n[4/5] Running dividend adjustment detection for all users…")

    try:
        from sqlalchemy import text

        try:
            from backend.database import SessionLocal
        except ImportError:
            from backend.database import SessionLocal  # type: ignore

        try:
            from backend.services.fno_dividend_adjustment_service import (
                detect_pending_adjustments,
            )
        except ImportError:
            try:
                from backend.services.fno_dividend_adjustment_service import detect_pending_adjustments  # type: ignore
            except ImportError:
                from fno_dividend_adjustment_service import detect_pending_adjustments  # type: ignore

    except Exception as e:
        logger.error("     FAIL  Import error: %s", e, exc_info=True)
        return False

    try:
        from sqlalchemy import text

        try:
            from backend.database import SessionLocal
        except ImportError:
            from backend.database import SessionLocal  # type: ignore

        db = SessionLocal()
        try:
            user_rows = db.execute(text("SELECT id FROM users")).fetchall()
            user_ids = [r.id for r in user_rows]
        finally:
            db.close()
    except Exception as e:
        logger.error("     FAIL  Could not fetch user list: %s", e, exc_info=True)
        return False

    if not user_ids:
        logger.info("     No users found — skipping")
        return True

    total_pending = 0
    imminent = []  # adjustments with ex_date within 3 days

    import datetime

    today = datetime.date.today()

    for uid in user_ids:
        try:
            pending = detect_pending_adjustments(uid)
            n = len(pending)
            if n:
                total_pending += n
                logger.info("     user_id=%d  →  %d pending adjustment(s)", uid, n)
                for adj in pending:
                    try:
                        ex_dt = datetime.date.fromisoformat(
                            str(adj.get("ex_date", ""))[:10]
                        )
                        if 0 <= (ex_dt - today).days <= 3:
                            imminent.append((uid, adj))
                    except Exception:
                        pass
        except Exception as e:
            logger.warning("     user_id=%d  detect error: %s", uid, e)

    if total_pending == 0:
        logger.info("     OK  No pending dividend adjustments found across all users")
    else:
        logger.info("     OK  Total pending adjustments: %d", total_pending)

    if imminent:
        logger.warning("     ⚠️  IMMINENT ADJUSTMENTS (ex_date within 3 days):")
        for uid, adj in imminent:
            logger.warning(
                "         user_id=%-4d  %s %s  ex_date=%s  div=₹%.2f  "
                "old_strike=%.0f → new_strike=%.0f",
                uid,
                adj.get("underlying", "?"),
                adj.get("instrument_type", "?"),
                adj.get("ex_date", "?"),
                adj.get("dividend_amount", 0),
                adj.get("old_strike", 0),
                adj.get("new_strike", 0),
            )

    return True


# ─────────────────────────────────────────────────────────────────────────────
# Step 5 — Clear spot-price cache  (NEW)
# ─────────────────────────────────────────────────────────────────────────────


def step5_clear_caches() -> bool:
    """Clear module-level caches that should reset each trading day."""
    logger.info("\n[5/5] Clearing daily caches…")
    ok = True
    try:
        try:
            from backend.services.fno_dividend_adjustment_service import (
                clear_spot_cache,
            )
        except ImportError:
            try:
                from backend.services.fno_dividend_adjustment_service import clear_spot_cache  # type: ignore
            except ImportError:
                from fno_dividend_adjustment_service import clear_spot_cache  # type: ignore
        clear_spot_cache()
        logger.info("     OK  Spot price cache cleared")
    except Exception as e:
        logger.warning("     WARN  Could not clear spot cache: %s", e)
        ok = False

    try:
        # Clear market-status holiday cache so fresh holidays are fetched
        try:
            from backend.services import market_status as _ms
        except ImportError:
            try:
                import market_status as _ms  # type: ignore
            except ImportError:
                _ms = None
        if _ms and hasattr(_ms, "_holiday_cache"):
            _ms._holiday_cache = None
            _ms._holiday_cache_time = None
            logger.info("     OK  Market-status holiday cache cleared")
    except Exception as e:
        logger.warning("     WARN  Could not clear market-status cache: %s", e)
        ok = False

    return ok


# ─────────────────────────────────────────────────────────────────────────────
# Step 6 — Pre-fetch 52-week historical prices (NEW)
# ─────────────────────────────────────────────────────────────────────────────


def step6_historical_prices() -> bool:
    """Pre-fetch 52-week historical daily prices into DB for mapped stocks."""
    logger.info("\n[6/6] Pre-fetching 52-week historical prices for mapped stocks…")
    try:
        try:
            from backend.services.historical_price_service import update_historical_prices_for_mapped_stocks
        except ImportError:
            try:
                from backend.services.historical_price_service import update_historical_prices_for_mapped_stocks  # type: ignore
            except ImportError:
                from historical_price_service import update_historical_prices_for_mapped_stocks  # type: ignore
        return update_historical_prices_for_mapped_stocks()
    except Exception as e:
        logger.error("     FAIL  Could not update historical prices: %s", e)
        return False


# ─────────────────────────────────────────────────────────────────────────────
# Diagnostics — python daily_startup.py --check
# ─────────────────────────────────────────────────────────────────────────────


def run_diagnostics() -> None:
    """Print DB state and unresolved symbols.  No writes."""
    logger.info("\n=== Diagnostic Check ===")

    try:
        from sqlalchemy import text

        try:
            from backend.database import SessionLocal
        except ImportError:
            from backend.database import SessionLocal  # type: ignore
    except Exception as e:
        logger.error("Cannot import DB: %s", e)
        return

    db = SessionLocal()
    try:
        tables = [
            "scrip_master_cache",
            "stock_master_mapping",
            "unmatched_symbols",
            "transactions",
            "holdings",
            "fno_transactions",
            "fno_synthetic_transactions",
            "corporate_actions",
            "fno_dividend_adjustments",
            "historical_prices",
        ]
        logger.info("\nTable row counts:")
        for t in tables:
            try:
                n = db.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar()
                logger.info("  %-40s %8d", t, n)
            except Exception:
                logger.info("  %-40s  (missing)", t)

        rows = db.execute(
            text(
                "SELECT exch, exch_type, COUNT(*) as cnt FROM scrip_master_cache "
                "GROUP BY exch, exch_type ORDER BY cnt DESC"
            )
        ).fetchall()
        if rows:
            logger.info("\nScrip master breakdown:")
            for r in rows:
                logger.info(
                    "  exch=%-3s exch_type=%-5s  %8d rows", r.exch, r.exch_type, r.cnt
                )

        # Dividend adjustments summary
        adj_rows = db.execute(
            text(
                "SELECT status, COUNT(*) as cnt FROM fno_dividend_adjustments GROUP BY status"
            )
        ).fetchall()
        if adj_rows:
            logger.info("\nDividend adjustments:")
            for r in adj_rows:
                logger.info("  status=%-15s  %d", r.status, r.cnt)

        unresolved = db.execute(
            text(
                "SELECT raw_symbol, broker, qty FROM unmatched_symbols "
                "WHERE resolved=0 ORDER BY qty DESC LIMIT 30"
            )
        ).fetchall()
        if unresolved:
            logger.info("\nUnresolved symbols (%d shown):", len(unresolved))
            for r in unresolved:
                logger.info("  %-30s %-10s %-8s", r.raw_symbol, r.broker, str(r.qty))
        else:
            logger.info("\nNo unresolved symbols — all good")

    except Exception as e:
        logger.error("Diagnostic error: %s", e, exc_info=True)
    finally:
        db.close()


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import datetime as _dt

    # ── Setup logging FIRST so every logger.* call below works ───────────────
    # Try to use the project's logging_config if available; else basic config.
    try:
        try:
            from backend.logging_config import setup_logging
        except ImportError:
            from backend.logging_config import setup_logging  # type: ignore
        setup_logging()
    except Exception:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        )

    # Automatically create missing DB tables (like historical_prices)
    try:
        from backend.database import engine, Base
        import backend.models  # ensure models are loaded
        Base.metadata.create_all(bind=engine)
        logger.info("DB tables ensured.")
    except Exception as e:
        logger.error(f"Failed to ensure DB tables: {e}")

    if "--check" in sys.argv:
        run_diagnostics()
        sys.exit(0)

    logger.info("=" * 60)
    logger.info(
        "daily_startup.py  %s", _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    )
    logger.info("=" * 60)

    # ── Run all steps, tracking pass/fail for each (no change to step logic) ──
    task_results: dict[str, bool] = {}

    # Helper to persist source sync status in DB
    try:
        from backend.services.system_sync_service import record_sync_status
    except ImportError:
        try:
            from system_sync_service import record_sync_status  # type: ignore
        except ImportError:
            record_sync_status = None

    def _rec(k, name, ok):
        if record_sync_status:
            try:
                record_sync_status(k, name, "SUCCESS" if ok else "FAILED")
            except Exception:
                pass

    task_results["Step 5 - Clear caches"] = step5_clear_caches()  # clear stale caches first

    t1 = step1_token()
    task_results["Step 1 - Refresh token"] = t1
    _rec("token_5paisa", "5paisa Auth Token", t1)

    t2 = step2_scrip_master()
    task_results["Step 2 - ScripMaster download"] = t2
    _rec("scrip_master", "ScripMaster (5paisa)", t2)

    t2b = step2b_nse_equity_master()
    task_results["Step 2b - NSE Equity Master"] = t2b
    _rec("nse_equity_master", "NSE Equity Master", t2b)

    t2c = step2c_ipo_master()
    task_results["Step 2c - IPO Master"] = t2c
    _rec("ipo_master", "IPO Master Listings", t2c)

    t3 = step3_corp_actions()
    task_results["Step 3 - Corporate actions"] = t3
    _rec("corporate_actions", "Corporate Actions", t3)

    t4 = step4_dividend_detection()
    task_results["Step 4 - Dividend detection"] = t4
    _rec("dividend_detection", "Dividend Detection", t4)

    t6 = step6_historical_prices()
    task_results["Step 6 - Historical prices"] = t6
    _rec("historical_prices", "Historical Prices", t6)

    # ── Summary of executed tasks ──────────────────────────────────────────
    logger.info("\n" + "=" * 60)
    logger.info("SUMMARY")
    logger.info("=" * 60)
    for task_name, success in task_results.items():
        status = "DONE" if success else "NOT DONE"
        logger.info("  [%s]  %s", status, task_name)

    total = len(task_results)
    done = sum(1 for v in task_results.values() if v)
    logger.info("-" * 60)
    logger.info("  %d/%d tasks completed successfully", done, total)
    logger.info("=" * 60)

    logger.info("\n=== Done ===\n")