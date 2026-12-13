"""
pl_reconciliation_service.py
============================
Performs 3-Way Reconciliation across:
  1. Broker Official P&L Statement (e.g. 5paisa Equity & FNO sheets)
  2. Project FIFO Realized P&L (Equity & F&O tables)
  3. Financial Ledger Statement (Exchange settlements & statutory/brokerage charges)
"""

import io
import re
import hashlib
import logging
from collections import defaultdict
from typing import Optional, Dict, Any, List
from datetime import datetime
import pandas as pd
from sqlalchemy import text as _sa_text, bindparam
from sqlalchemy.orm import Session
from backend.database import SessionLocal
from backend.parsers import fivepaisa_pl_report
from backend.parsers.date_utils import to_iso_date
from backend.services.ledger_service import get_ledger_reconciliation

logger = logging.getLogger(__name__)


def text(sql: str):
    """Wrap SQLAlchemy text() with expanding bindparams for IN clauses across MySQL and SQLite."""
    stmt = _sa_text(sql)
    if "IN :raw_candidates" in sql:
        stmt = stmt.bindparams(bindparam("raw_candidates", expanding=True))
    if "IN :isins" in sql:
        stmt = stmt.bindparams(bindparam("isins", expanding=True))
    return stmt


def _parse_dates_from_range_str(range_str: str) -> tuple[Optional[str], Optional[str]]:
    """
    Parses a string like '01/04/2025 to 31/03/2026', '2025-04-01 to 2026-03-31',
    '01 Apr 2025 to 31 Mar 2026', or 'FY 2025-26' into ('YYYY-MM-DD', 'YYYY-MM-DD').
    """
    if not range_str:
        return None, None
    try:
        m_fy = re.search(r"\bF\.?Y\.?\s*[:\-]?\s*(\d{4})\s*[-/]\s*(\d{2,4})\b", str(range_str), re.I)
        if m_fy:
            y1 = int(m_fy.group(1))
            y2_raw = m_fy.group(2)
            y2 = int(y2_raw) if len(y2_raw) == 4 else (y1 // 100) * 100 + int(y2_raw)
            if y2 < y1:
                y2 += 100
            return f"{y1:04d}-04-01", f"{y2:04d}-03-31"

        parts = re.split(r"\s+to\s+", range_str, flags=re.IGNORECASE)
        if len(parts) == 2:
            def _parse_one(p: str):
                p = p.strip().rstrip(",")
                # ISO format: 2026-04-01 or 2026/04/01 -> dayfirst MUST be False
                if re.match(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}", p):
                    return pd.to_datetime(p, dayfirst=False, errors="coerce")
                # Indian / UK / Named-month format: 01/04/2026 or 01 Apr 2025 -> dayfirst MUST be True
                return pd.to_datetime(p, dayfirst=True, errors="coerce")

            d1 = _parse_one(parts[0])
            d2 = _parse_one(parts[1])
            if pd.notna(d1) and pd.notna(d2):
                return d1.strftime("%Y-%m-%d"), d2.strftime("%Y-%m-%d")
    except Exception as e:
        logger.warning(f"Could not parse date range '{range_str}': {e}")
    return None, None


def _normalize_scrip_name(name: str) -> str:
    s = str(name or "").upper().strip()
    s = re.sub(r"\b(LIMITED|LTD\.?|CORP\.?|CORPORATION|INDIA|HOLDINGS?|INDUSTRIES?)\b", "", s, flags=re.I)
    s = re.sub(r"-(EQ|BE|SM|ST|BZ)$", "", s)
    s = re.sub(r"[^A-Z0-9]", "", s)
    return s.strip()


def _normalize_fno_underlying(und: str) -> str:
    u = str(und or "").upper().strip()
    u = re.sub(r"[^A-Z0-9]", "", u)
    if u in ("NIFTY", "NIFTY50"):
        return "NIFTY"
    if u in ("BANKNIFTY", "NIFTYBANK"):
        return "BANKNIFTY"
    if u in ("FINNIFTY", "NIFTYFINSERVICE", "NIFTYFINANCIALSERVICES"):
        return "FINNIFTY"
    if u in ("MIDCPNIFTY", "NIFTYMIDSELECT"):
        return "MIDCPNIFTY"
    return u


def _normalize_fno_contract_key(und: str, expiry: Any, itype: str, strike: Any) -> str:
    u = _normalize_fno_underlying(und)
    exp_str = ""
    if expiry:
        e = " ".join(str(expiry).strip().split())
        if re.match(r"^\d{4}-\d{2}-\d{2}\s", e):
            e = e.split(" ")[0]
        for fmt in ("%Y-%m-%d", "%d %b %Y", "%d %b %y", "%d %B %Y", "%d-%b-%y", "%d-%b-%Y", "%d-%B-%Y", "%d%b%Y", "%d%b%y", "%d/%m/%Y", "%d-%m-%Y"):
            try:
                exp_str = datetime.strptime(e, fmt).strftime("%Y-%m-%d")
                break
            except Exception:
                pass
        if not exp_str:
            exp_str = e
    t = str(itype or "").strip().upper()
    if t in ("OPT", "OPTION", "O"):
        t = ""
    try:
        s = f"{float(strike):.1f}"
    except Exception:
        s = "0.0"
    return f"{u}_{exp_str}_{t}_{s}" 


def _lot_evidence_for_hash(db, user_id: int, file_hash: str) -> tuple[dict, dict, dict]:
    """Load Equity LOT, Equity OPENING, and F&O starred LOT rows for a stored file_hash."""
    eq_lots: dict[str, list[dict]] = defaultdict(list)
    eq_opening: dict[str, list[dict]] = defaultdict(list)
    fno_starred: dict[str, list[dict]] = defaultdict(list)
    if not file_hash:
        return eq_lots, eq_opening, fno_starred
    try:
        rows = db.execute(text("""
            SELECT segment, record_type, scrip, isin, underlying, instrument_type, expiry_date, strike_price,
                   quantity, buy_date, buy_rate, buy_flag, sell_date, sell_rate, sell_flag, total_pnl
            FROM broker_pnl_lots
            WHERE user_id = :uid AND file_hash = :h
            ORDER BY row_no
        """), {"uid": user_id, "h": file_hash}).fetchall()
    except Exception:
        return eq_lots, eq_opening, fno_starred

    for r in rows:
        seg = str(r.segment or "").upper()
        rtype = str(r.record_type or "").upper()
        scrip = str(r.scrip or "").strip().upper()
        isin = str(r.isin or "").strip().upper()
        item = {
            "scrip": scrip,
            "isin": isin,
            "underlying": str(r.underlying or "").strip().upper(),
            "instrument_type": str(r.instrument_type or "").strip().upper(),
            "expiry_date": str(r.expiry_date)[:10] if r.expiry_date else "",
            "strike_price": float(r.strike_price or 0.0),
            "quantity": float(r.quantity or 0.0),
            "buy_date": str(r.buy_date)[:10] if r.buy_date else "",
            "buy_rate": float(r.buy_rate) if r.buy_rate is not None else None,
            "buy_flag": str(r.buy_flag or "").strip(),
            "sell_date": str(r.sell_date)[:10] if r.sell_date else "",
            "sell_rate": float(r.sell_rate) if r.sell_rate is not None else None,
            "sell_flag": str(r.sell_flag or "").strip(),
            "total_pnl": float(r.total_pnl or 0.0),
        }
        if seg == "EQ" and rtype == "LOT":
            if isin:
                eq_lots[isin].append(item)
            if scrip and scrip != isin:
                eq_lots[scrip].append(item)
        elif seg == "EQ" and rtype == "OPENING":
            if scrip:
                eq_opening[scrip].append(item)
        elif seg == "FNO" and rtype == "LOT" and (item["buy_flag"] == "*" or item["sell_flag"] == "*"):
            if scrip:
                fno_starred[scrip].append(item)
    return eq_lots, eq_opening, fno_starred


def _get_latest_active_batch(db, user_id: int) -> str:
    try:
        row = db.execute(text("""
            SELECT batch_id FROM position_events
            WHERE user_id = :uid AND status = 'ACTIVE'
            ORDER BY id DESC LIMIT 1
        """), {"uid": user_id}).first()
        return str(row[0]) if row and row[0] else ""
    except Exception:
        return ""


def _store_broker_evidence(
    db,
    user_id: int,
    broker: str,
    file_bytes: bytes,
    source_file: str,
    from_date: str,
    to_date: str,
    parsed: dict,
) -> dict:
    """Save the broker's own figures (lots, opening lots, totals). Re-uploading a file replaces its rows."""
    fhash = hashlib.md5(file_bytes or b"").hexdigest()

    def _p(rec: dict, row_no: int) -> dict:
        def f(k):
            v = rec.get(k)
            return None if v is None else float(v)
        return {
            "uid": user_id,
            "broker": broker,
            "seg": rec.get("segment", "EQ"),
            "rtype": rec["record_type"],
            "sfrom": from_date or None,
            "sto": to_date or None,
            "src": (source_file or "")[:255],
            "fhash": fhash,
            "scrip": str(rec.get("scrip") or "")[:150],
            "isin": str(rec.get("isin") or "")[:20],
            "und": str(rec.get("underlying") or "")[:60],
            "itype": str(rec.get("instrument_type") or "")[:10],
            "exp": rec.get("expiry_date"),
            "strike": float(rec.get("strike_price") or 0.0),
            "qty": float(rec.get("quantity") or 0.0),
            "bdate": rec.get("buy_date"),
            "brate": f("buy_rate"),
            "bchg": float(rec.get("buy_charges") or 0.0),
            "bval": f("buy_value"),
            "sdate": rec.get("sell_date"),
            "srate": f("sell_rate"),
            "schg": float(rec.get("sell_charges") or 0.0),
            "sval": f("sell_value"),
            "st": float(rec.get("st_pnl") or 0.0),
            "lt": float(rec.get("lt_pnl") or 0.0),
            "intra": float(rec.get("intraday_pnl") or 0.0),
            "total": float(rec.get("total_pnl") or 0.0),
            "bflag": rec.get("buy_flag", "") or "",
            "sflag": rec.get("sell_flag", "") or "",
            "row_no": row_no,
        }

    payloads = [_p(r, int(r["row_no"])) for r in parsed.get("lots", []) or []]

    for i, r in enumerate(parsed.get("equity", []) or []):
        payloads.append(_p({
            "record_type": "SCRIP",
            "segment": "EQ",
            "scrip": r.get("company"),
            "isin": r.get("isin"),
            "quantity": r.get("qty"),
            "buy_value": r.get("buy_value"),
            "sell_value": r.get("sell_value"),
            "buy_charges": r.get("buy_charges"),
            "sell_charges": r.get("sell_charges"),
            "st_pnl": r.get("short_term_pnl"),
            "lt_pnl": r.get("long_term_pnl"),
            "intraday_pnl": r.get("intraday_pnl"),
            "total_pnl": r.get("total_pnl"),
        }, 900_000_000 + i))

    for i, r in enumerate(parsed.get("fno", []) or []):
        exp = str(r.get("expiry") or "")
        payloads.append(_p({
            "record_type": "SCRIP",
            "segment": "FNO",
            "scrip": r.get("contract_name"),
            "underlying": r.get("symbol"),
            "instrument_type": r.get("instrument_type"),
            "expiry_date": to_iso_date(exp) if re.search(r"\d{4}", exp) else None,
            "strike_price": r.get("strike"),
            "quantity": r.get("qty"),
            "buy_value": r.get("buy_value"),
            "sell_value": r.get("sell_value"),
            "buy_charges": r.get("buy_charges"),
            "sell_charges": r.get("sell_charges"),
            "total_pnl": r.get("total_pnl"),
        }, 950_000_000 + i))

    db.execute(
        text("DELETE FROM broker_pnl_lots WHERE user_id = :uid AND file_hash = :h"),
        {"uid": user_id, "h": fhash},
    )
    if payloads:
        stmt = text("""
            INSERT IGNORE INTO broker_pnl_lots
            (user_id, broker, segment, record_type, statement_from, statement_to, source_file, file_hash,
             scrip, isin, underlying, instrument_type, expiry_date, strike_price, quantity,
             buy_date, buy_rate, buy_charges, buy_value, sell_date, sell_rate, sell_charges, sell_value,
             st_pnl, lt_pnl, intraday_pnl, total_pnl, buy_flag, sell_flag, row_no)
            VALUES
            (:uid, :broker, :seg, :rtype, :sfrom, :sto, :src, :fhash,
             :scrip, :isin, :und, :itype, :exp, :strike, :qty,
             :bdate, :brate, :bchg, :bval, :sdate, :srate, :schg, :sval,
             :st, :lt, :intra, :total, :bflag, :sflag, :row_no)
        """)
        for i in range(0, len(payloads), 1000):
            db.execute(stmt, payloads[i:i + 1000])
    db.commit()

    summary = {"total": 0, "lots": 0, "opening": 0, "scrip": 0, "starred": 0, "file_hash": fhash}
    for r in db.execute(text("""
        SELECT record_type, COUNT(*) AS n,
               SUM(CASE WHEN buy_flag = '*' OR sell_flag = '*' THEN 1 ELSE 0 END) AS starred
        FROM broker_pnl_lots
        WHERE user_id = :uid AND file_hash = :h
        GROUP BY record_type
    """), {"uid": user_id, "h": fhash}).fetchall():
        n = int(r.n or 0)
        summary["total"] += n
        summary["starred"] += int(r.starred or 0)
        summary[{"LOT": "lots", "OPENING": "opening", "SCRIP": "scrip"}.get(r.record_type, "scrip")] += n

    preview = []
    for r in db.execute(text("""
        SELECT segment, record_type, scrip, isin, quantity,
               buy_date, buy_rate, buy_flag, sell_date, sell_rate, sell_flag, total_pnl
        FROM broker_pnl_lots
        WHERE user_id = :uid AND file_hash = :h
          AND (record_type = 'OPENING' OR buy_flag = '*' OR sell_flag = '*')
        ORDER BY record_type, scrip, buy_date
        LIMIT 500
    """), {"uid": user_id, "h": fhash}).fetchall():
        preview.append({
            "Segment": r.segment,
            "Type": r.record_type,
            "Scrip": r.scrip,
            "ISIN": r.isin,
            "Qty": float(r.quantity or 0),
            "Buy Date": str(r.buy_date or ""),
            "Buy Rate": r.buy_rate,
            "Buy *": r.buy_flag,
            "Sell Date": str(r.sell_date or ""),
            "Sell Rate": r.sell_rate,
            "Sell *": r.sell_flag,
            "Broker P&L": float(r.total_pnl or 0),
        })
    return {"summary": summary, "preview": preview}


_ACCEPT_REASONS = {
    "SAME_DAY_LOT_ORDER": "Same-day lots consumed in a different order; reverses when the remaining shares are sold",
    "INTRADAY_FIRST_PAIRING": "Broker pairs same-day trades before FIFO; reverses when the open position closes",
    "BROKER_RATE_BASIS": "Broker P&L rate differs from the tradebook/contract-note rate (charges or rounding)",
    "BROKER_REPORTS_DISAGREE": "Broker's own reports disagree; project follows the tradebook/contract note",
    "OTHER": "Other",
}

_NEXT_STEP = {
    "STARRED_LOT": "Nothing to type: press Resolve All Proven (broker lot rows give the date and cost).",
    "OPENING_LOT": "Nothing to type: press Resolve All Proven (broker lot rows give the date and cost).",
    "OPENING_POSITION_LOT": "Nothing to type: press Resolve All Proven (Opening Position block gives the date and cost).",
    "FNO_CA_ADJUSTMENT": "Nothing to type: press Resolve All Proven (broker * adjustment legs).",
    "FNO_EXPIRY_CLOSE": "Nothing to type: press Resolve All Proven (expiry leg at the broker's closing value).",
    "CORPORATE_ACTION_LOT": "No entry here. Check the bonus/split/demerger (ratio, ex-date) and the ISIN mapping in Corporate Actions.",
    "AMBIGUOUS_LOT": "Compare the broker's lot rows with the tradebook for this scrip by hand before adding anything.",
    "BROKER_DISPUTED": "Keep the project cost. If the broker's nil cost is wrong, ask the broker to correct it; otherwise accept it as disputed.",
    "NEEDS_OLDER_TRADEBOOK": (
        "Buy date and price come from: the contract note or tradebook of the purchase; the broker P&L for the year "
        "of sale (lot rows); the demat transaction statement (transfers in, IPO credits); otherwise a provisional "
        "lot from the earliest holdings statement."
    ),
}


def _eq_row_key(r: dict) -> str:
    return f"{str(r.get('symbol') or '').strip().upper()}|{str(r.get('term') or '').strip()}"[:150]


def _fno_row_key(r: dict) -> str:
    return str(r.get("contract") or "").strip().upper()[:150]


def _accept_eligible(r: dict, segment: str) -> bool:
    """Only rows where quantities agree and nothing is missing may be accepted."""
    if str(r.get("status") or "") not in ("DISCREPANCY", "ACCEPTED"):
        return False
    if abs(float(r.get("broker_qty") or 0) - float(r.get("project_qty") or 0)) > 0.001:
        return False
    if segment == "EQ" and float(r.get("unmatched_qty") or 0) > 0.001:
        return False
    return True


def _next_step(r: dict) -> str:
    cause = str(r.get("proven_cause") or "")
    qty_ok = abs(float(r.get("broker_qty") or 0) - float(r.get("project_qty") or 0)) < 0.001
    uq = float(r.get("unmatched_qty") or 0)
    if cause in _NEXT_STEP and not (cause == "NEEDS_OLDER_TRADEBOOK" and qty_ok and uq < 0.001):
        return _NEXT_STEP[cause]
    st_code = str(r.get("status") or "")
    if st_code == "UNMAPPED_SCRIP":
        return "Map the scrip in the Scrip Mapping tab."
    if st_code == "MISSING_IN_TRADEBOOK" or (not qty_ok and float(r.get("broker_qty") or 0) > float(r.get("project_qty") or 0)):
        return (
            "A sale is missing from the tradebook (buyback, tender, OFS, off-market). Date and price: the corporate "
            "action record, the demat statement debit, or the contract note."
        )
    if st_code == "EXTRA_IN_PROJECT" or not qty_ok:
        return (
            "The project has a sale the broker does not report here: check for a duplicate upload, another account, "
            "or a sale in another period."
        )
    return (
        "No data entry: quantities agree, so no trade is missing. Compare the broker's lot rows with the tradebook — "
        "same-day lot order, same-day pairing, or a different rate for the same trade — and accept with a reason."
    )


def _apply_acceptances(db, user_id: int, broker: str, from_date: str, to_date: str,
                       equity_comparison: list, fno_comparison: list) -> dict:
    out = {"rows": 0, "amount": 0.0, "eq_rows": 0}
    acc = {}
    try:
        for a in db.execute(text("""
            SELECT segment, row_key, accepted_difference, reason_code, note
            FROM recon_acceptances
            WHERE user_id = :uid AND broker = :brk AND period_from = :f AND period_to = :t AND status = 'ACTIVE'
        """), {"uid": user_id, "brk": broker, "f": from_date, "t": to_date}).fetchall():
            acc[(a.segment, a.row_key)] = a
    except Exception:
        return out
    for seg, rows, keyf in (("EQ", equity_comparison, _eq_row_key), ("FNO", fno_comparison, _fno_row_key)):
        for r in rows:
            a = acc.get((seg, keyf(r)))
            if not a:
                continue
            if _accept_eligible(r, seg) and abs(float(a.accepted_difference) - float(r.get("difference") or 0)) <= 1.0:
                r["status"] = "ACCEPTED"
                r["accept_reason"] = a.reason_code
                r["accept_note"] = a.note or ""
                r["diagnosis"] = f"Accepted — {_ACCEPT_REASONS.get(a.reason_code, a.reason_code)}" + (f": {a.note}" if a.note else "")
                out["rows"] += 1
                out["amount"] += float(r.get("difference") or 0)
                if seg == "EQ":
                    out["eq_rows"] += 1
            else:
                r["diagnosis"] = f"{r.get('diagnosis', '')} (earlier acceptance lapsed: the figures changed)"
    return out


def save_recon_acceptances(user_id: int, broker: str, period_from: str, period_to: str,
                           items: list, db: Optional[Session] = None) -> dict:
    own = db is None
    db = db or SessionLocal()
    try:
        f, t = to_iso_date(period_from), to_iso_date(period_to)
        if not f or not t:
            return {"status": "error", "message": "Statement period is missing.", "errors": []}
        errors, n_acc, n_rev = [], 0, 0
        for it in items or []:
            seg = "FNO" if str(it.get("segment", "")).upper() == "FNO" else "EQ"
            key = str(it.get("row_key") or "")[:150]
            if not key:
                continue
            params = {"uid": user_id, "brk": broker, "seg": seg, "f": f, "t": t, "k": key}
            if not it.get("accept"):
                res = db.execute(text("""
                    UPDATE recon_acceptances SET status = 'REVOKED'
                    WHERE user_id = :uid AND broker = :brk AND segment = :seg
                      AND period_from = :f AND period_to = :t AND row_key = :k AND status = 'ACTIVE'
                """), params)
                n_rev += int(res.rowcount or 0)
                continue
            code = str(it.get("reason_code") or "").upper()
            note = str(it.get("note") or "").strip()[:500]
            if code not in _ACCEPT_REASONS:
                errors.append(f"{key}: choose a reason.")
                continue
            if code == "OTHER" and not note:
                errors.append(f"{key}: write a note for 'Other'.")
                continue
            db.execute(text("""
                INSERT INTO recon_acceptances
                (user_id, broker, segment, period_from, period_to, row_key, accepted_difference, reason_code, note, status)
                VALUES (:uid, :brk, :seg, :f, :t, :k, :d, :c, :n, 'ACTIVE')
                ON DUPLICATE KEY UPDATE accepted_difference = VALUES(accepted_difference),
                    reason_code = VALUES(reason_code), note = VALUES(note), status = 'ACTIVE', created_at = NOW()
            """), {**params, "d": float(it.get("difference") or 0), "c": code, "n": note})
            n_acc += 1
        if errors:
            db.rollback()
            return {"status": "error", "message": "Nothing was saved.", "errors": errors}
        db.commit()
        return {"status": "success", "message": f"Accepted {n_acc} row(s); revoked {n_rev}.", "errors": []}
    except Exception as e:
        db.rollback()
        logger.error(f"[PL_Reconciliation] save_recon_acceptances failed: {e}", exc_info=True)
        return {"status": "error", "message": str(e), "errors": [str(e)]}
    finally:
        if own:
            db.close()


def _provisional_flags(db, user_id: int, from_date: str, to_date: str) -> dict:
    out = defaultdict(set)
    try:
        rows = db.execute(text("""
            SELECT p.symbol, p.term_type, p.buy_date
            FROM pnl p
            JOIN transactions t ON t.user_id = p.user_id AND t.symbol = p.symbol AND t.trade_date = p.buy_date
              AND t.trade_type = 'BUY' AND t.source_file = 'PL_Reconciliation_Provisional'
            WHERE p.user_id = :uid AND p.sell_date >= :f AND p.sell_date <= :t
        """), {"uid": user_id, "f": from_date, "t": to_date}).fetchall()
    except Exception:
        return out
    for r in rows:
        s = str(r.symbol or "").upper()
        if "SHORT" in str(r.term_type or "").upper():
            out[s].add("holding period unverified (provisional lot; the real buy date may make this long-term)")
        elif str(r.buy_date)[:10] > "2018-01-31":
            out[s].add("acquisition date unverified (provisional lot; if bought on or before 31.01.2018 the grandfathered cost may apply)")
    return out


def reconcile_broker_pl(
    user_id: int,
    file_bytes: bytes,
    broker: str = "5paisa",
    segment: str = "ALL",
    db: Optional[Session] = None,
    manual_mappings: Optional[Dict[str, str]] = None,
    period_from: Optional[str] = None,
    period_to: Optional[str] = None,
    source_file: str = "",
) -> Dict[str, Any]:
    """
    Core function for 3-way reconciliation:
    Broker P&L Report <---> Project FIFO P&L <---> Financial Ledger Charges
    Supports multi-tier scrip matching (ISIN, user aliases, normalized tokens, manual overrides).
    """
    close_db = False
    if db is None:
        db = SessionLocal()
        close_db = True

    try:
        seg_upper = (segment or "ALL").strip().upper()
        if seg_upper in ("EQ", "EQUITY", "EQUITY ONLY"):
            segment_mode = "EQ"
        elif seg_upper in ("FNO", "F&O", "FO", "FNO ONLY", "F&O ONLY"):
            segment_mode = "FNO"
        else:
            segment_mode = "ALL"

        # ── 1. Parse Broker P&L Report (Excel/HTML/CSV) ──────────────────────
        try:
            parsed = fivepaisa_pl_report.parse(file_bytes, broker=broker, segment=segment_mode)
        except Exception as pe:
            logger.error(f"Failed to parse broker P&L report: {pe}", exc_info=True)
            return {
                "status": "error",
                "message": f"Could not parse broker P&L file ({broker} / {segment_mode}): {pe}",
            }

        date_range_str = parsed.get("report_date_range", "")
        from_date, to_date = _parse_dates_from_range_str(date_range_str)

        # Fallback date range to current FY if date header was missing
        if not from_date or not to_date:
            now = datetime.now()
            y = now.year if now.month >= 4 else now.year - 1
            from_date = f"{y}-04-01"
            to_date = f"{y+1}-03-31"

        # Manual period override (for headers the parser reads wrongly, e.g. IIFL '04/01/2026 to 30/11/2026')
        parsed_period = f"{from_date} to {to_date}"
        period_overridden = False
        ov_f = to_iso_date(period_from) if period_from else None
        ov_t = to_iso_date(period_to) if period_to else None
        if ov_f and ov_t and ov_f <= ov_t:
            from_date, to_date = ov_f, ov_t
            date_range_str = f"{ov_f} to {ov_t}"
            period_overridden = True

        # Save the broker's own evidence (never touches transactions)
        evidence = {"summary": {}, "preview": []}
        try:
            evidence = _store_broker_evidence(db, user_id, broker, file_bytes, source_file, from_date, to_date, parsed)
        except Exception as ev_err:
            db.rollback()
            logger.warning(f"[PL_Reconciliation] could not store broker evidence: {ev_err}")

        broker_eq_rows = parsed.get("equity", []) if segment_mode in ("ALL", "EQ") else []
        broker_eq_totals = parsed.get("eq_totals", {}) if segment_mode in ("ALL", "EQ") else {}
        broker_fno_rows = parsed.get("fno", []) if segment_mode in ("ALL", "FNO") else []
        broker_fno_totals = parsed.get("fno_totals", {}) if segment_mode in ("ALL", "FNO") else {}

        has_broker_eq = len(broker_eq_rows) > 0
        has_broker_fno = len(broker_fno_rows) > 0

        # If user selected 'ALL', adapt effective segments based on what is present in file
        effective_eq = (segment_mode in ("ALL", "EQ")) and (has_broker_eq or segment_mode == "EQ" or not has_broker_fno)
        effective_fno = (segment_mode in ("ALL", "FNO")) and (has_broker_fno or segment_mode == "FNO")

        # Check for segment or broker selection mismatch
        user_reminder = ""
        detected_oth_eq = parsed.get("detected_other_eq_count", 0)
        detected_oth_fno = parsed.get("detected_other_fno_count", 0)

        if segment_mode == "EQ" and len(broker_eq_rows) == 0:
            if detected_oth_fno > 0:
                user_reminder = f"⚠️ Segment Mismatch: You selected 'Equity Only', but this file contains F&O trading records ({detected_oth_fno} contracts detected). Please select 'F&O Only' or 'Combined (Equity + F&O)' and re-upload."
            else:
                user_reminder = f"⚠️ Notice: No Equity P&L records were parsed from this file for broker '{broker}'. Please double-check that your selected Broker ({broker}) and Segment/File Type match your uploaded file."
        elif segment_mode == "FNO" and len(broker_fno_rows) == 0:
            if detected_oth_eq > 0:
                user_reminder = f"⚠️ Segment Mismatch: You selected 'F&O Only', but this file contains Equity trading records ({detected_oth_eq} stocks detected). Please select 'Equity Only' or 'Combined (Equity + F&O)' and re-upload."
            else:
                user_reminder = f"⚠️ Notice: No F&O P&L records were parsed from this file for broker '{broker}'. Please double-check that your selected Broker ({broker}) and Segment/File Type match your uploaded file."
        elif len(broker_eq_rows) == 0 and len(broker_fno_rows) == 0:
            user_reminder = f"⚠️ Notice: No P&L records were found for '{broker}'. If you uploaded a file from a different broker (e.g. IIFL vs Zerodha) or an unsupported format, please verify your selected Broker and Segment."

        # ── 2. Build Alias & ISIN Resolution Dictionaries ────────────────────
        user_alias_map = {}
        isin_to_canonical = {}

        try:
            usm_rows = db.execute(
                text("""
                    SELECT usm.symbol, usm.isin, smm.canonical_symbol
                    FROM user_stock_symbol_mapping usm
                    LEFT JOIN stock_master_mapping smm ON smm.isin = usm.isin
                    WHERE usm.user_id = :uid
                """),
                {"uid": user_id}
            ).fetchall()
            for r in usm_rows:
                raw_s = str(r[0] or "").strip().upper()
                isin_v = str(r[1] or "").strip().upper()
                canon_v = str(r[2] or "").strip().upper()
                if raw_s:
                    user_alias_map[raw_s] = canon_v or raw_s
                if isin_v and canon_v:
                    isin_to_canonical[isin_v] = canon_v
        except Exception as ue:
            logger.warning(f"Error loading user_stock_symbol_mapping: {ue}")

        try:
            smm_rows = db.execute(
                text("SELECT isin, canonical_symbol FROM stock_master_mapping WHERE isin IS NOT NULL AND isin != ''")
            ).fetchall()
            for r in smm_rows:
                iv = str(r[0] or "").strip().upper()
                cs = str(r[1] or "").strip().upper()
                if iv and cs and iv not in isin_to_canonical:
                    isin_to_canonical[iv] = cs
        except Exception as se:
            logger.warning(f"Error loading stock_master_mapping: {se}")

        # Query all distinct symbols that exist in user's full tradebook for smart diagnostics
        all_user_txn_symbols = set()
        try:
            txn_sym_rows = db.execute(
                text("SELECT DISTINCT UPPER(symbol) FROM transactions WHERE user_id = :uid"),
                {"uid": user_id}
            ).fetchall()
            all_user_txn_symbols = {str(r[0]).strip().upper() for r in txn_sym_rows if r[0]}
        except Exception as te:
            logger.warning(f"Error loading user transaction symbols: {te}")

        # Load Global Server-Wide Aliases (from symbol_normalisation - persistent across all users)
        global_alias_map = {}
        try:
            sn_rows = db.execute(
                text("SELECT raw_symbol, canonical_symbol FROM symbol_normalisation WHERE canonical_symbol IS NOT NULL AND canonical_symbol != ''")
            ).fetchall()
            for r in sn_rows:
                raw_s = str(r[0] or "").strip().upper()
                canon_v = str(r[1] or "").strip().upper()
                if raw_s and canon_v:
                    global_alias_map[raw_s] = canon_v
        except Exception as sne:
            logger.warning(f"Error loading symbol_normalisation: {sne}")

        # Load master company-name / standard_name -> canonical_symbol map (crucial for IIFL full company names)
        master_name_map = {}
        try:
            smm_names = db.execute(
                text("SELECT standard_name, user_custom_name, canonical_symbol FROM stock_master_mapping WHERE canonical_symbol IS NOT NULL AND canonical_symbol != ''")
            ).fetchall()
            for r in smm_names:
                cs = str(r[2] or "").strip().upper()
                if not cs:
                    continue
                for col_val in (r[0], r[1]):
                    cv = str(col_val or "").strip().upper()
                    if cv:
                        master_name_map[cv] = cs
                        ncv = _normalize_scrip_name(cv)
                        if ncv and ncv not in master_name_map:
                            master_name_map[ncv] = cs
        except Exception as mne:
            logger.warning(f"Error loading master name aliases: {mne}")

        try:
            nem_names = db.execute(
                text("SELECT symbol, company_name FROM nse_equity_master WHERE symbol IS NOT NULL AND symbol != ''")
            ).fetchall()
            for r in nem_names:
                sym_v = str(r[0] or "").strip().upper()
                comp_v = str(r[1] or "").strip().upper()
                if sym_v and comp_v:
                    if comp_v not in master_name_map:
                        master_name_map[comp_v] = sym_v
                    ncv = _normalize_scrip_name(comp_v)
                    if ncv and ncv not in master_name_map:
                        master_name_map[ncv] = sym_v
        except Exception as neme:
            logger.warning(f"Error loading nse_equity_master aliases: {neme}")

        # Pre-resolve candidate ISINs from scrip_master_cache (255k records)
        candidate_isins = set()
        for b in broker_eq_rows:
            bi = str(b.get("isin", "")).strip().upper()
            cn = str(b.get("company", "")).strip().upper()
            if bi and re.match(r"^IN[A-Z0-9]{10}$", bi):
                candidate_isins.add(bi)
            if cn and re.match(r"^IN[A-Z0-9]{10}$", cn):
                candidate_isins.add(cn)

        if candidate_isins:
            try:
                sc_rows = db.execute(
                    text("""
                        SELECT isin, symbol_root, name
                        FROM scrip_master_cache
                        WHERE isin IN :isins AND symbol_root IS NOT NULL AND symbol_root != ''
                    """),
                    {"isins": list(candidate_isins)}
                ).fetchall()
                for r in sc_rows:
                    iv = str(r[0] or "").strip().upper()
                    sr = str(r[1] or r[2] or "").strip().upper()
                    if iv and sr and iv not in isin_to_canonical:
                        isin_to_canonical[iv] = sr
            except Exception as sce:
                logger.warning(f"Error checking candidate ISINs in scrip_master_cache: {sce}")

        # ── 3. Fetch Project FIFO Equity Realized P&L (Delivery + Intraday) ────
        project_eq_map = {}
        project_eq_alias_lookup = {}
        unmatched_qty_by_canon: dict[str, float] = {}
        if effective_eq:
            # A. Delivery P&L from `pnl` table (with STCG/LTCG term breakdown)
            eq_pnl_query = text("""
                SELECT symbol, isin,
                       SUM(quantity) as tot_qty,
                       SUM(buy_price * quantity) as tot_buy_val,
                       SUM(sell_price * quantity) as tot_sell_val,
                       SUM(gross_pnl) as tot_gross_pnl,
                       SUM(tax_amount) as tot_tax,
                       SUM(net_pnl) as tot_net_pnl,
                       SUM(CASE WHEN UPPER(term_type) IN ('STCG', 'SHORT') THEN gross_pnl ELSE 0 END) as stcg_pnl,
                       SUM(CASE WHEN UPPER(term_type) IN ('LTCG', 'LONG') THEN gross_pnl ELSE 0 END) as ltcg_pnl,
                       SUM(CASE WHEN UPPER(term_type) IN ('STCG', 'SHORT') THEN quantity ELSE 0 END) as stcg_qty,
                       SUM(CASE WHEN UPPER(term_type) IN ('LTCG', 'LONG') THEN quantity ELSE 0 END) as ltcg_qty,
                       SUM(CASE WHEN UPPER(term_type) IN ('STCG', 'SHORT') THEN buy_price * quantity ELSE 0 END) as stcg_buy_val,
                       SUM(CASE WHEN UPPER(term_type) IN ('LTCG', 'LONG') THEN buy_price * quantity ELSE 0 END) as ltcg_buy_val,
                       SUM(CASE WHEN UPPER(term_type) IN ('STCG', 'SHORT') THEN sell_price * quantity ELSE 0 END) as stcg_sell_val,
                       SUM(CASE WHEN UPPER(term_type) IN ('LTCG', 'LONG') THEN sell_price * quantity ELSE 0 END) as ltcg_sell_val
                FROM pnl
                WHERE user_id = :uid
                  AND sell_date >= :fdate
                  AND sell_date <= :tdate
                GROUP BY symbol, isin
            """)
            eq_records = db.execute(
                eq_pnl_query, {"uid": user_id, "fdate": from_date, "tdate": to_date}
            ).fetchall()

            raw_pnl_to_canon = {}
            for r in eq_records:
                raw_sym = str(r.symbol or "").strip().upper()
                r_isin = str(r.isin or "").strip().upper()
                # Resolve canonical symbol
                canon_sym = None
                if r_isin and r_isin in isin_to_canonical:
                    canon_sym = isin_to_canonical[r_isin]
                if not canon_sym and raw_sym in user_alias_map:
                    canon_sym = user_alias_map[raw_sym]
                if not canon_sym and raw_sym in global_alias_map:
                    canon_sym = global_alias_map[raw_sym]
                if not canon_sym and raw_sym in master_name_map:
                    canon_sym = master_name_map[raw_sym]
                if not canon_sym:
                    norm_rs = _normalize_scrip_name(raw_sym)
                    if norm_rs and norm_rs in master_name_map:
                        canon_sym = master_name_map[norm_rs]
                if not canon_sym:
                    canon_sym = raw_sym
                if raw_sym:
                    raw_pnl_to_canon[raw_sym] = canon_sym

                if canon_sym not in project_eq_map:
                    project_eq_map[canon_sym] = {
                        "symbol": canon_sym,
                        "raw_names": set(),
                        "qty": 0.0,
                        "buy_val": 0.0,
                        "sell_val": 0.0,
                        "delivery_pnl": 0.0,
                        "stcg_pnl": 0.0,
                        "ltcg_pnl": 0.0,
                        "stcg_qty": 0.0,
                        "ltcg_qty": 0.0,
                        "stcg_buy_val": 0.0,
                        "ltcg_buy_val": 0.0,
                        "stcg_sell_val": 0.0,
                        "ltcg_sell_val": 0.0,
                        "intraday_pnl": 0.0,
                        "total_pnl": 0.0,
                        "deliv_qty": 0.0,
                        "deliv_buy_val": 0.0,
                        "deliv_sell_val": 0.0,
                        "intra_qty": 0.0,
                        "intra_buy_val": 0.0,
                        "intra_sell_val": 0.0,
                    }
                entry = project_eq_map[canon_sym]
                entry["raw_names"].add(raw_sym)
                entry["qty"] += float(r.tot_qty or 0.0)
                entry["buy_val"] += float(r.tot_buy_val or 0.0)
                entry["sell_val"] += float(r.tot_sell_val or 0.0)
                entry["deliv_qty"] = entry.get("deliv_qty", 0.0) + float(r.tot_qty or 0.0)
                entry["deliv_buy_val"] = entry.get("deliv_buy_val", 0.0) + float(r.tot_buy_val or 0.0)
                entry["deliv_sell_val"] = entry.get("deliv_sell_val", 0.0) + float(r.tot_sell_val or 0.0)
                entry["delivery_pnl"] += float(r.tot_gross_pnl or 0.0)
                entry["stcg_pnl"] += float(r.stcg_pnl or 0.0)
                entry["ltcg_pnl"] += float(r.ltcg_pnl or 0.0)
                entry["stcg_qty"] += float(r.stcg_qty or 0.0)
                entry["ltcg_qty"] += float(r.ltcg_qty or 0.0)
                entry["stcg_buy_val"] += float(r.stcg_buy_val or 0.0)
                entry["ltcg_buy_val"] += float(r.ltcg_buy_val or 0.0)
                entry["stcg_sell_val"] += float(r.stcg_sell_val or 0.0)
                entry["ltcg_sell_val"] += float(r.ltcg_sell_val or 0.0)
                entry["total_pnl"] += float(r.tot_gross_pnl or 0.0)

            # B. Intraday P&L from `intraday` table
            intra_pnl_query = text("""
                SELECT symbol,
                       SUM(quantity) as tot_qty,
                       SUM(buy_price * quantity) as tot_buy_val,
                       SUM(sell_price * quantity) as tot_sell_val,
                       SUM(gross_pnl) as tot_gross_pnl
                FROM intraday
                WHERE user_id = :uid
                  AND trade_date >= :fdate
                  AND trade_date <= :tdate
                GROUP BY symbol
            """)
            intra_records = db.execute(
                intra_pnl_query, {"uid": user_id, "fdate": from_date, "tdate": to_date}
            ).fetchall()

            for r in intra_records:
                raw_sym = str(r.symbol or "").strip().upper()
                norm_rs = _normalize_scrip_name(raw_sym)
                canon_sym = (
                    user_alias_map.get(raw_sym)
                    or global_alias_map.get(raw_sym)
                    or raw_pnl_to_canon.get(raw_sym)
                    or master_name_map.get(raw_sym)
                    or (master_name_map.get(norm_rs) if norm_rs else None)
                    or raw_sym
                )
                if canon_sym not in project_eq_map:
                    project_eq_map[canon_sym] = {
                        "symbol": canon_sym,
                        "raw_names": set(),
                        "qty": 0.0,
                        "buy_val": 0.0,
                        "sell_val": 0.0,
                        "delivery_pnl": 0.0,
                        "stcg_pnl": 0.0,
                        "ltcg_pnl": 0.0,
                        "stcg_qty": 0.0,
                        "ltcg_qty": 0.0,
                        "stcg_buy_val": 0.0,
                        "ltcg_buy_val": 0.0,
                        "stcg_sell_val": 0.0,
                        "ltcg_sell_val": 0.0,
                        "intraday_pnl": 0.0,
                        "total_pnl": 0.0,
                        "deliv_qty": 0.0,
                        "deliv_buy_val": 0.0,
                        "deliv_sell_val": 0.0,
                        "intra_qty": 0.0,
                        "intra_buy_val": 0.0,
                        "intra_sell_val": 0.0,
                    }
                entry = project_eq_map[canon_sym]
                entry["raw_names"].add(raw_sym)
                entry["qty"] += float(r.tot_qty or 0.0)
                entry["buy_val"] += float(r.tot_buy_val or 0.0)
                entry["sell_val"] += float(r.tot_sell_val or 0.0)
                entry["intra_qty"] = entry.get("intra_qty", 0.0) + float(r.tot_qty or 0.0)
                entry["intra_buy_val"] = entry.get("intra_buy_val", 0.0) + float(r.tot_buy_val or 0.0)
                entry["intra_sell_val"] = entry.get("intra_sell_val", 0.0) + float(r.tot_sell_val or 0.0)
                entry["intraday_pnl"] += float(r.tot_gross_pnl or 0.0)
                entry["total_pnl"] += float(r.tot_gross_pnl or 0.0)

            # Sales with no matching buy (engine leaves buy_date NULL, gross P&L 0)
            for ur in db.execute(
                text("""
                    SELECT symbol, SUM(quantity) AS q
                    FROM pnl
                    WHERE user_id = :uid
                      AND buy_date IS NULL
                      AND sell_date >= :fdate
                      AND sell_date <= :tdate
                    GROUP BY symbol
                """),
                {"uid": user_id, "fdate": from_date, "tdate": to_date},
            ).fetchall():
                rs = str(ur.symbol or "").strip().upper()
                ck = raw_pnl_to_canon.get(rs, rs)
                unmatched_qty_by_canon[ck] = unmatched_qty_by_canon.get(ck, 0.0) + float(ur.q or 0.0)

            # Build fast lookup alias dictionary
            for c_sym, c_data in project_eq_map.items():
                project_eq_alias_lookup[c_sym] = c_sym
                for rn in c_data.get("raw_names", []):
                    project_eq_alias_lookup[rn] = c_sym
                    nrn = _normalize_scrip_name(rn)
                    if nrn:
                        project_eq_alias_lookup[nrn] = c_sym
                ncs = _normalize_scrip_name(c_sym)
                if ncs:
                    project_eq_alias_lookup[ncs] = c_sym

        # ── 4. Fetch Project F&O Realized P&L (Underlying + Contract level) ─────
        project_fno_map = {}
        norm_project_fno_map = {}
        project_fno_contracts = {}
        if effective_fno:
            fno_pnl_query = text("""
                SELECT underlying,
                       SUM(quantity) as tot_qty,
                       SUM(buy_price * quantity) as tot_buy_val,
                       SUM(sell_price * quantity) as tot_sell_val,
                       SUM(gross_pnl) as tot_gross_pnl
                FROM fno_pnl
                WHERE user_id = :uid
                  AND (
                      COALESCE(GREATEST(COALESCE(buy_date, sell_date), COALESCE(sell_date, buy_date)), expiry_date) >= :fdate
                      AND COALESCE(GREATEST(COALESCE(buy_date, sell_date), COALESCE(sell_date, buy_date)), expiry_date) <= :tdate
                  )
                GROUP BY underlying
            """)
            fno_records = db.execute(
                fno_pnl_query, {"uid": user_id, "fdate": from_date, "tdate": to_date}
            ).fetchall()

            for r in fno_records:
                und = str(r.underlying or "").strip().upper()
                entry = {
                    "underlying": und,
                    "qty": float(r.tot_qty or 0.0),
                    "buy_val": float(r.tot_buy_val or 0.0),
                    "sell_val": float(r.tot_sell_val or 0.0),
                    "gross_pnl": float(r.tot_gross_pnl or 0.0),
                }
                project_fno_map[und] = entry
                norm_key = _normalize_fno_underlying(und)
                norm_project_fno_map[norm_key] = entry

            fno_contract_query = text("""
                SELECT symbol, underlying, expiry_date, instrument_type, strike_price,
                       SUM(quantity) as tot_qty,
                       SUM(buy_price * quantity) as tot_buy_val,
                       SUM(sell_price * quantity) as tot_sell_val,
                       SUM(gross_pnl) as tot_gross_pnl
                FROM fno_pnl
                WHERE user_id = :uid
                  AND (
                      COALESCE(GREATEST(COALESCE(buy_date, sell_date), COALESCE(sell_date, buy_date)), expiry_date) >= :fdate
                      AND COALESCE(GREATEST(COALESCE(buy_date, sell_date), COALESCE(sell_date, buy_date)), expiry_date) <= :tdate
                  )
                GROUP BY symbol, underlying, expiry_date, instrument_type, strike_price
            """)
            contract_records = db.execute(
                fno_contract_query, {"uid": user_id, "fdate": from_date, "tdate": to_date}
            ).fetchall()

            for cr in contract_records:
                c_und = str(cr.underlying or "").strip().upper()
                c_sym = str(cr.symbol or "").strip()
                ckey = _normalize_fno_contract_key(c_und, cr.expiry_date, cr.instrument_type, cr.strike_price)
                project_fno_contracts[ckey] = {
                    "symbol": c_sym,
                    "underlying": c_und,
                    "expiry": str(cr.expiry_date or ""),
                    "instrument_type": str(cr.instrument_type or ""),
                    "strike": float(cr.strike_price or 0.0),
                    "qty": float(cr.tot_qty or 0.0),
                    "buy_val": float(cr.tot_buy_val or 0.0),
                    "sell_val": float(cr.tot_sell_val or 0.0),
                    "gross_pnl": float(cr.tot_gross_pnl or 0.0),
                }

        # ── 5. Fetch Financial Ledger Reconciliation Data ────────────────────
        ledger_recon = {}
        try:
            ledger_recon = get_ledger_reconciliation(
                user_id=user_id,
                broker=broker,
                from_date=from_date,
                to_date=to_date,
            )
        except Exception as le:
            logger.warning(f"Could not fetch ledger reconciliation for {from_date} to {to_date}: {le}")

        tot_charges = float(ledger_recon.get("total_charges", 0.0))

        # Calculate total equity project turnover to allocate charges proportionally
        total_project_turnover = sum(
            (p["buy_val"] + p["sell_val"]) for p in project_eq_map.values()
        )

        # ── 6. Compare Equity Symbols (Multi-Tier Matching & Diagnostics) ─────
        equity_comparison = []
        mapping_table = []
        all_eq_symbols = set(project_eq_map.keys())
        matched_project_symbols = set()

        # Aggregate lot-level broker rows by (company, isin, term) so multi-lot reports
        # (e.g. PL_Summ_*.xls) are compared at scrip+term level rather than lot-by-lot.
        agg_broker_eq: dict[tuple[str, str, str], dict] = {}
        broker_charges_added_back = 0.0
        for b in broker_eq_rows:
            c_key = str(b.get("company", "")).strip().upper()
            i_key = str(b.get("isin", "")).strip().upper()
            t_key = str(b.get("term", "Combined")).strip()
            bch = float(b.get("buy_charges", 0.0) or 0.0)
            sch = float(b.get("sell_charges", 0.0) or 0.0)
            # Brokers that put charges inside Buy/Sell Value (IIFL) are restated on a
            # before-charges basis so they compare like-for-like with project FIFO P&L.
            broker_charges_added_back += bch + sch
            agg = agg_broker_eq.setdefault((c_key, i_key, t_key), {
                "company": c_key,
                "isin": i_key,
                "term": t_key,
                "qty": 0.0,
                "buy_value": 0.0,
                "sell_value": 0.0,
                "total_pnl": 0.0,
                "charges": 0.0,
            })
            agg["qty"] += float(b.get("qty", 0.0) or 0.0)
            agg["buy_value"] += float(b.get("buy_value", 0.0) or 0.0) - bch
            agg["sell_value"] += float(b.get("sell_value", 0.0) or 0.0) + sch
            agg["total_pnl"] += float(b.get("total_pnl", 0.0) or 0.0) + bch + sch
            agg["charges"] += bch + sch
        broker_eq_rows = list(agg_broker_eq.values())

        # Count occurrences per broker scrip to handle multi-row holding terms (STCG vs LTCG)
        broker_scrip_counts = {}
        for b in broker_eq_rows:
            c = str(b.get("company", "")).strip().upper()
            broker_scrip_counts[c] = broker_scrip_counts.get(c, 0) + 1

        # Pre-load expired ITM/loss F&O underlyings up to statement end date for physical-delivery diagnostic hints
        adverse_fno_underlyings = set()
        try:
            adv_rows = db.execute(
                text("""
                    SELECT DISTINCT UPPER(underlying)
                    FROM fno_pnl
                    WHERE user_id = :uid
                      AND (:tdate = '' OR expiry_date <= :tdate)
                      AND gross_pnl < 0
                """),
                {"uid": user_id, "tdate": to_date or ""},
            ).fetchall()
            adverse_fno_underlyings = {str(r[0]).strip().upper() for r in adv_rows if r[0]}
        except Exception:
            pass

        matched_count = 0
        discrepancy_count = 0
        overrides = manual_mappings or {}

        for b_row in broker_eq_rows:
            comp_name = str(b_row.get("company", "")).strip().upper()
            b_isin = str(b_row.get("isin", "")).strip().upper()
            b_term = str(b_row.get("term", "Combined")).strip()
            b_qty = float(b_row.get("qty", 0.0))
            b_buy = float(b_row.get("buy_value", 0.0))
            b_sell = float(b_row.get("sell_value", 0.0))
            b_pnl = float(b_row.get("total_pnl", 0.0))

            matched_sym = None
            resolution_source = "UNRESOLVED"
            confidence = 0

            # Identify if scrip name or ISIN column has an Indian ISIN
            isin_key = b_isin if b_isin else (comp_name if re.match(r"^IN[A-Z0-9]{10}$", comp_name) else "")

            # Tier 0: Manual user override from UI
            if comp_name in overrides:
                ov = overrides[comp_name].strip().upper()
                if ov in ("<UNMAP>", "<IGNORE>", ""):
                    matched_sym = None
                    resolution_source = "IGNORED"
                    confidence = 100
                elif ov and not re.match(r"^IN[A-Z0-9]{10}$", ov):
                    matched_sym = ov
                    resolution_source = "MANUAL_OVERRIDE"
                    confidence = 100

            # Tier 1: ISIN Match (Gold Standard - auto-resolves even if stock has no closed tradebook sales)
            if not matched_sym and resolution_source != "IGNORED" and isin_key:
                target_from_isin = isin_to_canonical.get(isin_key)
                if target_from_isin and not re.match(r"^IN[A-Z0-9]{10}$", target_from_isin):
                    matched_sym = target_from_isin
                    resolution_source = "ISIN_MATCH"
                    confidence = 100

            # Tier 2: User Saved Alias Mapping (from user_stock_symbol_mapping)
            if not matched_sym and resolution_source != "IGNORED":
                alias_target = user_alias_map.get(comp_name)
                if alias_target and not re.match(r"^IN[A-Z0-9]{10}$", alias_target):
                    matched_sym = alias_target
                    resolution_source = "SAVED_ALIAS"
                    confidence = 100

            # Tier 2.5: Global Server Alias (from symbol_normalisation - shared across all users)
            if not matched_sym and resolution_source != "IGNORED":
                gt = global_alias_map.get(comp_name)
                if gt and not re.match(r"^IN[A-Z0-9]{10}$", gt):
                    matched_sym = gt
                    resolution_source = "GLOBAL_ALIAS"
                    confidence = 100

            # Tier 3: Exact Symbol Match
            if not matched_sym and resolution_source != "IGNORED":
                if comp_name in project_eq_map or comp_name in all_user_txn_symbols:
                    matched_sym = comp_name
                    resolution_source = "EXACT_MATCH"
                    confidence = 100

            # Tier 4: Normalized Ticker Match (stripping LTD, -EQ, punctuation)
            if not matched_sym and resolution_source != "IGNORED":
                norm_comp = _normalize_scrip_name(comp_name)
                for psym in list(project_eq_map.keys()) + list(all_user_txn_symbols):
                    norm_proj = _normalize_scrip_name(psym)
                    if norm_comp and norm_comp == norm_proj:
                        matched_sym = psym
                        resolution_source = "NORMALIZED_MATCH"
                        confidence = 95
                        break

            # Tier 4.5: Master Company-Name Match (IIFL full company name <-> NSE canonical ticker)
            if not matched_sym and resolution_source != "IGNORED":
                norm_comp = _normalize_scrip_name(comp_name)
                m_cand = master_name_map.get(comp_name) or (master_name_map.get(norm_comp) if norm_comp else None)
                if m_cand and not re.match(r"^IN[A-Z0-9]{10}$", m_cand):
                    matched_sym = m_cand
                    resolution_source = "MASTER_NAME_MATCH"
                    confidence = 95

            # Tier 5: Substring / Token Match (Safe threshold)
            if not matched_sym and resolution_source != "IGNORED":
                clean_comp = re.sub(r"[^A-Z0-9]", "", comp_name)
                for psym in list(project_eq_map.keys()) + list(all_user_txn_symbols):
                    clean_psym = re.sub(r"[^A-Z0-9]", "", psym)
                    if len(clean_psym) >= 4 and len(clean_comp) >= 4:
                        if clean_psym == clean_comp or (len(clean_psym) >= 5 and clean_psym in clean_comp):
                            matched_sym = psym
                            resolution_source = "TOKEN_MATCH"
                            confidence = 85
                            break

            # Record in mapping audit table
            mapping_table.append({
                "broker_scrip": comp_name,
                "broker_isin": isin_key or b_isin,
                "resolved_symbol": matched_sym or "",
                "resolution_type": resolution_source,
                "confidence": f"{confidence}%",
                "is_unresolved": (matched_sym is None and resolution_source != "IGNORED"),
            })

            # Look up project entry via canonical symbol or alias lookup
            resolved_proj_key = None
            if matched_sym:
                if matched_sym in project_eq_map:
                    resolved_proj_key = matched_sym
                elif matched_sym in project_eq_alias_lookup:
                    resolved_proj_key = project_eq_alias_lookup[matched_sym]
                elif _normalize_scrip_name(matched_sym) in project_eq_alias_lookup:
                    resolved_proj_key = project_eq_alias_lookup[_normalize_scrip_name(matched_sym)]

            if not resolved_proj_key and comp_name in project_eq_alias_lookup:
                resolved_proj_key = project_eq_alias_lookup[comp_name]
                if not matched_sym:
                    matched_sym = resolved_proj_key
                    resolution_source = "SAVED_ALIAS"
                    confidence = 100

            norm_cn = _normalize_scrip_name(comp_name)
            if not resolved_proj_key and norm_cn in project_eq_alias_lookup:
                resolved_proj_key = project_eq_alias_lookup[norm_cn]
                if not matched_sym:
                    matched_sym = resolved_proj_key
                    resolution_source = "NORMALIZED_MATCH"
                    confidence = 95

            # Execute comparison math
            if resolved_proj_key and resolved_proj_key in project_eq_map:
                proj_data = project_eq_map[resolved_proj_key]
                matched_project_symbols.add(resolved_proj_key)
                p_deliv_pnl = proj_data.get("delivery_pnl", 0.0)
                p_intra_pnl = proj_data.get("intraday_pnl", 0.0)
                p_tot_pnl = proj_data.get("total_pnl", 0.0)

                # Check if multi-row holding (e.g. STCG row and LTCG row for same stock)
                has_multi = (broker_scrip_counts.get(comp_name, 0) > 1)
                i_pnl = proj_data.get("intraday_pnl", 0.0)
                d_pnl = proj_data.get("delivery_pnl", 0.0)
                i_qty = proj_data.get("intra_qty", 0.0)
                d_qty = proj_data.get("deliv_qty", proj_data["qty"])
                
                b_term_display = b_term
                if has_multi and b_term == "STCG":
                    p_cmp_qty = proj_data.get("stcg_qty", d_qty)
                    p_cmp_buy = proj_data.get("stcg_buy_val", proj_data.get("deliv_buy_val", proj_data["buy_val"]))
                    p_cmp_sell = proj_data.get("stcg_sell_val", proj_data.get("deliv_sell_val", proj_data["sell_val"]))
                    p_cmp_pnl = proj_data.get("stcg_pnl", d_pnl)
                    proj_data["deliv_matched"] = True
                elif has_multi and b_term == "LTCG":
                    p_cmp_qty = proj_data.get("ltcg_qty", d_qty)
                    p_cmp_buy = proj_data.get("ltcg_buy_val", proj_data.get("deliv_buy_val", proj_data["buy_val"]))
                    p_cmp_sell = proj_data.get("ltcg_sell_val", proj_data.get("deliv_sell_val", proj_data["sell_val"]))
                    p_cmp_pnl = proj_data.get("ltcg_pnl", d_pnl)
                    proj_data["deliv_matched"] = True
                elif b_term == "Intraday" or (has_multi and (b_term == "Combined" and i_qty > 0 and abs(b_pnl - i_pnl) < abs(b_pnl - d_pnl))):
                    p_cmp_qty = i_qty
                    p_cmp_buy = proj_data.get("intra_buy_val", 0.0)
                    p_cmp_sell = proj_data.get("intra_sell_val", 0.0)
                    p_cmp_pnl = i_pnl
                    b_term_display = "Intraday"
                    proj_data["intra_matched"] = True
                elif not has_multi and i_qty > 0 and abs(b_pnl - i_pnl) < 150.0 and (d_qty == 0 or abs(b_pnl - d_pnl) > 500.0):
                    # Single-row broker statement entry matches Intraday tradebook portion
                    p_cmp_qty = i_qty
                    p_cmp_buy = proj_data.get("intra_buy_val", 0.0)
                    p_cmp_sell = proj_data.get("intra_sell_val", 0.0)
                    p_cmp_pnl = i_pnl
                    b_term_display = "Intraday"
                    proj_data["intra_matched"] = True
                elif has_multi and b_term == "Combined":
                    p_cmp_qty = d_qty
                    p_cmp_buy = proj_data.get("deliv_buy_val", proj_data["buy_val"])
                    p_cmp_sell = proj_data.get("deliv_sell_val", proj_data["sell_val"])
                    p_cmp_pnl = d_pnl
                    b_term_display = "Delivery"
                    proj_data["deliv_matched"] = True
                elif b_term == "STCG" and proj_data.get("stcg_qty", 0.0) > 0 and proj_data.get("ltcg_qty", 0.0) > 0:
                    p_cmp_qty = proj_data.get("stcg_qty", d_qty)
                    p_cmp_buy = proj_data.get("stcg_buy_val", proj_data.get("deliv_buy_val", proj_data["buy_val"]))
                    p_cmp_sell = proj_data.get("stcg_sell_val", proj_data.get("deliv_sell_val", proj_data["sell_val"]))
                    p_cmp_pnl = proj_data.get("stcg_pnl", d_pnl)
                    b_term_display = "STCG"
                    proj_data["deliv_matched"] = True
                elif b_term == "LTCG" and proj_data.get("ltcg_qty", 0.0) > 0 and proj_data.get("stcg_qty", 0.0) > 0:
                    p_cmp_qty = proj_data.get("ltcg_qty", d_qty)
                    p_cmp_buy = proj_data.get("ltcg_buy_val", proj_data.get("deliv_buy_val", proj_data["buy_val"]))
                    p_cmp_sell = proj_data.get("ltcg_sell_val", proj_data.get("deliv_sell_val", proj_data["sell_val"]))
                    p_cmp_pnl = proj_data.get("ltcg_pnl", d_pnl)
                    b_term_display = "LTCG"
                    proj_data["deliv_matched"] = True
                elif b_term in ("STCG", "LTCG", "Delivery"):
                    p_cmp_qty = d_qty
                    p_cmp_buy = proj_data.get("deliv_buy_val", proj_data["buy_val"])
                    p_cmp_sell = proj_data.get("deliv_sell_val", proj_data["sell_val"])
                    p_cmp_pnl = d_pnl
                    b_term_display = b_term
                    proj_data["deliv_matched"] = True
                else:
                    p_cmp_qty = proj_data["qty"]
                    p_cmp_buy = proj_data["buy_val"]
                    p_cmp_sell = proj_data["sell_val"]
                    p_cmp_pnl = p_tot_pnl
                    b_term_display = b_term
                    proj_data["deliv_matched"] = True

                diff = round(b_pnl - p_cmp_pnl, 2)

                # Proportional tax allocation based on turnover
                stock_turnover = proj_data["buy_val"] + proj_data["sell_val"]
                allocated_tax = (
                    round((stock_turnover / total_project_turnover) * tot_charges, 2)
                    if total_project_turnover > 0
                    else 0.0
                )
                net_variance = round(diff + allocated_tax, 2)

                # Check rounding tolerance (handles fractional sub-rupee rounding across high volumes like CUB)
                is_rounding_diff = False
                if b_qty > 0 and p_cmp_qty > 0:
                    unit_b_buy = b_buy / b_qty
                    unit_p_buy = p_cmp_buy / p_cmp_qty
                    unit_b_sell = b_sell / b_qty
                    unit_p_sell = p_cmp_sell / p_cmp_qty
                    if abs(unit_b_buy - unit_p_buy) < 0.02 and abs(unit_b_sell - unit_p_sell) < 0.02:
                        is_rounding_diff = True

                # 3-Way Vector Comparison: Quantity, Buy Value, and Sell Value
                qty_matched = abs(b_qty - p_cmp_qty) < 0.001
                buy_val_diff = round(b_buy - p_cmp_buy, 2)
                sell_val_diff = round(b_sell - p_cmp_sell, 2)

                is_exact_match = qty_matched and abs(diff) <= 2.0 and abs(buy_val_diff) <= 5.0 and abs(sell_val_diff) <= 5.0
                unmatched_q = unmatched_qty_by_canon.get(resolved_proj_key, 0.0)

                if (is_exact_match or (qty_matched and is_rounding_diff)) and unmatched_q < 0.001:
                    matched_count += 1
                    diag = "Exact Trade Match" if is_exact_match else "Match within per-share rounding"
                    status_str = "MATCHED"
                elif (qty_matched and unmatched_q < 0.001 and abs(buy_val_diff) <= 5.0
                      and b_sell > 0 and abs(sell_val_diff) <= 0.001 * b_sell):
                    matched_count += 1
                    status_str = "MATCHED_WITH_TAX"
                    diag = (f"Matched except ₹{sell_val_diff:,.2f} in sale value (≤0.1%): brokerage is inside the "
                            f"tradebook net rate but inside the broker's charges, not its sale rate")
                else:
                    discrepancy_count += 1
                    if unmatched_q > 0.001:
                        diag = (
                            f"Opening lot missing: {unmatched_q:g} share(s) sold with no matching buy in the "
                            f"uploaded tradebook. Upload older tradebooks, or record the opening lot with its "
                            f"real buy date and cost."
                        )
                    elif not qty_matched:
                        if b_qty > p_cmp_qty:
                            diag = f"Missing {b_qty - p_cmp_qty:g} sold shares in tradebook (e.g. Buyback / Tender)"
                        else:
                            diag = f"Excess {p_cmp_qty - b_qty:g} sold shares in project"
                    elif abs(buy_val_diff) > 5.0:
                        if p_cmp_buy < 0.01 and matched_sym in adverse_fno_underlyings:
                            diag = f"🛡️ Possible Adverse F&O Physical Delivery ({matched_sym}) (System: ₹{p_cmp_buy:,.2f} vs Broker: ₹{b_buy:,.2f})"
                        else:
                            diag = f"Cost Basis Variance (System: ₹{p_cmp_buy:,.2f} vs Broker: ₹{b_buy:,.2f})"
                    else:
                        diag = "P&L Variance (Check Corporate Actions, Buy Cost, or Physical Settlement)"
                    status_str = "DISCREPANCY"

                equity_comparison.append({
                    "symbol": matched_sym,
                    "company_name": comp_name,
                    "term": b_term_display,
                    "broker_qty": b_qty,
                    "project_qty": p_cmp_qty,
                    "broker_buy_val": b_buy,
                    "project_buy_val": p_cmp_buy,
                    "broker_sell_val": b_sell,
                    "project_sell_val": p_cmp_sell,
                    "broker_pnl": b_pnl,
                    "delivery_pnl": p_deliv_pnl,
                    "intraday_pnl": p_intra_pnl,
                    "project_pnl": p_cmp_pnl,
                    "difference": diff,
                    "allocated_tax": allocated_tax,
                    "net_variance": net_variance,
                    "status": status_str,
                    "diagnosis": diag,
                    "match_source": resolution_source,
                    "broker_isin": isin_key,
                    "unmatched_qty": round(unmatched_q, 4),
                    "project_symbols": sorted(proj_data.get("raw_names", [])),
                })
            elif resolution_source == "IGNORED":
                pass
            elif matched_sym:
                # Stock symbol was recognized (via ISIN, alias, or exact name), but has no closed sales in project tradebook for this period
                discrepancy_count += 1
                status_str = "MISSING_IN_TRADEBOOK"
                diag = f"📅 Missing Tradebook Sale: Identified as {matched_sym} ({resolution_source}), but no closed sell trade is recorded in tradebook for this statement period."
                equity_comparison.append({
                    "symbol": matched_sym,
                    "company_name": comp_name,
                    "term": b_term,
                    "broker_qty": b_qty,
                    "project_qty": 0.0,
                    "broker_buy_val": b_buy,
                    "project_buy_val": 0.0,
                    "broker_sell_val": b_sell,
                    "project_sell_val": 0.0,
                    "broker_pnl": b_pnl,
                    "delivery_pnl": 0.0,
                    "intraday_pnl": 0.0,
                    "project_pnl": 0.0,
                    "difference": b_pnl,
                    "allocated_tax": 0.0,
                    "net_variance": b_pnl,
                    "status": status_str,
                    "diagnosis": diag,
                    "match_source": resolution_source,
                    "broker_isin": isin_key,
                    "unmatched_qty": 0.0,
                    "project_symbols": [],
                })
            else:
                # Stock not recognized
                clean_comp = _normalize_scrip_name(comp_name)
                is_known_in_system = (
                    comp_name in all_user_txn_symbols
                    or any(_normalize_scrip_name(s) == clean_comp for s in all_user_txn_symbols)
                    or (isin_key and isin_key in isin_to_canonical)
                    or comp_name in user_alias_map
                    or comp_name in global_alias_map
                )

                discrepancy_count += 1
                if is_known_in_system:
                    status_str = "MISSING_IN_TRADEBOOK"
                    diag = "📅 Missing Tradebook Sale: Stock is recognized, but no closed sell trade is recorded in tradebook for this statement period."
                    match_src = "MISSING_IN_TRADEBOOK"
                else:
                    status_str = "UNMAPPED_SCRIP"
                    diag = "🔤 Unmapped Scrip: Scrip name/ISIN not recognized in system master or tradebook. Set mapping in 'Scrip Mapping' tab."
                    match_src = "UNRESOLVED"

                equity_comparison.append({
                    "symbol": comp_name,
                    "company_name": comp_name,
                    "term": b_term,
                    "broker_qty": b_qty,
                    "project_qty": 0.0,
                    "broker_buy_val": b_buy,
                    "project_buy_val": 0.0,
                    "broker_sell_val": b_sell,
                    "project_sell_val": 0.0,
                    "broker_pnl": b_pnl,
                    "delivery_pnl": 0.0,
                    "intraday_pnl": 0.0,
                    "project_pnl": 0.0,
                    "difference": b_pnl,
                    "allocated_tax": 0.0,
                    "net_variance": b_pnl,
                    "status": status_str,
                    "diagnosis": diag,
                    "match_source": match_src,
                    "broker_isin": isin_key,
                    "unmatched_qty": 0.0,
                    "project_symbols": [],
                })

        synthetic_eq_syms_in_period = set()
        real_eq_syms_in_period = set()
        try:
            synth_rows = db.execute(
                text("""
                    SELECT UPPER(symbol), source_file
                    FROM transactions
                    WHERE user_id = :uid
                      AND (:fdate = '' OR trade_date >= :fdate)
                      AND (:tdate = '' OR trade_date <= :tdate)
                """),
                {"uid": user_id, "fdate": from_date or "", "tdate": to_date or ""},
            ).fetchall()
            _SYNTH_SOURCES = {"Sell_Reconciliation", "Manual_Reconciliation", "PL_Reconciliation_AutoAlign"}
            for sr in synth_rows:
                s_name = str(sr[0] or "").strip().upper()
                if not s_name:
                    continue
                if str(sr[1] or "") in _SYNTH_SOURCES:
                    synthetic_eq_syms_in_period.add(s_name)
                else:
                    real_eq_syms_in_period.add(s_name)
        except Exception:
            pass

        # Stocks present in Project FIFO P&L but missing from Broker report (or unmatched Delivery portions)
        for rem_sym in all_eq_symbols:
            p_rem = project_eq_map[rem_sym]
            is_unmatched_full = (rem_sym not in matched_project_symbols)
            has_unmatched_deliv = (rem_sym in matched_project_symbols and p_rem.get("intra_matched") and p_rem.get("deliv_qty", 0.0) > 0 and not p_rem.get("deliv_matched"))

            if is_unmatched_full or has_unmatched_deliv:
                rem_qty = p_rem["deliv_qty"] if has_unmatched_deliv else p_rem["qty"]
                rem_buy = p_rem["deliv_buy_val"] if has_unmatched_deliv else p_rem["buy_val"]
                rem_sell = p_rem["deliv_sell_val"] if has_unmatched_deliv else p_rem["sell_val"]
                rem_pnl = p_rem["delivery_pnl"] if has_unmatched_deliv else p_rem["total_pnl"]

                raw_pool = {rem_sym} | {str(rn).strip().upper() for rn in p_rem.get("raw_names", ()) if rn}
                has_synthetic = any(s in synthetic_eq_syms_in_period for s in raw_pool)
                has_real_trades = any(s in real_eq_syms_in_period for s in raw_pool)
                diag_msg = (
                    "Contains synthetic reconciliation entry (Sell_Reconciliation / AutoAlign) not in this broker statement"
                    if has_synthetic
                    else "Traded in project but not reported in this broker statement"
                )

                discrepancy_count += 1
                stock_turnover = rem_buy + rem_sell
                allocated_tax = (
                    round((stock_turnover / total_project_turnover) * tot_charges, 2)
                    if total_project_turnover > 0
                    else 0.0
                )
                equity_comparison.append({
                    "symbol": rem_sym,
                    "company_name": rem_sym,
                    "term": "Delivery" if has_unmatched_deliv else "Combined",
                    "broker_qty": 0.0,
                    "project_qty": rem_qty,
                    "broker_buy_val": 0.0,
                    "project_buy_val": rem_buy,
                    "broker_sell_val": 0.0,
                    "project_sell_val": rem_sell,
                    "broker_pnl": 0.0,
                    "delivery_pnl": p_rem.get("delivery_pnl", 0.0),
                    "intraday_pnl": p_rem.get("intraday_pnl", 0.0),
                    "project_pnl": rem_pnl,
                    "difference": round(0.0 - rem_pnl, 2),
                    "allocated_tax": allocated_tax,
                    "net_variance": round(0.0 - rem_pnl + allocated_tax, 2),
                    "status": "EXTRA_IN_PROJECT",
                    "diagnosis": diag_msg,
                    "match_source": "PROJECT_ONLY",
                    "has_synthetic": has_synthetic,
                    "has_real_trades": has_real_trades,
                    "unmatched_qty": round(unmatched_qty_by_canon.get(rem_sym, 0.0), 4),
                    "project_symbols": sorted(raw_pool),
                })

        # Sort: Discrepancies first, then descending by absolute variance
        equity_comparison.sort(key=lambda x: (0 if x["status"] not in ("MATCHED", "MATCHED_WITH_TAX") else 1, -abs(x["difference"])))

        # ── 7. Compare F&O Underlyings & Contracts (Contract-Level Precision) ─
        fno_comparison = []
        matched_project_contracts = set()

        # Build fast lookup by normalized symbol for exact O(1) contract matching
        project_fno_by_sym = {}
        for p_k, p_val in project_fno_contracts.items():
            sym_raw = p_val.get("symbol", "")
            if sym_raw:
                c_sym_clean = re.sub(r"[^A-Z0-9]", "", sym_raw.upper())
                if c_sym_clean:
                    project_fno_by_sym[c_sym_clean] = (p_k, p_val)

        month_map = {
            "JAN": "01", "FEB": "02", "MAR": "03", "APR": "04",
            "MAY": "05", "JUN": "06", "JUL": "07", "AUG": "08",
            "SEP": "09", "OCT": "10", "NOV": "11", "DEC": "12"
        }

        broker_fno_adj_total = 0.0
        for f_row in broker_fno_rows:
            und = str(f_row.get("symbol", "")).strip().upper()
            cname = str(f_row.get("contract_name", und))
            f_bch = float(f_row.get("buy_charges", 0.0) or 0.0)
            f_sch = float(f_row.get("sell_charges", 0.0) or 0.0)
            broker_charges_added_back += f_bch + f_sch
            b_pnl = float(f_row.get("total_pnl", 0.0)) + f_bch + f_sch
            broker_fno_adj_total += b_pnl
            b_qty = float(f_row.get("qty", 0.0))
            b_exp = f_row.get("expiry")
            b_type = f_row.get("instrument_type") or f_row.get("option_type")
            b_strike = f_row.get("strike", 0.0)

            c_key = _normalize_fno_contract_key(und, b_exp, b_type, b_strike)
            p_fno = None
            matched_ckey = None

            # Tier 1: Direct Contract Symbol Match (e.g. BSE26APR3000CE == BSE26APR3000CE)
            norm_cname = re.sub(r"[^A-Z0-9]", "", cname.upper())
            if norm_cname in project_fno_by_sym:
                cand_k, cand_v = project_fno_by_sym[norm_cname]
                if cand_k not in matched_project_contracts:
                    p_fno = cand_v
                    matched_ckey = cand_k

            # Tier 2: Composite Key Match
            if not p_fno and c_key in project_fno_contracts and c_key not in matched_project_contracts:
                p_fno = project_fno_contracts[c_key]
                matched_ckey = c_key

            # Tier 3: Match without strike if FUT
            if not p_fno and (str(b_type).upper() in ("FUT", "FUTURES", "XX") or float(b_strike or 0) == 0):
                c_key_fut = _normalize_fno_contract_key(und, b_exp, "FUT", 0.0)
                if c_key_fut in project_fno_contracts and c_key_fut not in matched_project_contracts:
                    p_fno = project_fno_contracts[c_key_fut]
                    matched_ckey = c_key_fut

            # Tier 4: Match by Underlying + Instrument Type + Strike + Expiry Month
            if not p_fno:
                norm_und = _normalize_fno_underlying(und)
                clean_type = "FUT" if str(b_type).upper() in ("FUT", "FUTURES", "XX") else ("CE" if str(b_type).upper() in ("CE", "CALL") else ("PE" if str(b_type).upper() in ("PE", "PUT") else str(b_type).upper()))
                b_strike_f = float(b_strike or 0.0)
                exp_token = str(b_exp or "").upper()
                for pk, p_entry in project_fno_contracts.items():
                    if pk not in matched_project_contracts:
                        p_und = _normalize_fno_underlying(p_entry["underlying"])
                        p_type = p_entry["instrument_type"].upper()
                        p_strike = float(p_entry["strike"])
                        if norm_und == p_und and (clean_type == p_type or not clean_type) and (abs(b_strike_f - p_strike) < 0.1 or clean_type == "FUT"):
                            p_exp = str(p_entry["expiry"])
                            p_dt = p_exp[:7]  # YYYY-MM
                            matched_m = False
                            for mname, mnum in month_map.items():
                                if mname in exp_token and mnum in p_dt:
                                    matched_m = True
                                    break
                            if matched_m or not exp_token:
                                p_fno = p_entry
                                matched_ckey = pk
                                break

            # Tier 5: Substring / Token Match Fallback
            if not p_fno:
                for pk, p_entry in project_fno_contracts.items():
                    if pk not in matched_project_contracts:
                        clean_pk = re.sub(r"[^A-Z0-9]", "", pk)
                        clean_sym = re.sub(r"[^A-Z0-9]", "", p_entry.get("symbol", "").upper())
                        if (clean_sym and clean_sym == norm_cname) or (clean_pk and clean_pk in norm_cname) or (norm_cname and norm_cname in clean_pk):
                            p_fno = p_entry
                            matched_ckey = pk
                            break

            b_buy = float(f_row.get("buy_value", 0.0) or 0.0) - f_bch
            b_sell = float(f_row.get("sell_value", 0.0) or 0.0) + f_sch

            if p_fno:
                matched_project_contracts.add(matched_ckey)
                p_pnl = p_fno["gross_pnl"]
                p_qty = p_fno["qty"]
                diff = round(b_pnl - p_pnl, 2)
                per_sh = round(diff / b_qty, 2) if b_qty > 0 else 0.0
                diag_msg = "Exact Contract Match" if abs(diff) <= 200.0 else f"Variance of ₹{diff:,.2f} ({per_sh:+,.2f}/sh - Corporate Action / Price Diff)"
                fno_comparison.append({
                    "contract": cname,
                    "underlying": p_fno["underlying"],
                    "broker_qty": b_qty if b_qty > 0 else p_qty,
                    "project_qty": p_qty,
                    "broker_buy_val": b_buy,
                    "broker_sell_val": b_sell,
                    "broker_pnl": b_pnl,
                    "project_pnl": p_pnl,
                    "difference": diff,
                    "status": "MATCHED" if abs(diff) <= 200.0 else "DISCREPANCY",
                    "diagnosis": diag_msg,
                    "expiry": b_exp or p_fno.get("expiry", ""),
                    "instrument_type": b_type or p_fno.get("instrument_type", ""),
                    "strike": b_strike or p_fno.get("strike", 0.0),
                })
            else:
                fno_comparison.append({
                    "contract": cname,
                    "underlying": und,
                    "broker_qty": b_qty,
                    "project_qty": 0.0,
                    "broker_buy_val": b_buy,
                    "broker_sell_val": b_sell,
                    "broker_pnl": b_pnl,
                    "project_pnl": 0.0,
                    "difference": b_pnl,
                    "status": "EXTRA_IN_BROKER",
                    "diagnosis": "Traded at broker but missing in project tradebook",
                    "expiry": b_exp or "",
                    "instrument_type": b_type or "",
                    "strike": b_strike or 0.0,
                })

        for rem_key, p_rem in project_fno_contracts.items():
            if rem_key not in matched_project_contracts:
                fno_comparison.append({
                    "contract": p_rem.get("symbol", rem_key),
                    "underlying": p_rem["underlying"],
                    "broker_qty": p_rem["qty"],
                    "project_qty": p_rem["qty"],
                    "broker_buy_val": 0.0,
                    "broker_sell_val": 0.0,
                    "broker_pnl": 0.0,
                    "project_pnl": p_rem["gross_pnl"],
                    "difference": round(0.0 - p_rem["gross_pnl"], 2),
                    "status": "EXTRA_IN_PROJECT",
                    "diagnosis": "Traded in project but not reported in broker statement",
                    "expiry": p_rem.get("expiry", ""),
                    "instrument_type": p_rem.get("instrument_type", ""),
                    "strike": p_rem.get("strike", 0.0),
                })

        # Build dedicated F&O Contract Mapping & Verification table
        fno_mapping_table = []
        for fc in fno_comparison:
            c_name = fc.get("contract", "")
            c_und = fc.get("underlying", "")
            c_stat = fc.get("status", "")
            fno_mapping_table.append({
                "broker_contract": c_name,
                "underlying": c_und,
                "expiry": str(fc.get("expiry", "") or ""),
                "instrument_type": str(fc.get("instrument_type", "") or ""),
                "strike": float(fc.get("strike", 0.0) or 0.0),
                "broker_qty": fc.get("broker_qty", 0.0),
                "broker_pnl": fc.get("broker_pnl", 0.0),
                "project_pnl": fc.get("project_pnl", 0.0),
                "status": c_stat,
                "diagnosis": fc.get("diagnosis", ""),
                "is_matched": (c_stat == "MATCHED"),
                "confidence": "100%" if c_stat == "MATCHED" else "0%",
            })

        fno_comparison.sort(key=lambda x: (0 if x["status"] != "MATCHED" else 1, -abs(x["difference"])))

        # ── 8. Check Data Coverage & Construct User Reminders ────────────────
        reminders = []
        if user_reminder:
            reminders.append(user_reminder)

        coverage_health = {
            "has_txn_records": False,
            "txn_min_date": None,
            "txn_max_date": None,
            "txn_total_count": 0,
            "statement_from_date": from_date,
            "statement_to_date": to_date,
            "has_ledger_records": False,
            "ledger_period_count": 0,
            "is_txn_range_mismatch": False,
            "mismatch_message": "",
        }

        if from_date and to_date:
            txn_bounds = db.execute(
                text("SELECT MIN(trade_date) as min_dt, MAX(trade_date) as max_dt, COUNT(*) as cnt FROM transactions WHERE user_id = :uid"),
                {"uid": user_id}
            ).fetchone()

            if txn_bounds and txn_bounds.cnt:
                coverage_health["has_txn_records"] = True
                coverage_health["txn_min_date"] = str(txn_bounds.min_dt)
                coverage_health["txn_max_date"] = str(txn_bounds.max_dt)
                coverage_health["txn_total_count"] = int(txn_bounds.cnt)

            if not txn_bounds or txn_bounds.cnt == 0:
                coverage_health["is_txn_range_mismatch"] = True
                coverage_health["mismatch_message"] = "No tradebook transactions uploaded yet."
                reminders.append(
                    f"⚠️ **Missing Transaction Tradebook**: No transaction tradebook has been uploaded yet. "
                    f"Please upload your broker transaction file covering `{from_date}` to `{to_date}` to compute system FIFO P&L."
                )
            else:
                min_dt = str(txn_bounds.min_dt)
                max_dt = str(txn_bounds.max_dt)
                if max_dt < from_date or min_dt > to_date:
                    coverage_health["is_txn_range_mismatch"] = True
                    coverage_health["mismatch_message"] = (
                        f"Uploaded tradebook covers {min_dt} to {max_dt}, which does not cover this statement period ({from_date} to {to_date})."
                    )
                    reminders.append(
                        f"⚠️ **Transaction Date Range Mismatch**: Your uploaded transactions cover `{min_dt}` to `{max_dt}`, "
                        f"which does not cover this P&L statement period (`{from_date}` to `{to_date}`). "
                        f"Transaction records for this period are missing."
                    )
                elif max_dt < to_date:
                    coverage_health["is_txn_range_mismatch"] = True
                    coverage_health["mismatch_message"] = (
                        f"Uploaded tradebook ends on {max_dt}, while statement runs until {to_date}. Trades after {max_dt} cannot be matched."
                    )
                elif len(project_eq_map) == 0 and len(project_fno_map) == 0 and (len(broker_eq_rows) > 0 or len(broker_fno_rows) > 0):
                    reminders.append(
                        f"⚠️ **Missing Period Transactions**: Found 0 closed trades in project tradebook between `{from_date}` and `{to_date}` "
                        f"while broker reports trading P&L. Please upload transaction records for this period."
                    )

            tot_ledger_cnt = db.execute(
                text("SELECT COUNT(*) as cnt FROM ledger_entries WHERE user_id = :uid"),
                {"uid": user_id}
            ).fetchone().cnt

            ledger_bounds = db.execute(
                text("SELECT COUNT(*) as cnt FROM ledger_entries WHERE user_id = :uid AND date >= :fdate AND date <= :tdate"),
                {"uid": user_id, "fdate": from_date, "tdate": to_date}
            ).fetchone()

            coverage_health["has_ledger_records"] = bool(tot_ledger_cnt > 0)
            coverage_health["ledger_period_count"] = int(ledger_bounds.cnt) if ledger_bounds else 0

            if tot_ledger_cnt == 0:
                reminders.append(
                    f"⚠️ **Missing Financial Ledger**: No financial ledger statement uploaded. "
                    f"Please upload your broker ledger statement for `{from_date}` to `{to_date}` to reconcile charges, statutory taxes, and true cash take-home."
                )
            elif ledger_bounds and ledger_bounds.cnt == 0:
                reminders.append(
                    f"⚠️ **Missing Period Ledger Entries**: No ledger entries found between `{from_date}` and `{to_date}`. "
                    f"Please upload your ledger statement for this date range to include clearing settlements and taxes."
                )

        final_reminder = "\n\n".join(reminders) if reminders else None

        # Fetch Raw Ledger entries for Drilldown Tab
        raw_ledger_entries = []
        try:
            ledger_rows_query = text("""
                SELECT date, particular, description, voucher_type, debit, credit, balance, category, settlement_number
                FROM ledger_entries
                WHERE user_id = :uid
                  AND date >= :fdate
                  AND date <= :tdate
                ORDER BY date ASC, id ASC
            """)
            raw_ledger_records = db.execute(
                ledger_rows_query, {"uid": user_id, "fdate": from_date, "tdate": to_date}
            ).fetchall()
            for r in raw_ledger_records:
                raw_ledger_entries.append({
                    "date": str(r.date),
                    "particular": str(r.particular or r.description or ""),
                    "voucher_type": str(r.voucher_type or ""),
                    "category": str(r.category or "OTHER"),
                    "debit": float(r.debit or 0.0),
                    "credit": float(r.credit or 0.0),
                    "balance": float(r.balance or 0.0) if r.balance is not None else None,
                    "settlement_no": str(r.settlement_number or ""),
                })
        except Exception as le_err:
            logger.warning(f"Error fetching raw ledger entries: {le_err}")

        # Period Capital Flows (Buys Cash Outflow vs Sells Cash Inflow) for Visual Waterfall
        buy_turnover = 0.0
        sell_turnover = 0.0
        try:
            cap_query = text("""
                SELECT
                    SUM(CASE WHEN UPPER(trade_type) = 'BUY' THEN price * quantity ELSE 0 END) as buy_turnover,
                    SUM(CASE WHEN UPPER(trade_type) = 'SELL' THEN price * quantity ELSE 0 END) as sell_turnover
                FROM transactions
                WHERE user_id = :uid
                  AND trade_date >= :fdate
                  AND trade_date <= :tdate
            """)
            cap_res = db.execute(cap_query, {"uid": user_id, "fdate": from_date, "tdate": to_date}).fetchone()
            if cap_res:
                buy_turnover = float(cap_res.buy_turnover or 0.0)
                sell_turnover = float(cap_res.sell_turnover or 0.0)
        except Exception as ce:
            logger.warning(f"Error querying period capital flows: {ce}")
        net_trade_cash_movement = round(sell_turnover - buy_turnover, 2)

        # ── 9. Consolidated 3-Way Summary Math ───────────────────────────────
        b_tot_eq = round(sum(r["total_pnl"] for r in broker_eq_rows), 2) if effective_eq else 0.0
        b_tot_fno = round(broker_fno_adj_total, 2) if effective_fno else 0.0
        b_grand_pnl = b_tot_eq + b_tot_fno

        p_tot_eq = sum(r["delivery_pnl"] + r["intraday_pnl"] for r in project_eq_map.values()) if effective_eq else 0.0
        p_tot_fno = sum(r["gross_pnl"] for r in project_fno_map.values()) if effective_fno else 0.0
        p_grand_pnl = p_tot_eq + p_tot_fno

        variance = round(b_grand_pnl - p_grand_pnl, 2)

        tot_charges = float(ledger_recon.get("total_charges", 0.0))
        dp_charges = float(ledger_recon.get("dp_charges", 0.0))
        brokerage_charges = float(ledger_recon.get("brokerage_charges", 0.0))
        interest_charges = float(ledger_recon.get("interest_charges", 0.0))
        other_charges = float(ledger_recon.get("other_charges", 0.0))
        eq_net_settlement = float(ledger_recon.get("eq_net", 0.0))
        fno_net_settlement = float(ledger_recon.get("fno_net", 0.0))
        total_exchange_settlement = eq_net_settlement + fno_net_settlement

        true_net_gain = round(b_grand_pnl - broker_charges_added_back - tot_charges, 2)

        # Build clean master stock list for UI dropdown (strictly canonical symbols only, no ISINs or raw scrips)
        clean_master_symbols = set()
        for cs in isin_to_canonical.values():
            if cs and re.match(r"^[A-Z][A-Z0-9&-]{1,19}$", cs) and not (len(cs) == 12 and cs.startswith("IN")):
                clean_master_symbols.add(cs)
        for ts in all_user_txn_symbols:
            if ts and re.match(r"^[A-Z][A-Z0-9&-]{1,19}$", ts) and not (len(ts) == 12 and ts.startswith("IN")):
                clean_master_symbols.add(ts)
        for gn in global_alias_map.values():
            if gn and re.match(r"^[A-Z][A-Z0-9&-]{1,19}$", gn) and not (len(gn) == 12 and gn.startswith("IN")):
                clean_master_symbols.add(gn)
        try:
            nse_rows = db.execute(text("""
                SELECT DISTINCT symbol_root
                FROM scrip_master_cache
                WHERE exch='N' AND exch_type='C' AND series='EQ' AND symbol_root IS NOT NULL AND symbol_root != ''
            """)).fetchall()
            for nr in nse_rows:
                s = str(nr[0] or "").strip().upper()
                if s and re.match(r"^[A-Z][A-Z0-9&-]{1,19}$", s) and not (len(s) == 12 and s.startswith("IN")):
                    clean_master_symbols.add(s)
        except Exception:
            pass

        # Explicitly ensure top market symbols including INFY/INFOSYS are present
        for key_sym in ["INFY", "INFOSYS", "HCLTECH", "TCS", "WIPRO", "RELIANCE", "BAJAJ-AUTO", "BAJAJHFL", "DIVISLAB"]:
            clean_master_symbols.add(key_sym)

        master_stock_list = sorted(list(clean_master_symbols))

        acc_res = _apply_acceptances(db, user_id, broker, from_date, to_date, equity_comparison, fno_comparison)
        discrepancy_count = max(0, discrepancy_count - acc_res["eq_rows"])

        # Build proven-cause pre-fill & classification metadata using stored broker_pnl_lots
        ev_file_hash = str((evidence.get("summary") or {}).get("file_hash") or "")
        ev_eq_lots, ev_eq_opening, ev_fno_starred = _lot_evidence_for_hash(db, user_id, ev_file_hash)

        proven_items: list[dict] = []
        auto_resolvable_count = 0
        processed_scrips: set[str] = set()
        for eq_r in equity_comparison:
            st_code = str(eq_r.get("status") or "")
            if st_code in ("MATCHED", "MATCHED_WITH_TAX", "ACCEPTED"):
                continue
            sym = str(eq_r.get("symbol") or "").strip().upper()
            comp_raw = str(eq_r.get("company_name") or "").strip().upper()
            isin_k = str(eq_r.get("broker_isin") or "").strip().upper()
            uq = float(eq_r.get("unmatched_qty") or 0.0)
            b_q = float(eq_r.get("broker_qty") or 0.0)
            p_q = float(eq_r.get("project_qty") or 0.0)
            b_buy = float(eq_r.get("broker_buy_val") or 0.0)
            p_buy = float(eq_r.get("project_buy_val") or 0.0)
            diff_val = float(eq_r.get("difference") or 0.0)

            lots_pool = ev_eq_lots.get(isin_k) or ev_eq_lots.get(comp_raw) or ev_eq_lots.get(sym) or []
            open_pool = ev_eq_opening.get(comp_raw) or ev_eq_opening.get(sym) or []
            processed_scrips.update({comp_raw, sym})
            ev_res = {"auto": [], "ca_lots": [], "ambiguous": []}
            if lots_pool or open_pool:
                ev_res = _evidence_missing_lots(
                    db, user_id, sym, isin_k, eq_r.get("project_symbols"),
                    lots_pool, open_pool, from_date, to_date,
                )
            auto_lots = ev_res["auto"]

            if auto_lots:
                tot_q = sum(x["qty"] for x in auto_lots)
                w_price = round(sum(x["qty"] * x["price"] for x in auto_lots) / tot_q, 4) if tot_q > 0 else 0.0
                cause = "STARRED_LOT" if any(x["flag"] == "*" for x in auto_lots) else "OPENING_LOT"
                eq_r.update(
                    suggested_buy_date=auto_lots[0]["date"],
                    suggested_buy_price=w_price,
                    suggested_lots=auto_lots,
                    proven_cause=cause,
                    proven_label=f"{cause}: {len(auto_lots)} broker lot(s), earliest {auto_lots[0]['date']}",
                )
                auto_resolvable_count += 1
                proven_items.append({
                    "segment": "EQ", "symbol": sym, "cause": cause, "resolvable": True,
                    "detail": f"Add {tot_q:g} via {len(auto_lots)} broker lot(s) (earliest {auto_lots[0]['date']} @ ₹{w_price:,.2f})",
                    "variance": diff_val,
                })
            else:
                if ev_res["ca_lots"]:
                    cause_name = "CORPORATE_ACTION_LOT"
                    detail = (
                        f"Broker shows {len(ev_res['ca_lots'])} nil-cost lot(s) (bonus/demerger) missing in project — "
                        f"check the corporate action and ISIN mapping; not added automatically"
                    )
                elif ev_res.get("ambiguous"):
                    cause_name = "AMBIGUOUS_LOT"
                    detail = (
                        "; ".join(sorted({a["reason"] for a in ev_res["ambiguous"]}))[:300]
                        + " — check this scrip's lots by hand; nothing added automatically"
                    )
                elif abs(b_buy) < 0.01 and p_buy > 5.0 and abs(b_q - p_q) < 0.01:
                    cause_name = "BROKER_DISPUTED"
                    detail = "Broker shows nil cost while project holds documented buy cost"
                elif uq > 0.001 or (lots_pool or open_pool):
                    cause_name = "NEEDS_OLDER_TRADEBOOK"
                    detail = (
                        f"Opening lot missing ({uq:g} sh) — no dated broker lot in this file; upload the older "
                        f"tradebook or the broker P&L for the year of purchase"
                        if uq > 0.001 else str(eq_r.get("diagnosis") or st_code)
                    )
                else:
                    cause_name = "NEEDS_REVIEW"
                    detail = str(eq_r.get("diagnosis") or st_code)
                eq_r.update(
                    suggested_buy_date="",
                    suggested_buy_price=None,
                    suggested_lots=[],
                    proven_cause=cause_name,
                    proven_label=detail,
                )
                proven_items.append({
                    "segment": "EQ", "symbol": sym, "cause": cause_name,
                    "resolvable": False, "detail": detail, "variance": diff_val,
                })

        # Opening Position lots for stocks with no discrepancy row (held, never sold in the period)
        for o_scrip, o_pool in ev_eq_opening.items():
            if o_scrip in processed_scrips:
                continue
            res_o = _evidence_missing_lots(
                db, user_id, o_scrip, "", [o_scrip],
                ev_eq_lots.get(o_scrip, []), o_pool, from_date, to_date,
            )
            if res_o["auto"]:
                auto_resolvable_count += 1
                proven_items.append({
                    "segment": "EQ", "symbol": o_scrip, "cause": "OPENING_POSITION_LOT", "resolvable": True,
                    "detail": (
                        f"{len(res_o['auto'])} lot(s) held on {from_date} missing in tradebook "
                        f"(earliest {res_o['auto'][0]['date']})"
                    ),
                    "variance": 0.0,
                })

        for f_r in fno_comparison:
            if str(f_r.get("status") or "") in ("MATCHED", "ACCEPTED"):
                continue
            cname = str(f_r.get("contract") or "").strip()
            und = str(f_r.get("underlying") or "").strip().upper()
            diff_val = float(f_r.get("difference") or 0.0)
            starred_list = ev_fno_starred.get(cname.upper()) or []
            if starred_list:
                f_r["proven_cause"] = "FNO_CA_ADJUSTMENT"
                auto_resolvable_count += 1
                proven_items.append({
                    "segment": "FNO", "symbol": cname, "cause": "FNO_CA_ADJUSTMENT", "resolvable": True,
                    "detail": f"Apply {len(starred_list)} broker-marked (*) CA adjustment lot(s)", "variance": diff_val,
                })
            else:
                try:
                    _, exp_err = _plan_fno_action(db, user_id, "CLOSE_AT_EXPIRY", {
                        "symbol": cname, "underlying": und,
                        "broker_qty": f_r.get("broker_qty", 0),
                        "broker_buy_val": f_r.get("broker_buy_val", 0),
                        "broker_sell_val": f_r.get("broker_sell_val", 0),
                        "expiry": f_r.get("expiry", ""),
                        "instrument_type": f_r.get("instrument_type", ""),
                        "strike": f_r.get("strike", 0),
                    }, broker)
                except Exception:
                    exp_err = "skipped"
                if not exp_err:
                    f_r["proven_cause"] = "FNO_EXPIRY_CLOSE"
                    auto_resolvable_count += 1
                    proven_items.append({
                        "segment": "FNO", "symbol": cname, "cause": "FNO_EXPIRY_CLOSE", "resolvable": True,
                        "detail": "Add missing expiry settlement leg on expiry date", "variance": diff_val,
                    })
                else:
                    f_r["proven_cause"] = "NEEDS_OLDER_TRADEBOOK"
                    proven_items.append({
                        "segment": "FNO", "symbol": cname, "cause": "NEEDS_OLDER_TRADEBOOK", "resolvable": False,
                        "detail": str(f_r.get("diagnosis") or "Upload earlier F&O tradebook"), "variance": diff_val,
                    })

        prov_flags = _provisional_flags(db, user_id, from_date, to_date)
        for r in equity_comparison:
            fl = set()
            for s in {str(r.get("symbol") or "").upper(), *[str(x).upper() for x in r.get("project_symbols") or []]}:
                fl |= prov_flags.get(s, set())
            if fl:
                r["provisional_flags"] = sorted(fl)
                r["diagnosis"] = f"{r.get('diagnosis', '')} " + "; ".join(sorted(fl))
            r["row_key"] = _eq_row_key(r)
            r["accept_eligible"] = _accept_eligible(r, "EQ")
            if r.get("status") not in ("MATCHED", "MATCHED_WITH_TAX", "ACCEPTED"):
                r["next_step"] = _next_step(r)
        for r in fno_comparison:
            r["row_key"] = _fno_row_key(r)
            r["accept_eligible"] = _accept_eligible(r, "FNO")
            if r.get("status") not in ("MATCHED", "ACCEPTED"):
                r["next_step"] = _next_step(r)

        active_batch_id = _get_latest_active_batch(db, user_id)
        proven_summary = {
            "total_discrepancies": len(proven_items),
            "auto_resolvable_count": auto_resolvable_count,
            "needs_review_count": len(proven_items) - auto_resolvable_count,
            "items": proven_items,
        }

        return {
            "status": "success",
            "date_range": date_range_str or f"{from_date} to {to_date}",
            "from_date": from_date,
            "to_date": to_date,
            "parsed_period": parsed_period,
            "period_overridden": period_overridden,
            "evidence_summary": evidence.get("summary", {}),
            "evidence_preview": evidence.get("preview", []),
            "proven_summary": proven_summary,
            "active_batch_id": active_batch_id,
            "broker": broker,
            "user_reminder": final_reminder,
            "coverage_health": coverage_health,
            "raw_ledger_entries": raw_ledger_entries,
            "master_stock_list": master_stock_list,
            "summary": {
                "broker_equity_pnl": round(b_tot_eq, 2),
                "broker_fno_pnl": round(b_tot_fno, 2),
                "broker_total_pnl": round(b_grand_pnl, 2),
                "project_equity_pnl": round(p_tot_eq, 2),
                "project_fno_pnl": round(p_tot_fno, 2),
                "project_total_pnl": round(p_grand_pnl, 2),
                "pnl_variance": variance,
                "total_ledger_charges": round(tot_charges, 2),
                "dp_charges": round(dp_charges, 2),
                "brokerage_charges": round(brokerage_charges, 2),
                "interest_charges": round(interest_charges, 2),
                "other_charges": round(other_charges, 2),
                "true_net_cash_gain": true_net_gain,
                "exchange_settlements_net": round(total_exchange_settlement, 2),
                "buy_turnover": round(buy_turnover, 2),
                "sell_turnover": round(sell_turnover, 2),
                "net_trade_cash_movement": net_trade_cash_movement,
                "raw_ledger_count": len(raw_ledger_entries),
                "matched_stocks_count": matched_count,
                "discrepancy_stocks_count": discrepancy_count,
                "broker_charges_added_back": round(broker_charges_added_back, 2),
                "accepted_rows": acc_res["rows"],
                "accepted_amount": round(acc_res["amount"], 2),
                "unexplained_variance": round(variance - acc_res["amount"], 2),
            },
            "equity_comparison": equity_comparison,
            "fno_comparison": fno_comparison,
            "mapping_table": mapping_table,
            "fno_mapping_table": fno_mapping_table,
            "ledger_charges_breakdown": {
                "dp_charges": dp_charges,
                "brokerage_charges": brokerage_charges,
                "interest_charges": interest_charges,
                "other_charges": other_charges,
                "total_charges": tot_charges,
            },
        }

    except Exception as e:
        logger.error(f"Error executing 3-way reconciliation: {e}", exc_info=True)
        return {
            "status": "error",
            "message": f"Reconciliation failed: {str(e)}",
        }
    finally:
        if close_db:
            db.close()


def export_reconciliation_excel(recon_data: dict) -> bytes:
    """
    Generates a professional multi-sheet Excel audit workbook for CA / Tax filing.
    """
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        # Sheet 1: Audit Summary
        summary = recon_data.get("summary", {})
        date_range = recon_data.get("date_range", "N/A")
        broker = recon_data.get("broker", "N/A")

        summary_rows = [
            {"Metric": "Audit Statement Period", "Value": date_range},
            {"Metric": "Selected Broker", "Value": broker},
            {"Metric": "Broker Equity Realized P&L (₹)", "Value": summary.get("broker_equity_pnl", 0.0)},
            {"Metric": "Broker F&O Realized P&L (₹)", "Value": summary.get("broker_fno_pnl", 0.0)},
            {"Metric": "Total Broker Gross Trading P&L (₹)", "Value": summary.get("broker_total_pnl", 0.0)},
            {"Metric": "Project FIFO Gross P&L (₹)", "Value": summary.get("project_total_pnl", 0.0)},
            {"Metric": "P&L Audit Variance (Δ) (₹)", "Value": summary.get("pnl_variance", 0.0)},
            {"Metric": "Total Clearing / Ledger Charges (₹)", "Value": summary.get("total_ledger_charges", 0.0)},
            {"Metric": "DP Demat Charges (₹)", "Value": summary.get("dp_charges", 0.0)},
            {"Metric": "Brokerage & Platform Fees (₹)", "Value": summary.get("brokerage_charges", 0.0)},
            {"Metric": "Margin MTF / Delayed Interest (₹)", "Value": summary.get("interest_charges", 0.0)},
            {"Metric": "Statutory Taxes (STT, GST, Stamp Duty) (₹)", "Value": summary.get("other_charges", 0.0)},
            {"Metric": "True Realized Cash Take-Home (Gross - Charges) (₹)", "Value": summary.get("true_net_cash_gain", 0.0)},
            {"Metric": "Exchange Clearing Settlements Net (₹)", "Value": summary.get("exchange_settlements_net", 0.0)},
            {"Metric": "Total Matched Stocks", "Value": summary.get("matched_stocks_count", 0)},
            {"Metric": "Total Discrepancy Stocks", "Value": summary.get("discrepancy_stocks_count", 0)},
        ]
        df_summary = pd.DataFrame(summary_rows)
        df_summary.to_excel(writer, sheet_name="Audit Summary", index=False)

        # Sheet 2: Equity Stock Audit
        eq_comp = recon_data.get("equity_comparison", [])
        if eq_comp:
            df_eq = pd.DataFrame(eq_comp)
            cols = [
                "symbol", "company_name", "term", "broker_qty", "project_qty",
                "broker_buy_val", "broker_sell_val", "broker_pnl",
                "delivery_pnl", "intraday_pnl", "project_pnl",
                "difference", "allocated_tax", "status", "diagnosis"
            ]
            valid_cols = [c for c in cols if c in df_eq.columns]
            df_eq = df_eq[valid_cols]
            df_eq.columns = [
                "Symbol", "Company Name", "Holding Term", "Broker Qty", "Project Qty",
                "Broker Buy Val", "Broker Sell Val", "Broker P&L",
                "Delivery P&L", "Intraday P&L", "Project FIFO P&L",
                "Variance", "Allocated Ledger Tax", "Audit Status", "Notes"
            ][:len(valid_cols)]
            df_eq.to_excel(writer, sheet_name="Equity Stock Audit", index=False)

        # Sheet 3: F&O Audit
        fno_comp = recon_data.get("fno_comparison", [])
        if fno_comp:
            df_fno = pd.DataFrame(fno_comp)
            df_fno.to_excel(writer, sheet_name="F&O Contracts Audit", index=False)

        # Sheet 4: Ledger Charges Breakdown
        ledger_recon = recon_data.get("ledger_charges_breakdown", {})
        if ledger_recon:
            df_ledger = pd.DataFrame([
                {"Category": "DP / Demat Charges", "Amount (₹)": ledger_recon.get("dp_charges", 0.0)},
                {"Category": "Brokerage & Platform Fees", "Amount (₹)": ledger_recon.get("brokerage_charges", 0.0)},
                {"Category": "Interest Charges (MTF / Debit)", "Amount (₹)": ledger_recon.get("interest_charges", 0.0)},
                {"Category": "Statutory Taxes (STT, GST, Stamp, SEBI)", "Amount (₹)": ledger_recon.get("other_charges", 0.0)},
                {"Category": "Total Ledger Charges Incurred", "Amount (₹)": ledger_recon.get("total_charges", 0.0)},
            ])
            df_ledger.to_excel(writer, sheet_name="Ledger Charges", index=False)

        # Sheet 5: Symbol Mappings & Resolutions
        mapping_tab = recon_data.get("mapping_table", [])
        if mapping_tab:
            df_map = pd.DataFrame(mapping_tab)
            df_map.columns = ["Broker Scrip", "Broker ISIN", "Resolved Stock", "Match Method", "Confidence", "Is Unresolved"][:len(df_map.columns)]
            df_map.to_excel(writer, sheet_name="Scrip Mappings", index=False)

        # Sheet 6: Raw Ledger Entries
        raw_ledger = recon_data.get("raw_ledger_entries", [])
        if raw_ledger:
            df_raw = pd.DataFrame(raw_ledger)
            df_raw.columns = ["Date", "Particulars", "Voucher Type", "Category", "Debit (₹)", "Credit (₹)", "Balance (₹)", "Settlement #"][:len(df_raw.columns)]
            df_raw.to_excel(writer, sheet_name="Raw Ledger Bills", index=False)

    return output.getvalue()


def _ca_price_multiplier_for_buy(
    db: Session,
    user_id: int,
    symbol: str,
    raw_candidates: set[str],
    buy_date: str,
    to_date: str,
) -> float:
    """
    Compute cumulative SPLIT multiplier for a BUY dated `buy_date`
    for any SPLIT corporate actions occurring after `buy_date` up to `to_date`
    (which should be the lot's actual sell_date cutoff, NOT statement end date).
    Note: BONUS does NOT divide existing lot prices in engine.py (it inserts 0-cost lots),
    so only SPLIT scales the original BUY price.
    """
    if not buy_date:
        return 1.0
    try:
        import json
        from backend.services.holdings_engine import _split_multiplier
        ca_rows = db.execute(
            text("""
                SELECT action_type, action_details, ex_date
                FROM corporate_actions
                WHERE user_id = :uid
                  AND action_type = 'SPLIT'
                  AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates)
                  AND ex_date > :bdate
                  AND (:tdate = '' OR ex_date <= :tdate)
                ORDER BY ex_date ASC
            """),
            {
                "uid": user_id,
                "sym": symbol,
                "raw_candidates": tuple(raw_candidates) if raw_candidates else (symbol,),
                "bdate": str(buy_date)[:10],
                "tdate": str(to_date)[:10] if to_date else "",
            },
        ).fetchall()

        factor = 1.0
        for ca in ca_rows:
            raw_det = ca[1]
            details = {}
            if raw_det:
                try:
                    details = json.loads(raw_det) if isinstance(raw_det, str) else dict(raw_det)
                except Exception:
                    details = {}
            ratio = str(details.get("ratio", "") or "")
            mult = _split_multiplier(ratio, details)
            if mult > 1.001:
                factor *= mult
        return factor
    except Exception:
        return 1.0


# ═════════════════════════════════════════════════════════════════════════════
# SAFE CORRECTIONS — replaces the previous apply_pl_corrections()
#   • never edits price or quantity of imported trades
#   • never invents dates: every new event needs a real date entered by the user
#   • no LIKE '%symbol%' matching
#   • validates everything first; if anything is invalid, nothing is written
#   • one commit, then one rebuild
# ═════════════════════════════════════════════════════════════════════════════

_EQ_EVENT_SOURCE = "PL_Reconciliation_UserEvent"
_EQ_SYNTH_SQL = "('Sell_Reconciliation', 'Manual_Reconciliation', 'PL_Reconciliation_AutoAlign', 'PL_Reconciliation_UserEvent', 'PL_Reconciliation_Provisional')"
_FNO_EXPIRY_SOURCE = "3way_recon_expiry_close"
_FNO_SYNTH_SQL = "('3way_recon_auto_align', '3way_recon_expiry_close')"
_MONTH_NUM = {"JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6, "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12}

_DISABLED_ACTIONS = {
    "SYNC_BUY_PRICE": "Repricing imported buys is disabled. Record the missing opening lot with its real date and cost.",
    "SYNC_BUY_COST": "Repricing imported buys is disabled. Record the missing opening lot with its real date and cost.",
    "CREATE_MISSING_TRADE": "Replaced by Add Opening Lot / Add Missing Sale, which need real dates.",
    "CREATE_TRADE": "Replaced by Add Opening Lot / Add Missing Sale, which need real dates.",
    "CALIBRATE_FNO_TRADE": "Changing imported F&O prices is disabled. Upload the missing trades or use Close at Expiry.",
    "CREATE_MISSING_FNO_TRADE": "Creating both legs of an F&O trade is disabled. Upload the tradebook with the opening trade.",
    "ADD_FNO_TRADE": "Creating both legs of an F&O trade is disabled. Upload the tradebook with the opening trade.",
}


def _num(v, default=0.0) -> float:
    try:
        x = float(v)
        return default if x != x else x
    except (TypeError, ValueError):
        return default


def _event_trade_id(prefix: str, *parts) -> str:
    return f"{prefix}-{hashlib.md5('|'.join(str(p) for p in parts).encode()).hexdigest()[:20]}"


def _resolve_eq_target(db, user_id: int, symbol: str, isin: str, project_symbols) -> tuple[str, str, set]:
    """Symbol/ISIN the engine already uses for this scrip, so a new event joins the same FIFO queue."""
    sym = str(symbol or "").strip().upper()
    cands = {sym} | {str(s).strip().upper() for s in (project_symbols or []) if s}
    res_isin = str(isin or "").strip().upper()
    if not res_isin:
        for sql in (
            "SELECT isin FROM stock_master_mapping WHERE canonical_symbol = :sym AND isin IS NOT NULL AND isin != '' LIMIT 1",
            "SELECT isin FROM user_stock_symbol_mapping WHERE user_id = :uid AND UPPER(symbol) = :sym AND isin IS NOT NULL AND isin != '' LIMIT 1",
            "SELECT isin FROM nse_equity_master WHERE UPPER(symbol) = :sym AND isin IS NOT NULL AND isin != '' LIMIT 1",
        ):
            r = db.execute(text(sql), {"uid": user_id, "sym": sym}).first()
            if r and r[0]:
                res_isin = str(r[0]).strip().upper()
                break
    if res_isin:
        for r in db.execute(text("SELECT symbol FROM user_stock_symbol_mapping WHERE user_id = :uid AND isin = :isin"), {"uid": user_id, "isin": res_isin}).fetchall():
            if r[0]:
                cands.add(str(r[0]).strip().upper())

    row = db.execute(text(f"""
        SELECT symbol, isin FROM transactions
        WHERE user_id = :uid AND segment = 'EQ'
          AND (UPPER(symbol) IN :raw_candidates OR (:isin != '' AND isin = :isin))
        ORDER BY (COALESCE(source_file, '') IN {_EQ_SYNTH_SQL}) ASC, id DESC
        LIMIT 1
    """), {"uid": user_id, "raw_candidates": sorted(cands), "isin": res_isin}).first()
    if row:
        return str(row[0]), str(row[1] or res_isin or "").upper(), cands
    return sym, res_isin, cands


# IIFL prints a sold lot as at its sale date and an unsold lot as at period end (verified: GPIL, KOTAKBANK).
IIFL_LOTS_SPLIT_ADJUSTED = True


def _evidence_missing_lots(db, user_id: int, sym: str, isin: str, project_symbols,
                           lots_pool: list[dict], opening_pool: list[dict],
                           from_date: str, to_date: str) -> dict:
    """
    Broker-dated buy lots absent from the tradebook, converted to the units on the buy date.
      • Sold-in-period lots: from the P&L lot rows (split cutoff = sale date).
      • Opening Position lines: only the part not already accounted for by a sold lot with the
        same buy date and printed rate (split cutoff = period end).
    Nil-cost lots (bonus/demerger) and lots whose print basis cannot be determined are never inserted.
    """
    from_date = from_date or "1900-01-01"
    to_date = to_date or "2099-12-31"
    t_sym, t_isin, cands = _resolve_eq_target(db, user_id, sym, isin, project_symbols)

    have = []
    for r in db.execute(text("""
        SELECT DISTINCT trade_date FROM transactions
        WHERE user_id = :uid AND segment = 'EQ'
          AND trade_type IN ('BUY', 'TRANSFER_IN', 'BONUS', 'DEMERGER_IN')
          AND COALESCE(source_file, '') != 'PL_Reconciliation_Provisional'
          AND (UPPER(symbol) IN :raw_candidates OR (:isin != '' AND isin = :isin))
    """), {"uid": user_id, "raw_candidates": sorted(cands), "isin": t_isin}).fetchall():
        try:
            have.append(datetime.strptime(str(r[0])[:10], "%Y-%m-%d"))
        except Exception:
            pass

    def _present(bd: str) -> bool:
        try:
            bdt = datetime.strptime(bd, "%Y-%m-%d")
        except Exception:
            return True
        return any(abs((bdt - h).days) <= 3 for h in have)

    candidates: list[tuple[dict, str]] = []          # (lot, split cutoff date)
    sold_left: dict[int, float] = {}
    sold_by_bd: dict[str, list[dict]] = defaultdict(list)

    # 1. Lots sold in the period: printed as at their own sale date
    for l in lots_pool or []:
        sd, bd, rate = l.get("sell_date"), l.get("buy_date"), l.get("buy_rate")
        qty = float(l.get("quantity") or 0.0)
        if not sd or not bd or rate is None or qty <= 0 or not (from_date <= sd <= to_date) or bd > sd:
            continue
        candidates.append(({"date": bd, "qty": qty, "price": float(rate),
                            "flag": l.get("buy_flag", ""), "source": "PNL_LOT"}, sd))
        if bd < from_date:
            sold_left[id(l)] = qty
            sold_by_bd[bd].append(l)

    # 2. Opening Position lines: keep only the unsold remainder, printed as at period end
    for l in opening_pool or []:
        bd, rate = l.get("buy_date"), l.get("buy_rate")
        qty = float(l.get("quantity") or 0.0)
        if not bd or rate is None or qty <= 0:
            continue
        rem = qty
        for s in sold_by_bd.get(bd, []):
            left = sold_left.get(id(s), 0.0)
            if left <= 0.001 or rem <= 0.001:
                continue
            if abs(float(s["buy_rate"]) - float(rate)) <= max(0.01, 0.005 * abs(float(rate))):
                take = min(left, rem)
                sold_left[id(s)] = left - take
                rem -= take
        if rem > 0.001:
            candidates.append(({"date": bd, "qty": round(rem, 6), "price": float(rate),
                                "flag": l.get("buy_flag", ""), "source": "OPENING_LOT"}, to_date))

    # A sold lot from the same buy date that no Opening line explained means the two are printed on
    # different split bases; the leftover Opening line may already include those shares.
    unexplained_bd = {bd for bd, ls in sold_by_bd.items() if any(sold_left.get(id(s), 0.0) > 0.001 for s in ls)}

    auto, ca_lots, ambiguous = [], [], []
    for item, cutoff in candidates:
        if _present(item["date"]):
            continue
        if item["source"] == "OPENING_LOT" and item["date"] in unexplained_bd:
            ambiguous.append({**item, "reason": "Opening line and a sold lot from the same buy date use different split bases"})
            continue
        if item["price"] <= 0.0:
            ca_lots.append(item)
            continue
        mult = (_ca_price_multiplier_for_buy(db, user_id, t_sym.upper(), cands, item["date"], cutoff)
                if IIFL_LOTS_SPLIT_ADJUSTED else 1.0)
        if mult > 1.001:
            q0 = item["qty"] / mult
            if abs(q0 - round(q0)) > 0.01:
                ambiguous.append({**item, "reason": f"quantity {item['qty']:g} is not divisible by split factor {mult:g}"})
                continue
            item = {**item, "qty": float(round(q0)), "price": round(item["price"] * mult, 4), "split_mult": mult}
        auto.append(item)

    auto.sort(key=lambda x: x["date"])
    return {"symbol": t_sym, "isin": t_isin, "auto": auto, "ca_lots": ca_lots, "ambiguous": ambiguous}


def _eq_insert_event(db, user_id, sym, isin, tdate, qty, price, ttype, broker, note) -> bool:
    exists = db.execute(text("""
        SELECT id FROM transactions
        WHERE user_id = :uid AND symbol = :sym AND trade_date = :d AND trade_type = :tt
          AND ABS(quantity - :q) < 0.0001 AND ABS(price - :p) < 0.0001 AND source_file = :src
        LIMIT 1
    """), {"uid": user_id, "sym": sym, "d": tdate, "tt": ttype, "q": qty, "p": price, "src": _EQ_EVENT_SOURCE}).first()
    if exists:
        return False
    db.execute(text("""
        INSERT INTO transactions
        (user_id, symbol, company_name, exchange, isin, segment, trade_date, quantity, price,
         trade_type, brokerage, tax_charges, broker, source_file, remarks, trade_id)
        VALUES (:uid, :sym, :sym, 'NSE', :isin, 'EQ', :d, :q, :p,
                :tt, 0, 0, :brk, :src, :rem, :tid)
    """), {"uid": user_id, "sym": sym, "isin": isin, "d": tdate, "q": qty, "p": price, "tt": ttype, "brk": broker or "Manual", "src": _EQ_EVENT_SOURCE, "rem": note, "tid": _event_trade_id("RECON-E", user_id, sym, tdate, ttype, qty, price)})
    return True


def _fno_itype(v) -> str:
    t = str(v or "").strip().upper()
    if t in ("CE", "CALL"):
        return "CE"
    if t in ("PE", "PUT"):
        return "PE"
    return "FUT"


def _fno_expiry_filter(raw) -> tuple[str | None, str | None]:
    """Return (exact ISO expiry or None, 'YYYY-MM' prefix). Handles '2026-11-23', '23 Nov 2026', '26NOV'."""
    s = str(raw or "").strip().upper()
    m = re.match(r"^(\d{2})([A-Z]{3})$", s)
    if m and m.group(2) in _MONTH_NUM:
        return None, f"20{m.group(1)}-{_MONTH_NUM[m.group(2)]:02d}"
    iso = to_iso_date(raw)
    return (iso, iso[:7]) if iso else (None, None)


def _plan_fno_action(db, user_id: int, act: str, corr: dict, default_broker: str):
    und = str(corr.get("underlying") or "").strip().upper()
    c_name = str(corr.get("symbol") or "").strip()
    itype = _fno_itype(corr.get("instrument_type"))
    strike = 0.0 if itype == "FUT" else _num(corr.get("strike"))
    exp_iso, exp_month = _fno_expiry_filter(corr.get("expiry"))
    if not und or not exp_month:
        return None, "could not read the underlying or expiry from the broker row."

    exp_sql = "expiry_date = :exp" if exp_iso else "expiry_date LIKE :exp_prefix"
    params = {"uid": user_id, "und": und, "itype": itype, "strike": strike, "exp": exp_iso or "", "exp_prefix": f"{exp_month}%"}
    where = (
        f"user_id = :uid AND UPPER(underlying) = :und AND UPPER(instrument_type) = :itype "
        f"AND ABS(COALESCE(strike_price, 0) - :strike) < 0.01 AND {exp_sql}"
    )

    if act == "REMOVE_SYNTHETIC_FNO_TRADE":
        return {"kind": "FNO_REMOVE", "where": where, "params": params, "label": c_name}, None

    rows = db.execute(text(f"""
        SELECT id, trade_type, quantity, price, trade_date, expiry_date,
               strike_price, broker, symbol, exchange
        FROM fno_transactions
        WHERE {where}
          AND (source_file IS NULL OR source_file NOT IN {_FNO_SYNTH_SQL})
        ORDER BY trade_date, id
    """), params).fetchall()
    if not rows:
        return None, "no trades for this contract in the project. Upload the tradebook that contains the opening trade."

    expiries = {str(r.expiry_date)[:10] for r in rows if r.expiry_date}
    if not expiries:
        return None, "missing expiry date on existing F&O trades for this contract."
    if len(expiries) > 1:
        return None, f"more than one expiry matches ({', '.join(sorted(expiries))}); the broker row is ambiguous."
    exp_date = expiries.pop()

    if any(str(r.trade_date)[:10] == exp_date and _num(r.price) == 0 for r in rows):
        return None, (
            "the expiry/settlement leg is already present; the opening trade is missing. "
            "Upload the earlier tradebook."
        )

    buys = sum(_num(r.quantity) for r in rows if r.trade_type == "BUY")
    sells = sum(_num(r.quantity) for r in rows if r.trade_type == "SELL")
    net = round(buys - sells, 4)
    if abs(net) < 0.01:
        return None, (
            "already closed in the project. The difference lies in prices or in trades "
            "outside the uploaded files; it is not a missing expiry leg."
        )
    if (net < 0 and buys > 0.01) or (net > 0 and sells > 0.01):
        return None, "partly closed in the project. Upload the missing trades instead of adding an expiry leg."

    b_qty = _num(corr.get("broker_qty"))
    if abs(b_qty - abs(net)) > 0.01:
        return None, f"project open quantity {abs(net):g} differs from broker quantity {b_qty:g}."

    open_val = sum(_num(r.quantity) * _num(r.price) for r in rows)
    broker_open_val = _num(corr.get("broker_sell_val")) if net < 0 else _num(corr.get("broker_buy_val"))
    if abs(open_val - broker_open_val) > max(1.0, 0.005 * abs(broker_open_val)):
        return None, (
            f"opening value in project (₹{open_val:,.2f}) differs from broker (₹{broker_open_val:,.2f}). "
            f"Check the opening trades first."
        )

    close_val = _num(corr.get("broker_buy_val")) if net < 0 else _num(corr.get("broker_sell_val"))
    ref = rows[0]
    return {
        "kind": "FNO_CLOSE",
        "label": c_name,
        "und": und,
        "itype": itype,
        "strike": float(ref.strike_price or 0.0),
        "expiry": exp_date,
        "trade_type": "BUY" if net < 0 else "SELL",
        "qty": abs(net),
        "price": round(close_val / b_qty, 4) if b_qty > 0 else 0.0,
        "symbol": ref.symbol,
        "exchange": ref.exchange or "NSE",
        "broker": ref.broker or default_broker,
    }, None


def _apply_pl_corrections_impl(user_id: int, broker: str, corrections: list[dict], db: Session) -> dict:
    errors: list[str] = []
    ops: list[dict] = []

    try:
        # ── Pass 1: validate everything, write nothing ───────────────────────
        for corr in corrections or []:
            act = str(corr.get("action", "")).strip().upper()
            label = str(corr.get("symbol", "")).strip()

            if act in ("", "IGNORE", "SKIP", "KEEP_AS_IS"):
                continue
            if act in _DISABLED_ACTIONS:
                errors.append(f"{label}: {_DISABLED_ACTIONS[act]}")
                continue
            if not label:
                errors.append("A correction without a symbol was skipped.")
                continue

            fdate = to_iso_date(corr.get("from_date")) or ""
            tdate = to_iso_date(corr.get("to_date")) or ""

            if act in ("ADD_OPENING_LOT", "ADD_MISSING_SALE", "ADD_OPENING_LOT_AND_SALE"):
                need_buy = act in ("ADD_OPENING_LOT", "ADD_OPENING_LOT_AND_SALE")
                need_sell = act in ("ADD_MISSING_SALE", "ADD_OPENING_LOT_AND_SALE")
                qty = _num(corr.get("quantity"))
                bdate = to_iso_date(corr.get("buy_date")) if need_buy else None
                sdate = to_iso_date(corr.get("sell_date")) if need_sell else None
                bprice, sprice = _num(corr.get("buy_price")), _num(corr.get("sell_price"))

                problems = []
                if qty <= 0:
                    problems.append("quantity must be greater than 0")
                if need_buy and not bdate:
                    problems.append("enter the real buy date")
                if need_buy and bprice < 0:
                    problems.append("buy price cannot be negative")
                if need_sell and not sdate:
                    problems.append("enter the real sale date")
                if need_sell and sprice <= 0:
                    problems.append("sale price must be greater than 0")
                if bdate and sdate and bdate > sdate:
                    problems.append("buy date is after the sale date")
                if bdate and tdate and bdate > tdate:
                    problems.append(f"buy date {bdate} is after the statement end {tdate}")
                if sdate and fdate and tdate and not (fdate <= sdate <= tdate):
                    problems.append(f"sale date {sdate} is outside the statement period {fdate} to {tdate}")
                if problems:
                    errors.append(f"{label}: " + "; ".join(problems))
                    continue

                t_sym, t_isin, _ = _resolve_eq_target(db, user_id, label, corr.get("isin", ""), corr.get("project_symbols"))
                ops.append({"kind": "EQ_EVENT", "label": label, "symbol": t_sym, "isin": t_isin, "qty": qty, "buy": (bdate, bprice) if need_buy else None, "sell": (sdate, sprice) if need_sell else None})
                continue

            if act == "REMOVE_SYNTHETIC_EQ_TRADE":
                _, t_isin, cands = _resolve_eq_target(db, user_id, label, corr.get("isin", ""), corr.get("project_symbols"))
                ops.append({"kind": "EQ_REMOVE", "label": label, "cands": sorted(cands), "isin": t_isin, "fdate": fdate, "tdate": tdate})
                continue

            if act in ("MAP_ALIAS", "MAP_SYMBOL"):
                raw = str(corr.get("raw_symbol", "")).strip().upper()
                canon = str(corr.get("canonical_symbol", label)).strip().upper()
                if not raw or not canon or raw == canon:
                    errors.append(f"{label}: alias needs a raw symbol different from the canonical symbol.")
                    continue
                ops.append({"kind": "MAP_ALIAS", "label": label, "raw": raw, "canon": canon, "isin": str(corr.get("isin", "")).strip().upper()})
                continue

            if act in ("CLOSE_AT_EXPIRY", "REMOVE_SYNTHETIC_FNO_TRADE"):
                op, err = _plan_fno_action(db, user_id, act, corr, broker)
                if err:
                    errors.append(f"{label}: {err}")
                else:
                    ops.append(op)
                continue

            errors.append(f"{label}: unknown action '{act}'.")

        if errors:
            return {"status": "error", "message": f"No changes were made. Fix {len(errors)} issue(s) and apply again.", "actions_taken": [], "errors": errors}
        if not ops:
            return {"status": "success", "message": "Nothing to apply.", "actions_taken": [], "errors": []}

        # ── Pass 2: write, single commit ─────────────────────────────────────
        actions: list[dict] = []
        eq_changed = fno_changed = False

        for op in ops:
            k = op["kind"]
            if k == "EQ_EVENT":
                msgs = []
                if op["buy"]:
                    d, p = op["buy"]
                    if _eq_insert_event(db, user_id, op["symbol"], op["isin"], d, op["qty"], p, "BUY", broker, "Opening lot recorded in P&L reconciliation (user-confirmed)"):
                        msgs.append(f"BUY {op['qty']:g} @ ₹{p:,.4f} on {d}")
                if op["sell"]:
                    d, p = op["sell"]
                    if _eq_insert_event(db, user_id, op["symbol"], op["isin"], d, op["qty"], p, "SELL", broker, "Missing sale recorded in P&L reconciliation (user-confirmed)"):
                        msgs.append(f"SELL {op['qty']:g} @ ₹{p:,.4f} on {d}")
                eq_changed = eq_changed or bool(msgs)
                actions.append({"symbol": op["label"], "action_type": "EQ_EVENT", "result": "CREATED" if msgs else "NO_CHANGE", "message": (f"Recorded for {op['symbol']}: " + " & ".join(msgs)) if msgs else "Identical event already recorded; nothing added."})

            elif k == "EQ_REMOVE":
                res = db.execute(text(f"""
                    DELETE FROM transactions
                    WHERE user_id = :uid AND source_file IN {_EQ_SYNTH_SQL}
                      AND (UPPER(symbol) IN :raw_candidates OR (:isin != '' AND isin = :isin))
                      AND (:fdate = '' OR trade_date >= :fdate)
                      AND (:tdate = '' OR trade_date <= :tdate)
                """), {"uid": user_id, "raw_candidates": op["cands"], "isin": op["isin"], "fdate": op["fdate"], "tdate": op["tdate"]})
                n = int(res.rowcount or 0)
                eq_changed = eq_changed or n > 0
                actions.append({"symbol": op["label"], "action_type": "REMOVE_SYNTHETIC_EQ_TRADE", "result": "REMOVED" if n else "NO_CHANGE", "message": f"Removed {n} reconciliation-created row(s)."})

            elif k == "MAP_ALIAS":
                db.execute(text("""
                    INSERT INTO symbol_normalisation (raw_symbol, canonical_symbol, last_used)
                    VALUES (:raw, :canon, NOW())
                    ON DUPLICATE KEY UPDATE canonical_symbol = :canon, last_used = NOW()
                """), {"raw": op["raw"], "canon": op["canon"]})
                if op["isin"]:
                    db.execute(text("""
                        INSERT INTO user_stock_symbol_mapping (user_id, isin, broker, symbol)
                        VALUES (:uid, :isin, :broker, :sym)
                        ON DUPLICATE KEY UPDATE isin = :isin, updated_at = NOW()
                    """), {"uid": user_id, "isin": op["isin"], "broker": broker, "sym": op["raw"]})
                eq_changed = True
                actions.append({"symbol": op["label"], "action_type": "MAP_ALIAS", "result": "MAPPED", "message": f"Mapped '{op['raw']}' → '{op['canon']}'."})

            elif k == "FNO_CLOSE":
                exists = db.execute(text("""
                    SELECT id FROM fno_transactions
                    WHERE user_id = :uid AND UPPER(underlying) = :und AND UPPER(instrument_type) = :itype
                      AND ABS(COALESCE(strike_price, 0) - :strike) < 0.01 AND expiry_date = :exp
                      AND trade_type = :tt AND ABS(quantity - :q) < 0.0001 AND source_file = :src
                    LIMIT 1
                """), {"uid": user_id, "und": op["und"], "itype": op["itype"], "strike": op["strike"], "exp": op["expiry"], "tt": op["trade_type"], "q": op["qty"], "src": _FNO_EXPIRY_SOURCE}).first()
                if exists:
                    actions.append({"symbol": op["label"], "action_type": "CLOSE_AT_EXPIRY", "result": "NO_CHANGE", "message": "Expiry leg already recorded."})
                    continue
                db.execute(text("""
                    INSERT INTO fno_transactions
                    (user_id, symbol, underlying, exchange, instrument_type, expiry_date, strike_price,
                     trade_date, trade_type, quantity, price, brokerage, tax_charges, broker, source_file, remarks, trade_id)
                    VALUES (:uid, :sym, :und, :exch, :itype, :exp, :strike,
                            :exp, :tt, :q, :p, 0, 0, :brk, :src, 'Expiry close from broker statement (user-confirmed)', :tid)
                """), {"uid": user_id, "sym": op["symbol"], "und": op["und"], "exch": op["exchange"], "itype": op["itype"], "exp": op["expiry"], "strike": op["strike"], "tt": op["trade_type"], "q": op["qty"], "p": op["price"], "brk": op["broker"], "src": _FNO_EXPIRY_SOURCE, "tid": _event_trade_id("RECON-X", user_id, op["und"], op["itype"], op["strike"], op["expiry"])})
                fno_changed = True
                actions.append({"symbol": op["label"], "action_type": "CLOSE_AT_EXPIRY", "result": "CREATED", "message": f"{op['trade_type']} {op['qty']:g} @ ₹{op['price']:,.4f} on expiry {op['expiry']}."})

            elif k == "FNO_REMOVE":
                res = db.execute(text(f"DELETE FROM fno_transactions WHERE {op['where']} AND source_file IN {_FNO_SYNTH_SQL}"), op["params"])
                n = int(res.rowcount or 0)
                fno_changed = fno_changed or n > 0
                actions.append({"symbol": op["label"], "action_type": "REMOVE_SYNTHETIC_FNO_TRADE", "result": "REMOVED" if n else "NO_CHANGE", "message": f"Removed {n} reconciliation-created F&O row(s)."})

        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"[PL_Reconciliation] apply failed for user {user_id}: {e}", exc_info=True)
        return {"status": "error", "message": f"No changes were made: {e}", "actions_taken": [], "errors": [str(e)]}

    # ── Rebuild once, after the commit ───────────────────────────────────────
    try:
        if eq_changed:
            from backend.services.engine import recalculate_derived
            recalculate_derived(user_id, db)
        if fno_changed:
            from backend.services.fno_dividend_adjustment_service import rebuild_fno_pnl_with_synthetic
            rebuild_fno_pnl_with_synthetic(user_id, db)
        try:
            from backend.services.provisional_lots_service import refresh_if_active
            refresh_if_active(user_id)
        except Exception as pe:
            logger.warning(f"[PL_Reconciliation] provisional refresh: {pe}")
        return {"status": "success", "message": f"Applied {len(actions)} change(s).", "actions_taken": actions, "errors": []}
    except Exception as e:
        logger.error(f"[PL_Reconciliation] rebuild failed for user {user_id}: {e}", exc_info=True)
        return {"status": "partial", "message": f"Changes saved, but the rebuild failed: {e}. Re-upload any file to rebuild.", "actions_taken": actions, "errors": [str(e)]}


