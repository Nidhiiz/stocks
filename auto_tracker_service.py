"""
auto_tracker_service.py
=======================
Autonomous engine for:
1. Scheduled market scans at 9am-3pm hourly (or on demand).
2. Auto-syncing recommendations when users open or refresh strategy pages.
3. Deduplication: skips if same symbol, instrument, strike, and expiry is already OPEN.
4. Auto-Exit Rules Monitor (live prices, market hours):
   - F&O Target Profit: closes if unrealized P&L >= user threshold (default +Rs 10,000).
   - F&O Stop Loss: closes if unrealized P&L <= user threshold (default -Rs 5,000).
   - F&O Expiry at 3:30 PM: auto-expires contract (OTM -> 0, ITM -> intrinsic).
   - Equity Target ROI: closes if ROI >= user threshold (default +10%).
   - Equity Stop Loss ROI: closes if ROI <= user threshold (default -5%).
5. DB-Only Exit Sweep (24x7, no live prices needed):
   - Expires any F&O with expiry_date < today (past-dated entries, manual backtest trades).
   - Closes any trade whose STORED realized_pnl already hits target/stop-loss.
   - Closes any trade whose stored confidence (from notes) is below the cutoff.
   Runs every 5 minutes always, and once on server startup.
"""

import json
import logging
from datetime import date, datetime
from typing import List, Dict, Optional, Tuple

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.database import SessionLocal
from backend.services.market_status import _now_ist, is_market_holiday
from backend.services.signal_generator_service import signal_generator
from backend.services.market_data_service import market_data

logger = logging.getLogger(__name__)

DEFAULT_SETTINGS = {
    "fno_target_profit": 10000.0,
    "fno_stop_loss": -5000.0,
    "equity_target_roi": 10.0,
    "equity_stop_loss_roi": -5.0,
    "min_confidence_cutoff": 45.0,
}

def _extract_confidence_numeric(row_dict: dict) -> Optional[float]:
    """Helper to extract a numeric confidence score (0-100) from a tracking row or snapshot."""
    if not isinstance(row_dict, dict):
        return None

    def _find_in(d: dict):
        if not isinstance(d, dict):
            return None
        for k in ("confidence_score", "confidence", "confidence_pct", "recovery_score", "votes"):
            if k in d and d[k] is not None:
                v = d[k]
                if str(v).strip() not in ("", "None", "nan", "--", "—"):
                    return v
        if "score" in d and d["score"] is not None:
            v = d["score"]
            if str(v).strip() not in ("", "None", "nan", "--", "—"):
                try:
                    return abs(float(v))
                except Exception:
                    pass
        if "pop_pct" in d and d["pop_pct"] is not None:
            v = d["pop_pct"]
            if str(v).strip() not in ("", "None", "nan", "--", "—"):
                return v
        return None

    raw = _find_in(row_dict)

    if raw is None and row_dict.get("snapshot"):
        raw = _find_in(row_dict.get("snapshot"))

    if raw is None and row_dict.get("recommendation_snapshot"):
        snap_raw = row_dict["recommendation_snapshot"]
        try:
            snap = json.loads(snap_raw) if isinstance(snap_raw, str) else snap_raw
            if isinstance(snap, dict):
                inner = snap.get("snapshot")
                raw = _find_in(inner) or _find_in(snap)
        except Exception:
            pass

    if raw is None and row_dict.get("notes"):
        import re
        m = re.search(r'(\d+(?:\.\d+)?)%', str(row_dict.get("notes")))
        if m:
            raw = m.group(1)
        elif "CONFIDENCE: HIGH" in str(row_dict.get("notes")).upper():
            return 80.0
        elif "CONFIDENCE: MED" in str(row_dict.get("notes")).upper() or "CONFIDENCE: MEDIUM" in str(row_dict.get("notes")).upper():
            return 60.0
        elif "CONFIDENCE: LOW" in str(row_dict.get("notes")).upper():
            return 40.0

    if raw is None:
        notes_u = str(row_dict.get("notes") or "").upper()
        if "STRONG BUY" in notes_u or "STRONG SELL" in notes_u:
            return 75.0
        elif "BUY" in notes_u or "SELL" in notes_u:
            return 60.0
        elif "SQUARE_OFF" in notes_u:
            return 55.0
        return None

    try:
        s = str(raw).strip().upper()
        if s == "HIGH": return 80.0
        if s in ("MED", "MEDIUM"): return 60.0
        if s == "LOW": return 40.0
        v = float(s)
        if 0 < v <= 5.0: return v * 20.0
        return round(abs(v), 1)
    except Exception:
        return None

_LAST_SCAN_INFO = {
    "last_scanned_at": None,
    "status": "idle",
    "added": 0,
    "skipped": 0,
}

def get_last_scan_info() -> dict:
    return _LAST_SCAN_INFO


def _today_str() -> str:
    return _now_ist().date().isoformat()


def _now_time_str() -> str:
    return _now_ist().strftime("%I:%M %p")


def _normalize_expiry(d: Optional[str]) -> Optional[str]:
    if not d or str(d).strip() in ("--", "-", "", "None", "nan", "—"):
        return None
    d_str = str(d).strip()[:11].strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d/%m/%Y", "%Y/%m/%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(d_str, fmt).date().isoformat()
        except Exception:
            pass
    if len(d_str) >= 10 and d_str[4] == '-' and d_str[7] == '-':
        return d_str[:10]
    return d_str


# ---------------------------------------------------------------------------
# User Settings Helpers
# ---------------------------------------------------------------------------