def apply_pl_corrections(user_id: int, broker: str, corrections: list[dict], db: Optional[Session] = None) -> dict:
    if db is not None:
        return _apply_pl_corrections_impl(user_id, broker, corrections, db)
    db = SessionLocal()
    try:
        return _apply_pl_corrections_impl(user_id, broker, corrections, db)
    finally:
        db.close()


# ═════════════════════════════════════════════════════════════════════════════
# STEP 3 — ONE-CLICK "RESOLVE ALL PROVEN CAUSES" + ATOMIC BATCH UNDO
# ═════════════════════════════════════════════════════════════════════════════

_FNO_CA_ADJ_SOURCE = "3way_recon_ca_adj"


def _resolve_proven_causes_impl(
    user_id: int,
    broker: str,
    file_hash: str,
    from_date: str,
    to_date: str,
    db: Session,
) -> dict:
    fhash = str(file_hash or "").strip()
    if not fhash:
        row_h = db.execute(text("""
            SELECT file_hash, statement_from, statement_to
            FROM broker_pnl_lots
            WHERE user_id = :uid AND UPPER(broker) = UPPER(:brk)
            ORDER BY id DESC LIMIT 1
        """), {"uid": user_id, "brk": broker}).first()
        if row_h:
            fhash = str(row_h.file_hash or "")
            if not from_date and row_h.statement_from:
                from_date = str(row_h.statement_from)[:10]
            if not to_date and row_h.statement_to:
                to_date = str(row_h.statement_to)[:10]

    if not fhash:
        return {"status": "error", "message": "No stored broker P&L evidence found for this file. Upload the P&L report first.", "actions_taken": []}

    eq_lots, eq_opening, fno_starred = _lot_evidence_for_hash(db, user_id, fhash)

    batch_id = f"B{datetime.now().strftime('%Y%m%d%H%M%S')}-{hashlib.md5(f'{user_id}|{fhash}'.encode()).hexdigest()[:6]}"
    actions: list[dict] = []
    eq_changed = False
    fno_changed = False

    def _log_event(seg: str, etype: str, sym: str, isin: str, edate: str | None, qty: float, price: float, note: str):
        db.execute(text("""
            INSERT INTO position_events
            (user_id, batch_id, broker, segment, event_type, symbol, isin, event_date, quantity, price, evidence_summary, status)
            VALUES (:uid, :bid, :brk, :seg, :et, :sym, :isin, :ed, :q, :p, :note, 'ACTIVE')
        """), {
            "uid": user_id, "bid": batch_id, "brk": broker, "seg": seg, "et": etype,
            "sym": sym[:150], "isin": (isin or "")[:20], "ed": edate or None,
            "q": float(qty), "p": float(price), "note": note[:500],
        })

    try:
        # 1. Equity lots proven by broker evidence (sold-in-period lots + Opening Position lots)
        isin_by_scrip: dict[str, str] = {}
        scrips: set[str] = set(eq_opening.keys())
        for items in eq_lots.values():
            for it in items:
                if it["scrip"]:
                    scrips.add(it["scrip"])
                    if it["isin"]:
                        isin_by_scrip[it["scrip"]] = it["isin"]

        for scrip in sorted(scrips):
            isin_s = isin_by_scrip.get(scrip, "")
            lots_pool = eq_lots.get(isin_s) or eq_lots.get(scrip) or []
            res = _evidence_missing_lots(
                db, user_id, scrip, isin_s, [scrip], lots_pool,
                eq_opening.get(scrip, []), from_date, to_date,
            )
            if not res["auto"]:
                continue
            t_sym, t_isin = res["symbol"], res["isin"]
            added_this, added_qty = 0, 0.0
            for idx, ml in enumerate(res["auto"]):
                dup = db.execute(text("""
                    SELECT id FROM transactions
                    WHERE user_id = :uid AND symbol = :sym AND trade_date = :d AND trade_type = 'BUY'
                      AND ABS(quantity - :q) < 0.001 AND ABS(price - :p) < 0.001
                    LIMIT 1
                """), {"uid": user_id, "sym": t_sym, "d": ml["date"], "q": ml["qty"], "p": ml["price"]}).first()
                if dup:
                    continue
                cause = "STARRED_LOT" if ml["flag"] == "*" else ml["source"]
                split_note = f"; split-unadjusted ÷{ml['split_mult']:g}" if ml.get("split_mult") else ""
                note = f"BATCH={batch_id}|Proven {cause} from broker P&L ({ml['date']}{split_note})"
                db.execute(text("""
                    INSERT INTO transactions
                    (user_id, symbol, company_name, exchange, isin, segment, trade_date, quantity, price,
                     trade_type, brokerage, tax_charges, broker, source_file, remarks, trade_id)
                    VALUES (:uid, :sym, :sym, 'NSE', :isin, 'EQ', :d, :q, :p,
                            'BUY', 0, 0, :brk, :src, :rem, :tid)
                """), {
                    "uid": user_id, "sym": t_sym, "isin": t_isin, "d": ml["date"], "q": ml["qty"],
                    "p": ml["price"], "brk": broker or "IIFL", "src": _EQ_EVENT_SOURCE, "rem": note,
                    "tid": _event_trade_id("RECON-B", user_id, batch_id, t_sym, ml["date"], ml["qty"], ml["price"], idx),
                })
                _log_event("EQ", cause, t_sym, t_isin, ml["date"], ml["qty"], ml["price"], note)
                added_this += 1
                added_qty += ml["qty"]
            if added_this:
                eq_changed = True
                actions.append({
                    "symbol": scrip, "action_type": "EVIDENCE_LOTS", "result": "CREATED",
                    "message": f"Added {added_this} broker-dated lot(s), {added_qty:g} shares.",
                })

        # 2. F&O starred ('*') corporate-action adjustments + unclosed expiry legs
        fno_scrip_rows = db.execute(text("""
            SELECT scrip, underlying, instrument_type, expiry_date, strike_price,
                   quantity, buy_value, sell_value, buy_charges, sell_charges, total_pnl
            FROM broker_pnl_lots
            WHERE user_id = :uid AND file_hash = :h AND segment = 'FNO' AND record_type = 'SCRIP'
        """), {"uid": user_id, "h": fhash}).fetchall()

        for fs in fno_scrip_rows:
            cname = str(fs.scrip or "").strip()
            und = str(fs.underlying or "").strip().upper()
            itype = _fno_itype(fs.instrument_type)
            strike = 0.0 if itype == "FUT" else float(fs.strike_price or 0.0)
            exp_iso = str(fs.expiry_date)[:10] if fs.expiry_date else ""
            if not und or not exp_iso:
                continue

            b_adj_pnl = float(fs.total_pnl or 0.0) + float(fs.buy_charges or 0.0) + float(fs.sell_charges or 0.0)
            proj_row = db.execute(text("""
                SELECT COALESCE(SUM(gross_pnl), 0) AS p
                FROM fno_pnl
                WHERE user_id = :uid AND UPPER(underlying) = :und AND UPPER(instrument_type) = :itype
                  AND ABS(COALESCE(strike_price, 0) - :strike) < 0.01 AND expiry_date = :exp
            """), {"uid": user_id, "und": und, "itype": itype, "strike": strike, "exp": exp_iso}).first()
            p_pnl = float(proj_row.p or 0.0) if proj_row else 0.0
            if abs(b_adj_pnl - p_pnl) <= 200.0:
                continue

            s_lots = fno_starred.get(cname.upper()) or []
            if s_lots:
                grouped_legs: dict[tuple[str, str, float], float] = defaultdict(float)
                for sl in s_lots:
                    if sl.get("buy_flag") == "*" and sl.get("buy_date") and sl.get("buy_rate") is not None:
                        grouped_legs[(sl["buy_date"], "BUY", float(sl["buy_rate"]))] += float(sl["quantity"] or 0.0)
                    if sl.get("sell_flag") == "*" and sl.get("sell_date") and sl.get("sell_rate") is not None:
                        grouped_legs[(sl["sell_date"], "SELL", float(sl["sell_rate"]))] += float(sl["quantity"] or 0.0)

                ref_row = db.execute(text("""
                    SELECT symbol, exchange, broker FROM fno_transactions
                    WHERE user_id = :uid AND UPPER(underlying) = :und AND UPPER(instrument_type) = :itype
                      AND ABS(COALESCE(strike_price, 0) - :strike) < 0.01 AND expiry_date = :exp
                      AND (source_file IS NULL OR source_file != :adj_src)
                    LIMIT 1
                """), {"uid": user_id, "und": und, "itype": itype, "strike": strike, "exp": exp_iso, "adj_src": _FNO_CA_ADJ_SOURCE}).first()
                if ref_row:
                    adj_added = 0
                    for (ldate, ltype, lprice), lqty in sorted(grouped_legs.items()):
                        if lqty <= 0.001:
                            continue
                        dup_adj = db.execute(text("""
                            SELECT id FROM fno_transactions
                            WHERE user_id = :uid AND UPPER(underlying) = :und AND UPPER(instrument_type) = :itype
                              AND ABS(COALESCE(strike_price, 0) - :strike) < 0.01 AND expiry_date = :exp
                              AND trade_date = :td AND trade_type = :tt AND source_file = :src
                            LIMIT 1
                        """), {"uid": user_id, "und": und, "itype": itype, "strike": strike, "exp": exp_iso, "td": ldate, "tt": ltype, "src": _FNO_CA_ADJ_SOURCE}).first()
                        if dup_adj:
                            continue
                        note = f"BATCH={batch_id}|F&O CA adjustment (*) from broker P&L"
                        db.execute(text("""
                            INSERT INTO fno_transactions
                            (user_id, symbol, underlying, exchange, instrument_type, expiry_date, strike_price,
                             trade_date, trade_type, quantity, price, brokerage, tax_charges, broker, source_file, remarks, trade_id)
                            VALUES (:uid, :sym, :und, :exch, :itype, :exp, :strike,
                                    :td, :tt, :q, :p, 0, 0, :brk, :src, :rem, :tid)
                        """), {
                            "uid": user_id, "sym": ref_row.symbol, "und": und, "exch": ref_row.exchange or "NSE",
                            "itype": itype, "exp": exp_iso, "strike": strike,
                            "td": ldate, "tt": ltype, "q": round(lqty, 4), "p": round(lprice, 4),
                            "brk": ref_row.broker or broker, "src": _FNO_CA_ADJ_SOURCE, "rem": note,
                            "tid": _event_trade_id("RECON-FA", user_id, batch_id, cname, ldate, ltype, lqty, lprice),
                        })
                        _log_event("FNO", "FNO_CA_ADJUSTMENT", cname, "", ldate, lqty, lprice, note)
                        adj_added += 1
                    if adj_added:
                        fno_changed = True
                        actions.append({
                            "symbol": cname, "action_type": "FNO_CA_ADJUSTMENT", "result": "CREATED",
                            "message": f"Added {adj_added} broker-marked (*) F&O adjustment leg(s).",
                        })
                continue

            op_exp, exp_err = _plan_fno_action(db, user_id, "CLOSE_AT_EXPIRY", {
                "symbol": cname, "underlying": und, "instrument_type": itype, "strike": strike,
                "expiry": exp_iso, "broker_qty": float(fs.quantity or 0.0),
                "broker_buy_val": float(fs.buy_value or 0.0) - float(fs.buy_charges or 0.0),
                "broker_sell_val": float(fs.sell_value or 0.0) + float(fs.sell_charges or 0.0),
            }, broker)
            if op_exp and not exp_err:
                exists_exp = db.execute(text("""
                    SELECT id FROM fno_transactions
                    WHERE user_id = :uid AND UPPER(underlying) = :und AND UPPER(instrument_type) = :itype
                      AND ABS(COALESCE(strike_price, 0) - :strike) < 0.01 AND expiry_date = :exp
                      AND source_file = :src
                    LIMIT 1
                """), {"uid": user_id, "und": und, "itype": itype, "strike": strike, "exp": exp_iso, "src": _FNO_EXPIRY_SOURCE}).first()
                if not exists_exp:
                    note = f"BATCH={batch_id}|Expiry close from broker statement"
                    db.execute(text("""
                        INSERT INTO fno_transactions
                        (user_id, symbol, underlying, exchange, instrument_type, expiry_date, strike_price,
                         trade_date, trade_type, quantity, price, brokerage, tax_charges, broker, source_file, remarks, trade_id)
                        VALUES (:uid, :sym, :und, :exch, :itype, :exp, :strike,
                                :exp, :tt, :q, :p, 0, 0, :brk, :src, :rem, :tid)
                    """), {
                        "uid": user_id, "sym": op_exp["symbol"], "und": und, "exch": op_exp["exchange"],
                        "itype": itype, "exp": exp_iso, "strike": strike, "tt": op_exp["trade_type"],
                        "q": op_exp["qty"], "p": op_exp["price"], "brk": op_exp["broker"],
                        "src": _FNO_EXPIRY_SOURCE, "rem": note,
                        "tid": _event_trade_id("RECON-X", user_id, und, itype, strike, exp_iso),
                    })
                    _log_event("FNO", "FNO_EXPIRY_CLOSE", cname, "", exp_iso, op_exp["qty"], op_exp["price"], note)
                    fno_changed = True
                    actions.append({
                        "symbol": cname, "action_type": "FNO_EXPIRY_CLOSE", "result": "CREATED",
                        "message": f"{op_exp['trade_type']} {op_exp['qty']:g} @ ₹{op_exp['price']:,.4f} on {exp_iso}.",
                    })

        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"[PL_Reconciliation] resolve_proven_causes failed for user {user_id}: {e}", exc_info=True)
        return {"status": "error", "message": f"Failed to resolve proven causes: {e}", "actions_taken": []}

    if not actions:
        return {"status": "success", "message": "No new proven causes found to apply automatically.", "actions_taken": [], "batch_id": ""}

    try:
        if eq_changed:
            from backend.services.engine import recalculate_derived
            recalculate_derived(user_id, db)
        if fno_changed:
            from backend.services.fno_dividend_adjustment_service import rebuild_fno_pnl_with_synthetic
            rebuild_fno_pnl_with_synthetic(user_id, db)
        try:
            from backend.services.provisional_lots_service import refresh_if_active
            refresh_if_active(user_id)
        except Exception as pe:
            logger.warning(f"[PL_Reconciliation] provisional refresh: {pe}")
        return {
            "status": "success",
            "message": f"Resolved {len(actions)} proven cause(s) in batch {batch_id}.",
            "actions_taken": actions,
            "batch_id": batch_id,
        }
    except Exception as e:
        logger.error(f"[PL_Reconciliation] rebuild after batch {batch_id} failed: {e}", exc_info=True)
        return {"status": "partial", "message": f"Saved batch {batch_id}, but rebuild failed: {e}", "actions_taken": actions, "batch_id": batch_id}