def get_user_tracking_settings(user_id: int, db: Session) -> dict:
    """Fetch user settings with fallback to defaults."""
    row = db.execute(
        text("SELECT * FROM user_tracking_settings WHERE user_id = :uid"),
        {"uid": user_id}
    ).fetchone()
    if row:
        d = dict(row._mapping)
        return {
            "user_id": user_id,
            "fno_target_profit": float(d.get("fno_target_profit") or DEFAULT_SETTINGS["fno_target_profit"]),
            "fno_stop_loss": float(d.get("fno_stop_loss") or DEFAULT_SETTINGS["fno_stop_loss"]),
            "equity_target_roi": float(d.get("equity_target_roi") or DEFAULT_SETTINGS["equity_target_roi"]),
            "equity_stop_loss_roi": float(d.get("equity_stop_loss_roi") or DEFAULT_SETTINGS["equity_stop_loss_roi"]),
            "min_confidence_cutoff": float(d.get("min_confidence_cutoff") or DEFAULT_SETTINGS["min_confidence_cutoff"]),
        }
    return {
        "user_id": user_id,
        "fno_target_profit": DEFAULT_SETTINGS["fno_target_profit"],
        "fno_stop_loss": DEFAULT_SETTINGS["fno_stop_loss"],
        "equity_target_roi": DEFAULT_SETTINGS["equity_target_roi"],
        "equity_stop_loss_roi": DEFAULT_SETTINGS["equity_stop_loss_roi"],
        "min_confidence_cutoff": DEFAULT_SETTINGS["min_confidence_cutoff"],
    }


def save_user_tracking_settings(user_id: int, settings: dict, db: Session) -> dict:
    """Save or update user custom tracking thresholds."""
    fno_tp = float(settings.get("fno_target_profit", DEFAULT_SETTINGS["fno_target_profit"]))
    fno_sl = float(settings.get("fno_stop_loss", DEFAULT_SETTINGS["fno_stop_loss"]))
    eq_tp = float(settings.get("equity_target_roi", DEFAULT_SETTINGS["equity_target_roi"]))
    eq_sl = float(settings.get("equity_stop_loss_roi", DEFAULT_SETTINGS["equity_stop_loss_roi"]))
    min_conf = float(settings.get("min_confidence_cutoff", DEFAULT_SETTINGS["min_confidence_cutoff"]))

    db.execute(text("""
        INSERT INTO user_tracking_settings
            (user_id, fno_target_profit, fno_stop_loss, equity_target_roi, equity_stop_loss_roi, min_confidence_cutoff)
        VALUES
            (:uid, :ftp, :fsl, :etp, :esl, :mconf)
        ON DUPLICATE KEY UPDATE
            fno_target_profit = VALUES(fno_target_profit),
            fno_stop_loss = VALUES(fno_stop_loss),
            equity_target_roi = VALUES(equity_target_roi),
            equity_stop_loss_roi = VALUES(equity_stop_loss_roi),
            min_confidence_cutoff = VALUES(min_confidence_cutoff)
    """), {
        "uid": user_id, "ftp": fno_tp, "fsl": fno_sl, "etp": eq_tp, "esl": eq_sl, "mconf": min_conf
    })
    db.commit()
    return get_user_tracking_settings(user_id, db)



# ---------------------------------------------------------------------------
# Ingestion & Deduplication
# ---------------------------------------------------------------------------

def auto_sync_recommendations(
    user_id: int,
    recommendations: List[dict],
    source_strategy: str,
    db: Session,
    tracking_mode: str = "AUTO"
) -> Tuple[int, int]:
    """
    Ingest a batch of recommendations for a user.
    Skips duplicate contracts if an active OPEN trade already exists
    with the exact same symbol, instrument_type, strike, and expiry.

    Returns:
        (added_count, skipped_count)
    """
    today_iso = _today_str()
    current_time = _now_time_str()
    added_count = 0
    skipped_count = 0

    for item in recommendations:
        symbol = str(item.get("symbol") or item.get("canonical_symbol") or "").upper().strip()
        if not symbol:
            continue

        itype = str(item.get("instrument_type") or "EQ").upper().strip()
        trade_type = str(item.get("trade_type") or "BUY").upper().strip()
        strike_price = float(item.get("strike_price") or item.get("strike") or 0.0)
        expiry_raw = item.get("expiry_date") or item.get("expiry") or item.get("nearest_expiry") or None
        expiry_date = _normalize_expiry(expiry_raw)

        entry_price = float(item.get("entry_price") or item.get("premium") or item.get("spot_price") or 0.0)
        quantity = float(item.get("quantity") or item.get("qty") or item.get("lot_size") or 0.0)
        lot_size = int(item.get("lot_size") or 0)
        if quantity <= 0:
            quantity = float(lot_size) if lot_size > 0 else 1.0

        # Strict validation: reject non-positive entry prices or invalid F&O contracts
        if entry_price <= 0:
            skipped_count += 1
            continue

        if itype in ("CE", "PE") and strike_price <= 0:
            skipped_count += 1
            continue

        if itype in ("CE", "PE", "FUT") and not expiry_date:
            skipped_count += 1
            continue

        # Validate expiry for F&O: do not track expired contracts
        if itype in ("CE", "PE", "FUT") and expiry_date:
            try:
                if len(expiry_date) == 10 and expiry_date < today_iso:
                    skipped_count += 1
                    continue
            except Exception:
                pass

        # Strict Entry Gatekeeper: reject if confidence < user-configured cutoff (default 45%)
        raw_conf = _extract_confidence_numeric(item)
        if raw_conf is None and item.get("snapshot"):
            snap = item.get("snapshot")
            if isinstance(snap, dict):
                raw_conf = _extract_confidence_numeric(snap)

        user_settings = get_user_tracking_settings(user_id, db)
        min_cutoff = float(user_settings.get("min_confidence_cutoff", DEFAULT_SETTINGS["min_confidence_cutoff"]))

        if raw_conf is not None and raw_conf < min_cutoff:
            logger.info(f"[AutoTracker Gatekeeper] Skipping {symbol} {itype} (Confidence {raw_conf:.1f}% < cutoff {min_cutoff:.0f}%)")
            skipped_count += 1
            continue

        # Deduplication check against active OPEN trades
        existing = db.execute(text("""
            SELECT id FROM recommendation_tracking
            WHERE user_id = :uid
              AND UPPER(symbol) = :sym
              AND UPPER(instrument_type) = :itype
              AND ABS(strike_price - :strike) < 0.01
              AND (
                  (expiry_date IS NULL AND :expiry IS NULL)
                  OR expiry_date = :expiry
              )
              AND status = 'OPEN'
            LIMIT 1
        """), {
            "uid": user_id,
            "sym": symbol,
            "itype": itype,
            "strike": strike_price,
            "expiry": expiry_date,
        }).fetchone()

        if existing:
            # Duplicate found -> do not overwrite original entry price & time
            skipped_count += 1
            continue

        snapshot_json = json.dumps(item)
        note_str = item.get("notes") or f"[Auto-Tracked: {source_strategy}]"

        db.execute(text("""
            INSERT INTO recommendation_tracking
                (user_id, tracking_mode, source_strategy, recommendation_snapshot,
                 symbol, instrument_type, trade_type, strike_price, expiry_date,
                 entry_date, entry_time, entry_price, quantity, lot_size, notes, status)
            VALUES
                (:uid, :mode, :src, :snap,
                 :sym, :itype, :ttype, :strike, :expiry,
                 :edate, :etime, :eprice, :qty, :lot, :notes, 'OPEN')
        """), {
            "uid": user_id,
            "mode": tracking_mode,
            "src": source_strategy,
            "snap": snapshot_json,
            "sym": symbol,
            "itype": itype,
            "ttype": trade_type,
            "strike": strike_price,
            "expiry": expiry_date,
            "edate": today_iso,
            "etime": current_time,
            "eprice": entry_price,
            "qty": quantity,
            "lot": lot_size,
            "notes": note_str,
        })
        added_count += 1

    if added_count > 0:
        db.commit()

    return added_count, skipped_count


# ---------------------------------------------------------------------------
# Scheduled Scan for all Users
# ---------------------------------------------------------------------------

def run_scheduled_recommendation_scan() -> dict:
    """
    Executes the scheduled recommendation scan across all registered users.
    Called at 11:00 AM, 12:00 PM, 1:00 PM, 2:00 PM IST on trading days.
    """
    now = _now_ist()
    if is_market_holiday(now.date()):
        logger.info(f"[AutoTracker] Market closed or holiday on {now.date()}. Scan skipped.")
        return {"status": "skipped", "reason": f"Market holiday or weekend ({now.date()})"}

    logger.info(f"[AutoTracker] Starting scheduled scan at {now.strftime('%Y-%m-%d %I:%M %p')}")
    db = SessionLocal()
    total_added = 0
    total_skipped = 0
    users_processed = 0

    try:
        user_rows = db.execute(text("SELECT id FROM users ORDER BY id ASC")).fetchall()
        for u in user_rows:
            uid = u.id
            users_processed += 1
            try:
                # 1. Covered Call & New PE from Signal Generator
                analyst_report = signal_generator.get_analyst_report(uid)
                cc_items = []
                pe_items = []
                for row in analyst_report:
                    sig = row.get("signal", "")
                    cc_conf = _extract_confidence_numeric(row) or 75.0
                    pe_conf = _extract_confidence_numeric(row) or 70.0
                    if sig == "SELL_CE" and row.get("ce_strike") and row.get("ce_premium", 0) > 0:
                        cc_items.append({
                            "symbol": row["symbol"],
                            "canonical_symbol": row.get("canonical_symbol"),
                            "instrument_type": "CE",
                            "trade_type": "SELL",
                            "strike_price": float(row["ce_strike"]),
                            "expiry_date": row.get("nearest_expiry"),
                            "entry_price": float(row["ce_premium"]),
                            "quantity": float(row.get("lot_size") or 1),
                            "lot_size": int(row.get("lot_size") or 0),
                            "confidence_score": cc_conf,
                            "confidence": cc_conf,
                            "notes": f"[Covered Call] Confidence: {cc_conf:.0f}% | Spot: {row.get('spot_price')}",
                            "snapshot": row
                        })
                    elif sig == "SELL_PE" and row.get("pe_strike") and row.get("pe_premium", 0) > 0:
                        pe_items.append({
                            "symbol": row["symbol"],
                            "canonical_symbol": row.get("canonical_symbol"),
                            "instrument_type": "PE",
                            "trade_type": "SELL",
                            "strike_price": float(row["pe_strike"]),
                            "expiry_date": row.get("nearest_expiry"),
                            "entry_price": float(row["pe_premium"]),
                            "quantity": float(row.get("lot_size") or 1),
                            "lot_size": int(row.get("lot_size") or 0),
                            "confidence_score": pe_conf,
                            "confidence": pe_conf,
                            "notes": f"[New Position PE] Confidence: {pe_conf:.0f}% | Spot: {row.get('spot_price')}",
                            "snapshot": row
                        })

                if cc_items:
                    a, s = auto_sync_recommendations(uid, cc_items, "covered_call", db, tracking_mode="AUTO")
                    total_added += a
                    total_skipped += s

                if pe_items:
                    a, s = auto_sync_recommendations(uid, pe_items, "new_pe", db, tracking_mode="AUTO")
                    total_added += a
                    total_skipped += s

                # 2. Wishlist Setups (>= cutoff)
                try:
                    from backend.services.wishlist_service import get_wishlist_analysis
                    wl_analysis = get_wishlist_analysis(uid)
                    wl_items = []
                    for item in wl_analysis:
                        conf = float(item.get("confidence_score") or item.get("confidence") or 0.0)
                        if conf >= 45.0:
                            sym = item.get("symbol")
                            ltp = float(item.get("ltp") or 0.0)
                            if sym and ltp > 0:
                                wl_items.append({
                                    "symbol": sym,
                                    "canonical_symbol": item.get("canonical_symbol") or sym,
                                    "instrument_type": "EQ",
                                    "trade_type": "BUY",
                                    "strike_price": 0.0,
                                    "expiry_date": None,
                                    "entry_price": ltp,
                                    "quantity": 1.0,
                                    "lot_size": 1,
                                    "confidence_score": conf,
                                    "notes": f"[Wishlist] Confidence: {conf:.0f}% | Spot: ₹{ltp:,.2f}",
                                    "snapshot": item
                                })
                    if wl_items:
                        a, s = auto_sync_recommendations(uid, wl_items, "wishlist", db, tracking_mode="AUTO")
                        total_added += a
                        total_skipped += s
                except Exception as wle:
                    logger.error(f"[AutoTracker] Wishlist scan error for user {uid}: {wle}")

                # 3. 5% Daily Intraday
                try:
                    from backend.services.intraday_5pct_service import get_5pct_analysis
                    pct_analysis = get_5pct_analysis(uid)
                    pct_items = []
                    for row in pct_analysis:
                        c_score = float(row.get("confidence_score") or 0.0)
                        if c_score >= 45.0:
                            sym = row.get("symbol")
                            instr = str(row.get("suggested_instrument") or "F&O")
                            direction = str(row.get("direction") or "BULLISH")
                            if instr == "Equity":
                                itype, ttype = "EQ", "BUY"
                                entry_px = float(row.get("current_ltp") or row.get("ltp") or 0.0)
                                strike_px = 0.0
                                exp_date = None
                                qty = float(row.get("lot_size") or 100.0)
                            else:
                                itype = str(row.get("fno_instrument_type") or ("PE" if direction == "BULLISH" else "CE")).upper()
                                ttype = "SELL"
                                entry_px = float(row.get("fno_premium") or row.get("premium") or 0.0)
                                strike_px = float(row.get("fno_strike") or row.get("strike") or 0.0)
                                exp_date = row.get("fno_expiry") or row.get("expiry")
                                qty = float(row.get("lot_size") or 1.0)
                            if entry_px > 0 and (itype == "EQ" or strike_px > 0):
                                pct_items.append({
                                    "symbol": sym,
                                    "instrument_type": itype,
                                    "trade_type": ttype,
                                    "strike_price": strike_px,
                                    "expiry_date": exp_date,
                                    "entry_price": entry_px,
                                    "quantity": qty,
                                    "lot_size": int(row.get("lot_size") or 0),
                                    "confidence_score": c_score,
                                    "notes": f"[5% Intraday] Confidence: {c_score:.0f}% | {direction}",
                                    "snapshot": row
                                })
                    if pct_items:
                        a, s = auto_sync_recommendations(uid, pct_items, "5pct", db, tracking_mode="AUTO")
                        total_added += a
                        total_skipped += s
                except Exception as pcte:
                    logger.error(f"[AutoTracker] 5% Intraday scan error for user {uid}: {pcte}")

                # 4. Loss Recovery (Cost-Basis Repair)
                try:
                    from backend.services.loss_recovery_service import LossRecoveryService
                    lr_rows = LossRecoveryService.process_loss_recovery(uid)
                    lr_items = []
                    for row in lr_rows:
                        verdict = str(row.get("verdict") or "")
                        sym = row.get("symbol")
                        if "SELL_PE" in verdict: itype, ttype = "PE", "SELL"
                        elif "SELL_CE" in verdict: itype, ttype = "CE", "SELL"
                        else: itype, ttype = "EQ", "SELL"
                        stk = float(row.get("strike") or row.get("ce_strike") or row.get("pe_strike") or 0.0)
                        prm = float(row.get("premium") or row.get("ce_premium") or row.get("pe_premium") or 0.0)
                        exp = row.get("expiry")
                        lot = int(row.get("lot_size") or 1)
                        conf = _extract_confidence_numeric(row) or 60.0
                        if prm > 0 and (itype == "EQ" or stk > 0):
                            lr_items.append({
                                "symbol": sym,
                                "instrument_type": itype,
                                "trade_type": ttype,
                                "strike_price": stk,
                                "expiry_date": exp,
                                "entry_price": prm,
                                "quantity": float(lot),
                                "lot_size": lot,
                                "confidence_score": conf,
                                "confidence": conf,
                                "notes": f"[Loss Recovery] {verdict} | Confidence: {conf:.0f}%",
                                "snapshot": row
                            })
                    if lr_items:
                        a, s = auto_sync_recommendations(uid, lr_items, "loss_recovery", db, tracking_mode="AUTO")
                        total_added += a
                        total_skipped += s
                except Exception as lre:
                    logger.error(f"[AutoTracker] Loss Recovery scan error for user {uid}: {lre}")

                # 5. Market Screener
                try:
                    from backend.services.screener_service import ScreenerService
                    scr_rows = ScreenerService.get_screened_stocks(uid)
                    scr_items = []
                    for row in scr_rows:
                        sig = str(row.get("signal") or "BUY")
                        sym = row.get("symbol")
                        ltp = float(row.get("ltp") or 0.0)
                        conf = _extract_confidence_numeric(row) or 55.0
                        if ltp > 0:
                            scr_items.append({
                                "symbol": sym,
                                "instrument_type": "EQ",
                                "trade_type": "BUY" if "BUY" in sig else "SELL",
                                "strike_price": 0.0,
                                "expiry_date": None,
                                "entry_price": ltp,
                                "quantity": 100.0,
                                "lot_size": 1,
                                "confidence_score": conf,
                                "confidence": conf,
                                "notes": f"[Screener] {sig} | Confidence: {conf:.0f}%",
                                "snapshot": row
                            })
                    if scr_items:
                        a, s = auto_sync_recommendations(uid, scr_items, "screener", db, tracking_mode="AUTO")
                        total_added += a
                        total_skipped += s
                except Exception as scre:
                    logger.error(f"[AutoTracker] Screener scan error for user {uid}: {scre}")

            except Exception as ue:
                logger.error(f"[AutoTracker] Error generating recommendations for user {uid}: {ue}")

        res_info = {
            "status": "success",
            "users_processed": users_processed,
            "added": total_added,
            "skipped": total_skipped,
            "scanned_at": now.strftime("%Y-%m-%d %I:%M %p"),
            "scanned_at_iso": now.isoformat()
        }
        _LAST_SCAN_INFO.update(res_info)
        logger.info(f"[AutoTracker] Scan complete: processed {users_processed} users, added {total_added}, skipped {total_skipped} duplicates.")
        return res_info
    finally:
        db.close()