def resolve_proven_causes(
    user_id: int,
    broker: str,
    file_hash: str = "",
    from_date: str = "",
    to_date: str = "",
    db: Optional[Session] = None,
) -> dict:
    if db is not None:
        return _resolve_proven_causes_impl(user_id, broker, file_hash, from_date, to_date, db)
    db = SessionLocal()
    try:
        return _resolve_proven_causes_impl(user_id, broker, file_hash, from_date, to_date, db)
    finally:
        db.close()


def _undo_recon_batch_impl(user_id: int, batch_id: str, db: Session) -> dict:
    bid = str(batch_id or "").strip() or _get_latest_active_batch(db, user_id)
    if not bid:
        return {"status": "error", "message": "No active reconciliation batch found to undo."}

    pat = f"BATCH={bid}|%"
    try:
        r_eq = db.execute(text("""
            DELETE FROM transactions
            WHERE user_id = :uid AND source_file IN (:src, :psrc) AND remarks LIKE :pat
        """), {"uid": user_id, "src": _EQ_EVENT_SOURCE, "psrc": "PL_Reconciliation_Provisional", "pat": pat})
        r_fno = db.execute(text("""
            DELETE FROM fno_transactions
            WHERE user_id = :uid AND source_file IN (:s1, :s2) AND remarks LIKE :pat
        """), {"uid": user_id, "s1": _FNO_EXPIRY_SOURCE, "s2": _FNO_CA_ADJ_SOURCE, "pat": pat})
        r_ev = db.execute(text("""
            UPDATE position_events SET status = 'UNDONE'
            WHERE user_id = :uid AND batch_id = :bid AND status = 'ACTIVE'
        """), {"uid": user_id, "bid": bid})
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"[PL_Reconciliation] undo_recon_batch failed for user {user_id}: {e}", exc_info=True)
        return {"status": "error", "message": f"Undo failed: {e}"}

    eq_del = int(r_eq.rowcount or 0)
    fno_del = int(r_fno.rowcount or 0)
    ev_cnt = int(r_ev.rowcount or 0)
    try:
        if eq_del > 0:
            from backend.services.engine import recalculate_derived
            recalculate_derived(user_id, db)
        if fno_del > 0:
            from backend.services.fno_dividend_adjustment_service import rebuild_fno_pnl_with_synthetic
            rebuild_fno_pnl_with_synthetic(user_id, db)
    except Exception as e:
        logger.warning(f"[PL_Reconciliation] rebuild after undo {bid} warning: {e}")

    return {
        "status": "success",
        "message": f"Undid batch {bid} ({ev_cnt} event(s), removed {eq_del} equity / {fno_del} F&O row(s)).",
        "batch_id": bid,
    }


def undo_recon_batch(user_id: int, batch_id: str = "", db: Optional[Session] = None) -> dict:
    if db is not None:
        return _undo_recon_batch_impl(user_id, batch_id, db)
    db = SessionLocal()
    try:
        return _undo_recon_batch_impl(user_id, batch_id, db)
    finally:
        db.close()