# ---------------------------------------------------------------------------
# Auto-Exit Rules Monitor
# ---------------------------------------------------------------------------

def run_exit_rules_monitor() -> dict:
    """
    Checks all OPEN trades across all users:
    - F&O Target Profit: closes if unrealized P&L >= user threshold (default +Rs 10,000)
    - F&O Stop-Loss: closes if unrealized P&L <= user threshold (default -Rs 5,000)
    - F&O Expiry: closes at 3:30 PM on expiry day (settles OTM to 0, ITM to intrinsic)
    - Equity Target ROI: closes if ROI >= user threshold (default +10%)
    - Equity Stop-Loss ROI: closes if ROI <= user threshold (default -5%)
    """
    now = _now_ist()
    today_iso = now.date().isoformat()
    is_post_close = (now.hour > 15) or (now.hour == 15 and now.minute >= 30)

    db = SessionLocal()
    closed_count = 0
    expired_count = 0

    try:
        # Load all OPEN trades
        rows = db.execute(text("SELECT * FROM recommendation_tracking WHERE status = 'OPEN'")).fetchall()
        if not rows:
            return {"status": "success", "closed": 0, "expired": 0, "open_checked": 0}

        # Cache user settings
        user_settings_cache = {}
        for r in rows:
            uid = r.user_id
            if uid not in user_settings_cache:
                user_settings_cache[uid] = get_user_tracking_settings(uid, db)

        # Collect symbols for live spot price lookup
        eq_symbols = list({r.symbol.upper() for r in rows if (r.instrument_type or "EQ").upper() == "EQ"})
        eq_spot_map = market_data.get_current_prices(eq_symbols) if eq_symbols else {}

        for r in rows:
            d = dict(r._mapping)
            tid = d["id"]
            uid = d["user_id"]
            itype = (d.get("instrument_type") or "EQ").upper()
            ttype = (d.get("trade_type") or "BUY").upper()
            entry_px = float(d.get("entry_price") or 0.0)
            qty = float(d.get("quantity") or 0.0)
            symbol = d["symbol"].upper()
            strike = float(d.get("strike_price") or 0.0)
            expiry = d.get("expiry_date")
            ust = user_settings_cache.get(uid, DEFAULT_SETTINGS)

            # ---------------------------------------------------------------
            # A. Equity Checks (ROI Target +10%, Stop-Loss -5%)
            # ---------------------------------------------------------------
            if itype == "EQ":
                current_px = eq_spot_map.get(symbol, 0.0)
                if current_px <= 0 or entry_px <= 0:
                    continue

                roi_pct = round(((current_px - entry_px) / entry_px) * 100.0, 2)
                pnl = round((current_px - entry_px) * qty, 2)

                target_roi = ust.get("equity_target_roi", 10.0)
                sl_roi = ust.get("equity_stop_loss_roi", -5.0)

                if roi_pct >= target_roi:
                    reason = f"Target Hit (+{roi_pct}% ROI)"
                    db.execute(text("""
                        UPDATE recommendation_tracking
                        SET status='CLOSED', close_date=:cdate, close_price=:cpx,
                            realized_pnl=:pnl, exit_reason=:reason, strategy_correct=1,
                            notes=CONCAT(IFNULL(notes,''), ' [Auto-Closed: ', :reason, ']')
                        WHERE id=:id
                    """), {"cdate": today_iso, "cpx": current_px, "pnl": pnl, "reason": reason, "id": tid})
                    closed_count += 1

                elif roi_pct <= sl_roi:
                    reason = f"Stop Loss Hit ({roi_pct}% ROI)"
                    db.execute(text("""
                        UPDATE recommendation_tracking
                        SET status='CLOSED', close_date=:cdate, close_price=:cpx,
                            realized_pnl=:pnl, exit_reason=:reason, strategy_correct=0,
                            notes=CONCAT(IFNULL(notes,''), ' [Auto-Closed: ', :reason, ']')
                        WHERE id=:id
                    """), {"cdate": today_iso, "cpx": current_px, "pnl": pnl, "reason": reason, "id": tid})
                    closed_count += 1

            # ---------------------------------------------------------------
            # B. F&O Checks (P&L Target +Rs 10,000, Stop-Loss -Rs 5,000, Expiry)
            # ---------------------------------------------------------------
            elif itype in ("CE", "PE", "FUT"):
                # 1. Expiry Check
                is_expired_day = False
                norm_exp = _normalize_expiry(expiry)
                if norm_exp:
                    if norm_exp < today_iso:
                        is_expired_day = True
                    elif norm_exp == today_iso and is_post_close:
                        is_expired_day = True

                if is_expired_day:
                    # Settle contract
                    spot_px = eq_spot_map.get(symbol, 0.0)
                    if spot_px <= 0:
                        spot_res = market_data.get_current_prices([symbol])
                        spot_px = spot_res.get(symbol, entry_px)

                    if itype == "CE":
                        intrinsic = max(0.0, spot_px - strike)
                    elif itype == "PE":
                        intrinsic = max(0.0, strike - spot_px)
                    else: # FUT
                        intrinsic = spot_px

                    close_px = round(intrinsic, 2)
                    if ttype == "SELL":
                        pnl = round((entry_px - close_px) * qty, 2)
                    else:
                        pnl = round((close_px - entry_px) * qty, 2)

                    reason = "Expired OTM (Worthless)" if close_px == 0 else f"Expired ITM (Settled at {close_px})"
                    correct = 1 if pnl > 0 else 0

                    db.execute(text("""
                        UPDATE recommendation_tracking
                        SET status='EXPIRED', close_date=:cdate, close_price=:cpx,
                            realized_pnl=:pnl, exit_reason=:reason, strategy_correct=:corr,
                            notes=CONCAT(IFNULL(notes,''), ' [Auto-Expired on ', :cdate, ': ', :reason, ']')
                        WHERE id=:id
                    """), {"cdate": today_iso, "cpx": close_px, "pnl": pnl, "reason": reason, "corr": correct, "id": tid})
                    expired_count += 1
                    continue

                # 2. Live P&L Check for Target / Stop-Loss
                # For options, fetch option current price
                opt_info = market_data.get_option_chain_info(symbol) or {}
                current_opt_px = None
                if itype == "CE" and opt_info.get("ce_premium"):
                    current_opt_px = float(opt_info["ce_premium"])
                elif itype == "PE" and opt_info.get("pe_premium"):
                    current_opt_px = float(opt_info["pe_premium"])

                if current_opt_px is None or current_opt_px <= 0:
                    continue

                if ttype == "SELL":
                    unrealized_pnl = round((entry_px - current_opt_px) * qty, 2)
                else:
                    unrealized_pnl = round((current_opt_px - entry_px) * qty, 2)

                fno_target = ust.get("fno_target_profit", 10000.0)
                fno_sl = ust.get("fno_stop_loss", -5000.0)

                if unrealized_pnl >= fno_target:
                    reason = f"Target Hit (+Rs {int(unrealized_pnl):,})"
                    db.execute(text("""
                        UPDATE recommendation_tracking
                        SET status='CLOSED', close_date=:cdate, close_price=:cpx,
                            realized_pnl=:pnl, exit_reason=:reason, strategy_correct=1,
                            notes=CONCAT(IFNULL(notes,''), ' [Auto-Closed: ', :reason, ']')
                        WHERE id=:id
                    """), {"cdate": today_iso, "cpx": current_opt_px, "pnl": unrealized_pnl, "reason": reason, "id": tid})
                    closed_count += 1

                elif unrealized_pnl <= fno_sl:
                    reason = f"Stop Loss Hit (-Rs {abs(int(unrealized_pnl)):,})"
                    db.execute(text("""
                        UPDATE recommendation_tracking
                        SET status='CLOSED', close_date=:cdate, close_price=:cpx,
                            realized_pnl=:pnl, exit_reason=:reason, strategy_correct=0,
                            notes=CONCAT(IFNULL(notes,''), ' [Auto-Closed: ', :reason, ']')
                        WHERE id=:id
                    """), {"cdate": today_iso, "cpx": current_opt_px, "pnl": unrealized_pnl, "reason": reason, "id": tid})
                    closed_count += 1
                    continue

            # ---------------------------------------------------------------
            # C. Confidence Downgrade Check (< min_confidence_cutoff, default 45%)
            # ---------------------------------------------------------------
            min_conf_cutoff = float(ust.get("min_confidence_cutoff", DEFAULT_SETTINGS["min_confidence_cutoff"]))
            src_strat = (d.get("source_strategy") or "").lower()
            current_conf = None

            try:
                if src_strat == "wishlist":
                    from backend.services.wishlist_service import get_wishlist_analysis
                    wl_res = get_wishlist_analysis(uid)
                    for item in wl_res:
                        if item.get("symbol", "").upper() == symbol:
                            current_conf = float(item.get("confidence_score") or item.get("confidence") or 0.0)
                            break
                elif src_strat in ("covered_call", "new_pe"):
                    analyst_report = signal_generator.get_analyst_report(uid)
                    for row in analyst_report:
                        if row.get("symbol", "").upper() == symbol:
                            current_conf = float(row.get("confidence") or 0.0)
                            break
                elif src_strat == "5pct":
                    from backend.services.intraday_5pct_service import get_5pct_analysis
                    pct_res = get_5pct_analysis(uid, custom_symbols=[symbol])
                    for row in pct_res:
                        if row.get("symbol", "").upper() == symbol:
                            current_conf = float(row.get("confidence_score") or 0.0)
                            break
                elif src_strat == "loss_recovery":
                    from backend.services.loss_recovery_service import LossRecoveryService
                    lr_res = LossRecoveryService.process_loss_recovery(uid)
                    for row in lr_res:
                        if row.get("symbol", "").upper() == symbol:
                            current_conf = float(row.get("confidence_score") or row.get("confidence") or 60.0)
                            break
                elif src_strat == "screener":
                    from backend.services.screener_service import ScreenerService
                    scr_res = ScreenerService.get_screened_stocks(uid)
                    for row in scr_res:
                        if row.get("symbol", "").upper() == symbol:
                            current_conf = float(row.get("confidence_score") or row.get("confidence") or 55.0)
                            break
            except Exception as conf_err:
                logger.debug(f"[AutoTracker] Confidence check error for {symbol}: {conf_err}")

            # If live confidence engine was unavailable or neutral, check stored entry confidence
            if current_conf is None:
                current_conf = _extract_confidence_numeric(d)

            if current_conf is not None and current_conf < min_conf_cutoff:
                current_px = eq_spot_map.get(symbol, entry_px)
                pnl = round((current_px - entry_px) * qty, 2) if ttype == "BUY" else round((entry_px - current_px) * qty, 2)
                reason = f"Confidence Downgraded ({current_conf:.1f}% < {min_conf_cutoff:.0f}%)"

                db.execute(text("""
                    UPDATE recommendation_tracking
                    SET status='CLOSED', close_date=:cdate, close_price=:cpx,
                        realized_pnl=:pnl, exit_reason=:reason, strategy_correct=0,
                        notes=CONCAT(IFNULL(notes,''), ' [Auto-Closed: ', :reason, ']')
                    WHERE id=:id
                """), {"cdate": today_iso, "cpx": current_px, "pnl": pnl, "reason": reason, "id": tid})
                closed_count += 1
                continue

        if closed_count > 0 or expired_count > 0:
            db.commit()

        return {
            "status": "success",
            "open_checked": len(rows),
            "closed": closed_count,
            "expired": expired_count,
            "checked_at": now.isoformat()
        }
    except Exception as e:
        db.rollback()
        logger.error(f"[AutoTracker] Exit monitor error: {e}")
        return {"status": "error", "message": str(e)}
    finally:
        db.close()


# ---------------------------------------------------------------------------
# DB-Only Exit Sweep (24x7, no live prices required)
# ---------------------------------------------------------------------------

def run_db_only_exit_sweep() -> dict:
    """
    Fast sweep using ONLY data already in the database — no live broker API calls.
    Safe to call at any time: server startup, manual trade add, every 5 minutes.

    Handles three cases for every OPEN trade:
    1. EXPIRED: F&O whose expiry_date < today (past-dated / backtest entries that were
       never cleaned up). Settles OTM at 0, FUT at entry price.
    2. CLOSED by stored P&L: If realized_pnl is already populated in the row (filled
       during a previous live-price run) and breaches the user's profit target or
       stop-loss, marks CLOSED immediately without re-fetching prices.
    3. CLOSED by stored confidence: Reads the confidence % from the 'notes' column
       (stored at entry time as "Confidence: XX%"). If below user cutoff, marks CLOSED.
    """
    import re as _re
    now = _now_ist()
    today_iso = now.date().isoformat()

    db = SessionLocal()
    closed_count = 0
    expired_count = 0

    try:
        rows = db.execute(text("SELECT * FROM recommendation_tracking WHERE status = 'OPEN'")).fetchall()
        if not rows:
            return {"status": "success", "closed": 0, "expired": 0, "swept": 0}

        # Cache user settings per user_id
        user_settings_cache: dict = {}
        for r in rows:
            uid = r.user_id
            if uid not in user_settings_cache:
                user_settings_cache[uid] = get_user_tracking_settings(uid, db)

        for r in rows:
            d = dict(r._mapping)
            tid = d["id"]
            uid = d["user_id"]
            itype = (d.get("instrument_type") or "EQ").upper()
            ttype = (d.get("trade_type") or "BUY").upper()
            entry_px = float(d.get("entry_price") or 0.0)
            qty = float(d.get("quantity") or 0.0)
            expiry = d.get("expiry_date")
            ust = user_settings_cache.get(uid, DEFAULT_SETTINGS)
            notes_str = str(d.get("notes") or "")

            acted = False

            # ----------------------------------------------------------------
            # 1. EXPIRY CHECK — F&O only, expiry_date < today (past-dated)
            # ----------------------------------------------------------------
            if itype in ("CE", "PE", "FUT") and expiry:
                norm_exp = _normalize_expiry(expiry)
                if norm_exp and norm_exp < today_iso:
                    # Settle without live prices:
                    # Options: assume worthless (OTM = 0, conservative).
                    # FUT: use entry price as close (0 P&L; better than leaving open).
                    if itype == "FUT":
                        close_px = entry_px
                        pnl = 0.0
                    else:
                        # SELL options: full premium captured (OTM assumption)
                        # BUY options: full premium lost
                        close_px = 0.0
                        pnl = round(entry_px * qty, 2) if ttype == "SELL" else round(-entry_px * qty, 2)
                    correct = 1 if pnl > 0 else 0
                    reason = f"Expired (past expiry {norm_exp})"
                    db.execute(text("""
                        UPDATE recommendation_tracking
                        SET status='EXPIRED', close_date=:cdate, close_price=:cpx,
                            realized_pnl=:pnl, exit_reason=:reason, strategy_correct=:corr,
                            notes=CONCAT(IFNULL(notes,''), ' [DB-Sweep Expired: ', :norm_exp, ']')
                        WHERE id=:id
                    """), {"cdate": today_iso, "cpx": close_px, "pnl": pnl,
                           "reason": reason, "corr": correct, "norm_exp": norm_exp, "id": tid})
                    expired_count += 1
                    acted = True

            if acted:
                continue

            # ----------------------------------------------------------------
            # 2. STORED P&L CHECK — if realized_pnl already in DB, check thresholds
            # ----------------------------------------------------------------
            stored_pnl = d.get("realized_pnl")
            if stored_pnl is not None:
                try:
                    stored_pnl_f = float(stored_pnl)
                except Exception:
                    stored_pnl_f = None

                if stored_pnl_f is not None and entry_px > 0:
                    if itype == "EQ":
                        # Convert stored P&L back to ROI%
                        roi_pct = round((stored_pnl_f / (entry_px * qty)) * 100.0, 2) if qty > 0 else 0.0
                        target_roi = ust.get("equity_target_roi", DEFAULT_SETTINGS["equity_target_roi"])
                        sl_roi = ust.get("equity_stop_loss_roi", DEFAULT_SETTINGS["equity_stop_loss_roi"])
                        if roi_pct >= target_roi:
                            reason = f"Target Hit (+{roi_pct}% ROI) [stored P&L]"
                            db.execute(text("""
                                UPDATE recommendation_tracking
                                SET status='CLOSED', close_date=:cdate,
                                    exit_reason=:reason, strategy_correct=1,
                                    notes=CONCAT(IFNULL(notes,''), ' [DB-Sweep Auto-Closed: ', :reason, ']')
                                WHERE id=:id
                            """), {"cdate": today_iso, "reason": reason, "id": tid})
                            closed_count += 1
                            acted = True
                        elif roi_pct <= sl_roi:
                            reason = f"Stop Loss Hit ({roi_pct}% ROI) [stored P&L]"
                            db.execute(text("""
                                UPDATE recommendation_tracking
                                SET status='CLOSED', close_date=:cdate,
                                    exit_reason=:reason, strategy_correct=0,
                                    notes=CONCAT(IFNULL(notes,''), ' [DB-Sweep Auto-Closed: ', :reason, ']')
                                WHERE id=:id
                            """), {"cdate": today_iso, "reason": reason, "id": tid})
                            closed_count += 1
                            acted = True
                    elif itype in ("CE", "PE", "FUT"):
                        fno_target = ust.get("fno_target_profit", DEFAULT_SETTINGS["fno_target_profit"])
                        fno_sl = ust.get("fno_stop_loss", DEFAULT_SETTINGS["fno_stop_loss"])
                        if stored_pnl_f >= fno_target:
                            reason = f"Target Hit (+Rs {int(stored_pnl_f):,}) [stored P&L]"
                            db.execute(text("""
                                UPDATE recommendation_tracking
                                SET status='CLOSED', close_date=:cdate,
                                    exit_reason=:reason, strategy_correct=1,
                                    notes=CONCAT(IFNULL(notes,''), ' [DB-Sweep Auto-Closed: ', :reason, ']')
                                WHERE id=:id
                            """), {"cdate": today_iso, "reason": reason, "id": tid})
                            closed_count += 1
                            acted = True
                        elif stored_pnl_f <= fno_sl:
                            reason = f"Stop Loss Hit (-Rs {abs(int(stored_pnl_f)):,}) [stored P&L]"
                            db.execute(text("""
                                UPDATE recommendation_tracking
                                SET status='CLOSED', close_date=:cdate,
                                    exit_reason=:reason, strategy_correct=0,
                                    notes=CONCAT(IFNULL(notes,''), ' [DB-Sweep Auto-Closed: ', :reason, ']')
                                WHERE id=:id
                            """), {"cdate": today_iso, "reason": reason, "id": tid})
                            closed_count += 1
                            acted = True

            if acted:
                continue

            # ----------------------------------------------------------------
            # 3. STORED CONFIDENCE CHECK — read from notes column (no API call)
            # ----------------------------------------------------------------
            min_cutoff = float(ust.get("min_confidence_cutoff", DEFAULT_SETTINGS["min_confidence_cutoff"]))
            src_strat = (d.get("source_strategy") or "manual").lower()

            # Only apply confidence cutoff to algorithmic strategies, not pure manual
            if src_strat != "manual":
                stored_conf: Optional[float] = None

                # Try to extract from notes first (fastest, no API)
                m = _re.search(r'Confidence:\s*(\d+(?:\.\d+)?)%', notes_str, _re.IGNORECASE)
                if m:
                    try:
                        stored_conf = float(m.group(1))
                    except Exception:
                        pass

                # Fall back to snapshot
                if stored_conf is None:
                    stored_conf = _extract_confidence_numeric(d)

                if stored_conf is not None and stored_conf < min_cutoff:
                    reason = f"Confidence Downgraded ({stored_conf:.1f}% < {min_cutoff:.0f}%)"
                    db.execute(text("""
                        UPDATE recommendation_tracking
                        SET status='CLOSED', close_date=:cdate, close_price=entry_price,
                            realized_pnl=IFNULL(realized_pnl, 0),
                            exit_reason=:reason, strategy_correct=0,
                            notes=CONCAT(IFNULL(notes,''), ' [DB-Sweep Auto-Closed: ', :reason, ']')
                        WHERE id=:id
                    """), {"cdate": today_iso, "reason": reason, "id": tid})
                    closed_count += 1

        if closed_count > 0 or expired_count > 0:
            db.commit()

        result = {
            "status": "success",
            "swept": len(rows),
            "closed": closed_count,
            "expired": expired_count,
            "swept_at": now.isoformat(),
        }
        logger.info(f"[DB-Sweep] Done: {len(rows)} checked, {expired_count} expired, {closed_count} closed.")
        return result

    except Exception as e:
        db.rollback()
        logger.error(f"[DB-Sweep] Error: {e}")
        return {"status": "error", "message": str(e)}
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Background Async Loop for Server
# ---------------------------------------------------------------------------

async def start_background_tracker_loop():
    """
    Continuous background loop running in FastAPI server:
    1. DB-Only Exit Sweep every 5 min — 24x7, all days.
       Expires past-dated F&O, closes by stored P&L / stored confidence.
       No live price API needed. Catches backtest/manual entries immediately.
    2. Recommendation scan hourly at 9–15 IST (Mon-Fri, non-holiday).
    3. Live-price exit rules monitor every 10 min during market hours (9:20–15:35 IST).
    4. Market-close expiry sweep at 3:35 PM IST.
    """
    import asyncio
    logger.info("[AutoTracker] Background scheduler loop initialized and active.")
    last_scan_run = None
    last_exit_run = None
    last_db_sweep_run = None  # tracks (date_str, 5-min-block) for DB sweep

    while True:
        try:
            now = _now_ist()
            d_str = now.date().isoformat()
            h = now.hour
            m = now.minute
            weekday = now.weekday()  # 0=Mon ... 4=Fri

            # ----------------------------------------------------------------
            # A. DB-Only Sweep — runs EVERY 5 minutes, any day, any hour
            # ----------------------------------------------------------------
            db_sweep_block = m // 5
            if last_db_sweep_run != (d_str, h, db_sweep_block):
                last_db_sweep_run = (d_str, h, db_sweep_block)
                logger.info(f"[DB-Sweep] Running 24x7 DB-only exit sweep at {h}:{m:02d} IST")
                await asyncio.to_thread(run_db_only_exit_sweep)

            # ----------------------------------------------------------------
            # B. Market-hours tasks (Mon-Fri only)
            # ----------------------------------------------------------------
            if weekday < 5:
                is_scan_time = (h in (9, 10, 11, 12, 13, 14, 15) and m == 0)
                is_market_hours = (h == 9 and m >= 20) or (10 <= h < 15) or (h == 15 and m <= 35)
                is_expiry_time = (h == 15 and m == 35)

                if is_scan_time or is_market_hours or is_expiry_time:
                    is_holiday = await asyncio.to_thread(is_market_holiday, now.date())
                    if not is_holiday:
                        # 1. Recommendation scan at each market hour
                        if is_scan_time:
                            if last_scan_run != (d_str, h):
                                last_scan_run = (d_str, h)
                                logger.info(f"[AutoTracker] Triggering scheduled scan for {h}:00 IST")
                                await asyncio.to_thread(run_scheduled_recommendation_scan)

                        # 2. Live-price exit monitor every 10 min during market hours
                        if is_market_hours:
                            min_block = m // 10
                            if last_exit_run != (d_str, h, min_block):
                                last_exit_run = (d_str, h, min_block)
                                logger.info(f"[AutoTracker] Running live exit rules monitor at {h}:{m:02d} IST")
                                await asyncio.to_thread(run_exit_rules_monitor)

                        # 3. Market-close expiry sweep at 3:35 PM
                        if is_expiry_time:
                            if last_scan_run != (d_str, 99):
                                last_scan_run = (d_str, 99)
                                logger.info("[AutoTracker] Running market-close expiry sweep")
                                await asyncio.to_thread(run_exit_rules_monitor)

        except Exception as e:
            logger.error(f"[AutoTracker] Loop error: {e}")

        # Sleep 25 seconds between iterations (5-min block triggers handle actual rate)
        await asyncio.sleep(25)

