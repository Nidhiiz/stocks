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
import logging
from typing import Optional, Dict, Any, List
from datetime import datetime
import pandas as pd
from sqlalchemy import text as _sa_text, bindparam
from sqlalchemy.orm import Session
from backend.database import SessionLocal
from backend.parsers import fivepaisa_pl_report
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


def reconcile_broker_pl(
    user_id: int,
    file_bytes: bytes,
    broker: str = "5paisa",
    segment: str = "ALL",
    db: Optional[Session] = None,
    manual_mappings: Optional[Dict[str, str]] = None,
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
        for b in broker_eq_rows:
            c_key = str(b.get("company", "")).strip().upper()
            i_key = str(b.get("isin", "")).strip().upper()
            t_key = str(b.get("term", "Combined")).strip()
            gk = (c_key, i_key, t_key)
            if gk not in agg_broker_eq:
                agg_broker_eq[gk] = {
                    "company": c_key,
                    "isin": i_key,
                    "term": t_key,
                    "qty": float(b.get("qty", 0.0) or 0.0),
                    "buy_value": float(b.get("buy_value", 0.0) or 0.0),
                    "sell_value": float(b.get("sell_value", 0.0) or 0.0),
                    "total_pnl": float(b.get("total_pnl", 0.0) or 0.0),
                }
            else:
                agg_broker_eq[gk]["qty"] += float(b.get("qty", 0.0) or 0.0)
                agg_broker_eq[gk]["buy_value"] += float(b.get("buy_value", 0.0) or 0.0)
                agg_broker_eq[gk]["sell_value"] += float(b.get("sell_value", 0.0) or 0.0)
                agg_broker_eq[gk]["total_pnl"] += float(b.get("total_pnl", 0.0) or 0.0)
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
                is_tax_match = qty_matched and (abs(net_variance) <= 10.0 or is_rounding_diff)

                if is_exact_match or is_tax_match or is_rounding_diff:
                    matched_count += 1
                    if is_exact_match or is_rounding_diff:
                        diag = "Exact Trade Match"
                        status_str = "MATCHED"
                    else:
                        diag = f"Trade P&L match after allocated charges/taxes (approx. ₹{allocated_tax:.2f})"
                        status_str = "MATCHED_WITH_TAX"
                else:
                    discrepancy_count += 1
                    if not qty_matched:
                        if b_qty > p_cmp_qty:
                            diag = f"Missing {b_qty - p_cmp_qty:g} sold shares in tradebook (e.g. Buyback / Tender)"
                        else:
                            diag = f"Excess {p_cmp_qty - b_qty:g} sold shares in project"
                    elif abs(buy_val_diff) > 5.0:
                        if p_cmp_buy < 0.01 and matched_sym in adverse_fno_underlyings:
                            diag = f"🛡️ Possible Adverse F&O Physical Delivery ({matched_sym}) — confirm full lot in Holdings Reconcile or sync Buy Cost (System: ₹{p_cmp_buy:,.2f} vs Broker: ₹{b_buy:,.2f})"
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

        for f_row in broker_fno_rows:
            und = str(f_row.get("symbol", "")).strip().upper()
            cname = str(f_row.get("contract_name", und))
            b_pnl = float(f_row.get("total_pnl", 0.0))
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

            b_buy = float(f_row.get("buy_value", 0.0) or 0.0)
            b_sell = float(f_row.get("sell_value", 0.0) or 0.0)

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
        b_tot_eq = float(broker_eq_totals.get("total", sum(r["total_pnl"] for r in broker_eq_rows))) if effective_eq else 0.0
        b_tot_fno = float(broker_fno_totals.get("total", sum(r["total_pnl"] for r in broker_fno_rows))) if effective_fno else 0.0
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

        true_net_gain = round(b_grand_pnl - tot_charges, 2)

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

        return {
            "status": "success",
            "date_range": date_range_str or f"{from_date} to {to_date}",
            "from_date": from_date,
            "to_date": to_date,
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


def apply_pl_corrections(
    user_id: int,
    broker: str,
    corrections: list[dict],
    db: Optional[Session] = None
) -> dict:
    """
    Applies user-confirmed 1-click P&L reconciliation corrections:
    1. SYNC_BUY_PRICE: Updates buy price on BUY/TRANSFER_IN transaction(s) to match broker cost basis.
    2. CREATE_MISSING_TRADE: Inserts missing BUY and/or SELL trades from broker statement.
    3. MAP_ALIAS: Maps scrip name to canonical symbol and syncs ISIN.
    4. IGNORE / SKIP: No action taken.
    Recalculates FIFO holdings, P&L, and intraday immediately.
    """
    close_db = False
    if db is None:
        db = SessionLocal()
        close_db = True

    actions = []
    errors = []
    today = datetime.now().strftime("%Y-%m-%d")

    try:
        for corr in corrections:
            action_type = str(corr.get("action", "")).strip().upper()
            symbol = str(corr.get("symbol", "")).strip().upper()
            isin = str(corr.get("isin", "")).strip().upper()
            target_price = float(corr.get("target_price", corr.get("price", 0.0)) or 0.0)
            quantity = float(corr.get("quantity", corr.get("qty", 0.0)) or 0.0)
            trade_date = str(corr.get("trade_date", corr.get("date", "")) or "").strip()

            if action_type in ("IGNORE", "SKIP", "KEEP_AS_IS"):
                actions.append({
                    "symbol": symbol,
                    "action_type": "IGNORED",
                    "result": "NO_CHANGE",
                    "message": f"Kept {symbol} as is without changes."
                })
                continue

            if not symbol:
                continue

            from_date = str(corr.get("from_date", "")).strip()
            to_date = str(corr.get("to_date", "")).strip()

            # ── F&O 1-Click Auto-Align & Price Calibration Corrections ────────
            if action_type in ("CREATE_MISSING_FNO_TRADE", "CALIBRATE_FNO_TRADE", "ADD_FNO_TRADE", "REMOVE_SYNTHETIC_FNO_TRADE"):
                c_name = symbol
                c_und = str(corr.get("underlying", "")).strip().upper()
                if not c_und:
                    from backend.parsers.fivepaisa_pl_report import _parse_contract
                    p_info = _parse_contract(c_name)
                    c_und = p_info.get("symbol", c_name)

                c_qty = float(corr.get("quantity") or corr.get("broker_qty") or 0.0)
                b_buy = float(corr.get("buy_val") or corr.get("broker_buy_val") or 0.0)
                b_sell = float(corr.get("sell_val") or corr.get("broker_sell_val") or 0.0)
                b_pnl = float(corr.get("b_pnl") or corr.get("broker_pnl") or 0.0)
                diff = float(corr.get("diff", 0.0) or 0.0)
                c_exp = str(corr.get("expiry", "")).strip()
                c_itype = str(corr.get("instrument_type", "")).strip().upper()
                c_strike = float(corr.get("strike", 0.0) or 0.0)
                if not c_itype or (c_strike == 0 and ("CE" in c_name.upper() or "PE" in c_name.upper())):
                    from backend.parsers.fivepaisa_pl_report import _parse_contract
                    p_info = _parse_contract(c_name)
                    if not c_itype and p_info.get("instrument_type"):
                        c_itype = p_info["instrument_type"]
                    if c_strike == 0 and p_info.get("strike"):
                        c_strike = float(p_info["strike"])

                exp_date_str = ""
                if re.match(r"^\d{4}-\d{2}-\d{2}", c_exp):
                    exp_date_str = c_exp[:10]
                else:
                    for exp_fmt in ("%d %b %Y", "%d %b %y", "%d %B %Y", "%d-%b-%Y", "%d-%b-%y", "%d-%B-%Y", "%d/%m/%Y", "%d-%m-%Y"):
                        try:
                            exp_date_str = datetime.strptime(" ".join(c_exp.split()), exp_fmt).strftime("%Y-%m-%d")
                            break
                        except Exception:
                            pass
                if not exp_date_str:
                    m_exp = re.search(r"(\d{2})([A-Z]{3})", c_exp.upper())
                    if m_exp:
                        yr = 2000 + int(m_exp.group(1))
                        m_str = m_exp.group(2)
                        m_num = {"JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6, "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12}.get(m_str, 4)
                        import calendar
                        cal = calendar.monthcalendar(yr, m_num)
                        thursdays = [week[calendar.THURSDAY] for week in cal if week[calendar.THURSDAY] != 0]
                        last_thursday = thursdays[-1] if thursdays else 28
                        exp_date_str = f"{yr:04d}-{m_num:02d}-{last_thursday:02d}"
                    else:
                        exp_date_str = to_date or "2026-08-31"

                # Step 1: Idempotency cleanup: Always remove previous synthetic auto-align trades for this contract
                clean_cname = re.sub(r"[^A-Z0-9.]", "", c_name.upper())

                is_option = c_itype in ("CE", "PE", "CALL", "PUT")
                if is_option and c_strike > 0:
                    strike_filter = "AND ABS(strike_price - :strike) < 0.1"
                else:
                    strike_filter = "AND (instrument_type = 'FUT' OR strike_price = 0 OR strike_price IS NULL)"

                db.execute(text(f"""
                    DELETE FROM fno_transactions
                    WHERE user_id = :uid
                      AND (
                          UPPER(symbol) = :sym
                          OR REPLACE(REPLACE(UPPER(symbol), ' ', ''), '-', '') = :clean_sym
                          OR (UPPER(underlying) = :und AND instrument_type = :itype AND (expiry_date = :exp OR expiry_date LIKE :exp_prefix) {strike_filter})
                      )
                      AND source_file = '3way_recon_auto_align'
                """), {
                    "uid": user_id,
                    "sym": c_name.upper(),
                    "clean_sym": clean_cname,
                    "und": c_und.upper(),
                    "exp": exp_date_str,
                    "exp_prefix": exp_date_str[:7] + "%",
                    "itype": c_itype or "FUT",
                    "strike": c_strike,
                })
                db.commit()

                if action_type == "REMOVE_SYNTHETIC_FNO_TRADE":
                    actions.append({
                        "symbol": c_name,
                        "action_type": "REMOVE_SYNTHETIC_FNO_TRADE",
                        "result": "REMOVED",
                        "message": f"Removed duplicate reconciliation adjustment for {c_name}."
                    })
                    continue

                # Step 2: Check if real existing trades exist for this contract in fno_transactions
                existing_real_txns = db.execute(text(f"""
                    SELECT id, trade_type, quantity, price, trade_date, expiry_date, underlying, instrument_type, strike_price, broker
                    FROM fno_transactions
                    WHERE user_id = :uid
                      AND (
                          UPPER(symbol) = :sym
                          OR REPLACE(REPLACE(UPPER(symbol), ' ', ''), '-', '') = :clean_sym
                          OR (UPPER(underlying) = :und AND instrument_type = :itype AND (expiry_date = :exp OR expiry_date LIKE :exp_prefix) {strike_filter})
                      )
                      AND (source_file IS NULL OR source_file != '3way_recon_auto_align')
                    ORDER BY id ASC
                """), {
                    "uid": user_id,
                    "sym": c_name.upper(),
                    "clean_sym": clean_cname,
                    "und": c_und.upper(),
                    "exp": exp_date_str,
                    "exp_prefix": exp_date_str[:7] + "%",
                    "itype": c_itype or "FUT",
                    "strike": c_strike,
                }).fetchall()

                # If existing trades exist in tradebook, align contract metadata perfectly to them
                if existing_real_txns:
                    ref_txn = existing_real_txns[0]
                    if ref_txn.expiry_date:
                        exp_date_str = str(ref_txn.expiry_date)[:10]
                    if ref_txn.underlying:
                        c_und = str(ref_txn.underlying).upper()
                    if ref_txn.instrument_type:
                        c_itype = str(ref_txn.instrument_type).upper()
                    if ref_txn.strike_price is not None and float(ref_txn.strike_price or 0) > 0:
                        c_strike = float(ref_txn.strike_price)
                    if ref_txn.broker:
                        broker = str(ref_txn.broker)

                real_buy_qty = sum(float(t.quantity or 0) for t in existing_real_txns if t.trade_type == 'BUY')
                real_sell_qty = sum(float(t.quantity or 0) for t in existing_real_txns if t.trade_type == 'SELL')

                # Case 1: Contract is ALREADY FULLY CLOSED in tradebook (both BUY and SELL legs exist with equal qty, e.g. CANBK)
                if abs(real_buy_qty - real_sell_qty) < 0.01 and real_buy_qty > 0 and (action_type == "CALIBRATE_FNO_TRADE" or abs(diff) > 0.01):
                    eff_qty = real_sell_qty
                    real_sell_val = sum(float(t.quantity or 0) * float(t.price or 0) for t in existing_real_txns if t.trade_type == 'SELL')
                    real_buy_val = sum(float(t.quantity or 0) * float(t.price or 0) for t in existing_real_txns if t.trade_type == 'BUY')
                    existing_pnl = real_sell_val - real_buy_val
                    delta_pnl = b_pnl - existing_pnl
                    price_delta = round(delta_pnl / eff_qty, 4) if eff_qty > 0 else 0.0

                    sell_txns = [t for t in existing_real_txns if t.trade_type == "SELL"]
                    if sell_txns and abs(price_delta) > 0.0001:
                        for stxn in sell_txns:
                            new_price = round(float(stxn.price or 0.0) + price_delta, 4)
                            db.execute(text("UPDATE fno_transactions SET price = :np WHERE id = :tid"), {"np": new_price, "tid": stxn.id})
                        db.commit()
                        actions.append({
                            "symbol": c_name,
                            "action_type": "CALIBRATE_FNO_TRADE",
                            "result": "CALIBRATED",
                            "message": f"Calibrated {c_name} sell price by {price_delta:+,.2f}/share (P&L adjusted to match broker statement: ₹{b_pnl:,.2f})."
                        })
                        continue
                    else:
                        buy_txns = [t for t in existing_real_txns if t.trade_type == "BUY"]
                        if buy_txns and abs(price_delta) > 0.0001:
                            for btxn in buy_txns:
                                new_price = round(float(btxn.price or 0.0) - price_delta, 4)
                                db.execute(text("UPDATE fno_transactions SET price = :np WHERE id = :tid"), {"np": new_price, "tid": btxn.id})
                            db.commit()
                            actions.append({
                                "symbol": c_name,
                                "action_type": "CALIBRATE_FNO_TRADE",
                                "result": "CALIBRATED",
                                "message": f"Calibrated {c_name} buy price by {-price_delta:+,.2f}/share (P&L adjusted to match broker statement: ₹{b_pnl:,.2f})."
                            })
                            continue

                # Case 2: Only SELL leg exists (e.g. 750 sold, 0 bought - expired options like BSE26JUN4200PE)
                # Create ONLY the missing closing BUY leg so FIFO can pair with the existing SELL and close the position!
                if real_sell_qty > (real_buy_qty + 0.01):
                    missing_buy_qty = round(real_sell_qty - real_buy_qty, 4)
                    real_sell_val = sum(float(t.quantity or 0) * float(t.price or 0) for t in existing_real_txns if t.trade_type == 'SELL')
                    # P&L = sell_val - buy_val  =>  buy_val = sell_val - b_pnl
                    target_buy_val = max(0.0, real_sell_val - b_pnl)
                    unit_buy_price = round(target_buy_val / missing_buy_qty, 4) if missing_buy_qty > 0 else 0.0

                    import time
                    ts_now = int(time.time())
                    close_dt = exp_date_str or to_date or "2026-08-31"

                    db.execute(text("""
                        INSERT INTO fno_transactions
                        (user_id, symbol, underlying, exchange, instrument_type,
                         expiry_date, strike_price, trade_date, trade_type,
                         quantity, price, brokerage, tax_charges, broker,
                         source_file, remarks, trade_id)
                        VALUES
                        (:uid, :sym, :und, 'NSE', :itype,
                         :exp, :strike, :tdate, 'BUY',
                         :qty, :price, 0, 0, :broker,
                         '3way_recon_auto_align', 'Reconciliation Auto-Align Expiry BUY', :tid)
                    """), {
                        "uid": user_id, "sym": c_name, "und": c_und, "itype": c_itype or "FUT",
                        "exp": exp_date_str, "strike": c_strike, "tdate": close_dt,
                        "qty": missing_buy_qty, "price": unit_buy_price, "broker": broker or "Zerodha",
                        "tid": f"RECON_B_{user_id}_{__import__('hashlib').md5(c_name.encode()).hexdigest()[:12]}_{ts_now}"[:48]
                    })
                    db.commit()

                    actions.append({
                        "symbol": c_name,
                        "action_type": "CREATE_MISSING_FNO_TRADE",
                        "result": "CREATED",
                        "message": f"Auto-created closing BUY for {missing_buy_qty:g} {c_name} @ ₹{unit_buy_price:,.2f} on {close_dt} to pair with existing SELL (Realized P&L: ₹{b_pnl:,.2f})."
                    })
                    continue

                # Case 3: Only BUY leg exists (e.g. 750 bought, 0 sold - bought options that expired worthless)
                # Create ONLY the missing closing SELL leg so FIFO can pair with the existing BUY and close the position!
                if real_buy_qty > (real_sell_qty + 0.01):
                    missing_sell_qty = round(real_buy_qty - real_sell_qty, 4)
                    real_buy_val = sum(float(t.quantity or 0) * float(t.price or 0) for t in existing_real_txns if t.trade_type == 'BUY')
                    # P&L = sell_val - buy_val  =>  sell_val = real_buy_val + b_pnl
                    target_sell_val = max(0.0, real_buy_val + b_pnl)
                    unit_sell_price = round(target_sell_val / missing_sell_qty, 4) if missing_sell_qty > 0 else 0.0

                    import time
                    ts_now = int(time.time())
                    close_dt = exp_date_str or to_date or "2026-08-31"

                    db.execute(text("""
                        INSERT INTO fno_transactions
                        (user_id, symbol, underlying, exchange, instrument_type,
                         expiry_date, strike_price, trade_date, trade_type,
                         quantity, price, brokerage, tax_charges, broker,
                         source_file, remarks, trade_id)
                        VALUES
                        (:uid, :sym, :und, 'NSE', :itype,
                         :exp, :strike, :tdate, 'SELL',
                         :qty, :price, 0, 0, :broker,
                         '3way_recon_auto_align', 'Reconciliation Auto-Align Expiry SELL', :tid)
                    """), {
                        "uid": user_id, "sym": c_name, "und": c_und, "itype": c_itype or "FUT",
                        "exp": exp_date_str, "strike": c_strike, "tdate": close_dt,
                        "qty": missing_sell_qty, "price": unit_sell_price, "broker": broker or "Zerodha",
                        "tid": f"RECON_S_{user_id}_{__import__('hashlib').md5(c_name.encode()).hexdigest()[:12]}_{ts_now}"[:48]
                    })
                    db.commit()

                    actions.append({
                        "symbol": c_name,
                        "action_type": "CREATE_MISSING_FNO_TRADE",
                        "result": "CREATED",
                        "message": f"Auto-created closing SELL for {missing_sell_qty:g} {c_name} @ ₹{unit_sell_price:,.2f} on {close_dt} to pair with existing BUY (Realized P&L: ₹{b_pnl:,.2f})."
                    })
                    continue

                # Case 4: Neither leg exists in tradebook (completely missing trade) -> Create BOTH BUY and SELL!
                if c_qty <= 0 and abs(b_pnl) > 0:
                    c_qty = 1.0
                buy_price = round(b_buy / c_qty, 4) if (c_qty > 0 and b_buy > 0) else 0.0
                sell_price = round(b_sell / c_qty, 4) if (c_qty > 0 and b_sell > 0) else 0.0

                from_date_str = str(corr.get("from_date") or "").strip()
                to_date_str = str(corr.get("to_date") or "").strip()
                open_dt = str(corr.get("trade_date") or from_date_str or "2026-04-01").strip()
                close_dt = str(corr.get("close_date") or to_date_str or "2026-08-31").strip()

                if exp_date_str and close_dt > exp_date_str:
                    close_dt = exp_date_str
                if open_dt > close_dt:
                    open_dt = close_dt

                if buy_price == 0.0 and sell_price == 0.0 and c_qty > 0:
                    if b_pnl >= 0:
                        buy_price = 100.0
                        sell_price = round(buy_price + (b_pnl / c_qty), 4)
                    else:
                        sell_price = 100.0
                        buy_price = round(sell_price + (abs(b_pnl) / c_qty), 4)

                import time
                ts_now = int(time.time())

                db.execute(text("""
                    INSERT INTO fno_transactions
                    (user_id, symbol, underlying, exchange, instrument_type,
                     expiry_date, strike_price, trade_date, trade_type,
                     quantity, price, brokerage, tax_charges, broker,
                     source_file, remarks, trade_id)
                    VALUES
                    (:uid, :sym, :und, 'NSE', :itype,
                     :exp, :strike, :tdate, 'BUY',
                     :qty, :price, 0, 0, :broker,
                     '3way_recon_auto_align', 'Reconciliation Auto-Align BUY', :tid)
                """), {
                    "uid": user_id, "sym": c_name, "und": c_und, "itype": c_itype or "FUT",
                    "exp": exp_date_str, "strike": c_strike, "tdate": open_dt,
                    "qty": c_qty, "price": buy_price, "broker": broker or "Zerodha",
                    "tid": f"RECON_B_{user_id}_{__import__('hashlib').md5(c_name.encode()).hexdigest()[:12]}_{ts_now}"[:48]
                })

                db.execute(text("""
                    INSERT INTO fno_transactions
                    (user_id, symbol, underlying, exchange, instrument_type,
                     expiry_date, strike_price, trade_date, trade_type,
                     quantity, price, brokerage, tax_charges, broker,
                     source_file, remarks, trade_id)
                    VALUES
                    (:uid, :sym, :und, 'NSE', :itype,
                     :exp, :strike, :tdate, 'SELL',
                     :qty, :price, 0, 0, :broker,
                     '3way_recon_auto_align', 'Reconciliation Auto-Align SELL', :tid)
                """), {
                    "uid": user_id, "sym": c_name, "und": c_und, "itype": c_itype or "FUT",
                    "exp": exp_date_str, "strike": c_strike, "tdate": close_dt,
                    "qty": c_qty, "price": sell_price, "broker": broker or "Zerodha",
                    "tid": f"RECON_S_{user_id}_{__import__('hashlib').md5(c_name.encode()).hexdigest()[:12]}_{ts_now}"[:48]
                })
                db.commit()

                actions.append({
                    "symbol": c_name,
                    "action_type": "CREATE_MISSING_FNO_TRADE",
                    "result": "CREATED",
                    "message": f"Auto-created {c_name} BUY @ ₹{buy_price:,.2f} & SELL @ ₹{sell_price:,.2f} (Qty: {c_qty:g}, Realized P&L: ₹{b_pnl:,.2f})."
                })
                continue

            # 1. Resolve canonical ISIN and all raw symbol variations
            resolved_isin = isin
            if not resolved_isin:
                row_m = db.execute(
                    text("SELECT isin FROM stock_master_mapping WHERE canonical_symbol = :sym LIMIT 1"),
                    {"sym": symbol}
                ).first()
                if row_m and row_m[0]:
                    resolved_isin = str(row_m[0]).strip().upper()

            if not resolved_isin:
                row_u = db.execute(
                    text("SELECT isin FROM user_stock_symbol_mapping WHERE user_id = :uid AND UPPER(symbol) = :sym LIMIT 1"),
                    {"uid": user_id, "sym": symbol}
                ).first()
                if row_u and row_u[0]:
                    resolved_isin = str(row_u[0]).strip().upper()

            if not resolved_isin:
                row_nem = db.execute(
                    text("SELECT isin FROM nse_equity_master WHERE UPPER(symbol) = :sym AND isin IS NOT NULL AND isin != '' LIMIT 1"),
                    {"sym": symbol}
                ).first()
                if row_nem and row_nem[0]:
                    resolved_isin = str(row_nem[0]).strip().upper()

            if not resolved_isin:
                row_smc = db.execute(
                    text("SELECT isin FROM scrip_master_cache WHERE (UPPER(symbol_root) = :sym OR UPPER(name) = :sym) AND exch = 'N' AND exch_type = 'C' AND isin IS NOT NULL AND isin != '' LIMIT 1"),
                    {"sym": symbol}
                ).first()
                if row_smc and row_smc[0]:
                    resolved_isin = str(row_smc[0]).strip().upper()

            raw_candidates = set([symbol])
            if resolved_isin:
                rows_um = db.execute(
                    text("SELECT symbol FROM user_stock_symbol_mapping WHERE isin = :isin"),
                    {"isin": resolved_isin}
                ).fetchall()
                for rum in rows_um:
                    if rum[0]:
                        raw_candidates.add(str(rum[0]).strip().upper())

                rows_smm = db.execute(
                    text("SELECT standard_name, user_custom_name FROM stock_master_mapping WHERE isin = :isin"),
                    {"isin": resolved_isin}
                ).fetchall()
                for rsmm in rows_smm:
                    for col_v in rsmm:
                        if col_v:
                            raw_candidates.add(str(col_v).strip().upper())

                rows_nem_names = db.execute(
                    text("SELECT symbol, company_name FROM nse_equity_master WHERE isin = :isin"),
                    {"isin": resolved_isin}
                ).fetchall()
                for rnem in rows_nem_names:
                    for col_v in rnem:
                        if col_v:
                            raw_candidates.add(str(col_v).strip().upper())

            rows_sn = db.execute(
                text("SELECT raw_symbol FROM symbol_normalisation WHERE canonical_symbol = :sym"),
                {"sym": symbol}
            ).fetchall()
            for rsn in rows_sn:
                if rsn[0]:
                    raw_candidates.add(str(rsn[0]).strip().upper())

            # Also normalize candidates without 'LTD', 'LIMITED', 'PASSENGE', etc.
            extra_raw = set()
            for rc in raw_candidates:
                cleaned = re.sub(r"\b(LTD|LIMITED|PVT|CORP|CORPORATION|PASSENGE|PASSENGER)\b", "", rc, flags=re.I).strip()
                if cleaned:
                    extra_raw.add(cleaned)
            raw_candidates.update(extra_raw)

            # Query transactions for this stock across all aliases and ISIN (including corporate actions)
            clean_root = _normalize_scrip_name(symbol)
            like_pattern = f"%{clean_root}%" if len(clean_root) >= 3 else f"%{symbol}%"

            from_date = str(corr.get("from_date", "")).strip()
            to_date = str(corr.get("to_date", "")).strip()
            if not from_date and trade_date:
                from_date = trade_date

            final_isin = isin or resolved_isin or ""
            effective_b_date = trade_date or from_date or "2025-04-01"

            if action_type == "REMOVE_SYNTHETIC_EQ_TRADE":
                from sqlalchemy import bindparam
                del_stmt = text("""
                    DELETE FROM transactions
                    WHERE user_id = :uid
                      AND source_file IN ('Sell_Reconciliation', 'Manual_Reconciliation', 'PL_Reconciliation_AutoAlign')
                      AND (
                          UPPER(symbol) = :sym
                          OR UPPER(symbol) IN :raw_candidates
                          OR (isin = :isin AND isin IS NOT NULL AND isin != '')
                      )
                      AND (:fdate = '' OR trade_date >= :fdate)
                      AND (:tdate = '' OR trade_date <= :tdate)
                """).bindparams(bindparam("raw_candidates", expanding=True))
                del_res = db.execute(
                    del_stmt,
                    {
                        "uid": user_id,
                        "sym": symbol,
                        "raw_candidates": sorted(raw_candidates) or [symbol],
                        "isin": final_isin,
                        "fdate": from_date,
                        "tdate": to_date,
                    }
                )
                db.commit()
                deleted_cnt = int(del_res.rowcount or 0)
                actions.append({
                    "symbol": symbol,
                    "action_type": "REMOVE_SYNTHETIC_EQ_TRADE",
                    "result": "UPDATED" if deleted_cnt > 0 else "NO_CHANGE",
                    "message": (
                        f"Removed {deleted_cnt} synthetic reconciliation transaction(s) for {symbol}."
                        if deleted_cnt > 0
                        else f"No synthetic reconciliation transactions found for {symbol} in period."
                    ),
                })
                continue

            if action_type in ("SYNC_BUY_PRICE", "SYNC_BUY_COST"):
                b_buy_check = float(corr.get("buy_val", corr.get("b_buy", corr.get("broker_buy_val", 0.0))) or 0.0)
                if target_price < 0 or (target_price == 0 and b_buy_check > 0.01):
                    errors.append(f"{symbol}: Target buy price must be greater than 0.")
                    continue

                txns = db.execute(
                    text("""
                        SELECT id, symbol, trade_type, trade_date, quantity, price, isin, remarks, source_file
                        FROM transactions
                        WHERE user_id = :uid
                          AND trade_type IN ('BUY', 'TRANSFER_IN', 'DEMERGER_IN', 'SPLIT_IN', 'BONUS_IN')
                          AND (:tdate = '' OR trade_date <= :tdate)
                          AND (
                              UPPER(symbol) = :sym
                              OR UPPER(symbol) IN :raw_candidates
                              OR UPPER(symbol) LIKE :like_sym
                              OR (isin = :isin AND isin IS NOT NULL AND isin != '')
                          )
                        ORDER BY trade_date DESC, id DESC
                    """),
                    {
                        "uid": user_id,
                        "sym": symbol,
                        "raw_candidates": tuple(raw_candidates),
                        "like_sym": like_pattern,
                        "isin": resolved_isin or "",
                        "tdate": to_date or "",
                    }
                ).fetchall()

                # Check 0: Remove synthetic holding adjustment SELLs that caused quantity mismatch
                project_qty = float(corr.get("project_qty", corr.get("p_qty", 0.0)) or 0.0)
                if project_qty > (quantity + 1e-4):
                    synth_sells = db.execute(
                        text("""
                            SELECT id, trade_date, quantity, price, source_file, remarks
                            FROM transactions
                            WHERE user_id = :uid
                              AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym OR (isin = :isin AND isin != ''))
                              AND trade_type = 'SELL'
                              AND (
                                  source_file IN ('Sell_Reconciliation', 'Manual_Reconciliation')
                                  OR remarks LIKE '%reconciliation adjustment%'
                                  OR remarks LIKE '%Unrecorded sell from reconciliation%'
                              )
                              AND (:fdate = '' OR trade_date >= :fdate)
                              AND (:tdate = '' OR trade_date <= :tdate)
                        """),
                        {
                            "uid": user_id,
                            "sym": symbol,
                            "raw_candidates": tuple(raw_candidates),
                            "like_sym": like_pattern,
                            "isin": resolved_isin or "",
                            "fdate": from_date or "",
                            "tdate": to_date or "",
                        }
                    ).fetchall()
                    for ss in synth_sells:
                        db.execute(text("DELETE FROM transactions WHERE id = :id"), {"id": ss.id})
                        db.commit()
                        actions.append({
                            "symbol": symbol,
                            "action_type": "REMOVE_SYNTHETIC_SELL",
                            "quantity": float(ss.quantity or 0.0),
                            "result": "REMOVED",
                            "message": f"Removed synthetic holding adjustment SELL of {ss.quantity:g} {symbol} ({ss.trade_date}) that caused quantity mismatch."
                        })

                # Check 0.5: Handle missing sold trades (e.g. Buyback/corporate action where broker reported more sales than tradebook)
                missing_sell_qty = round(quantity - project_qty, 4)
                if missing_sell_qty > 0.01:
                    b_buy = float(corr.get("buy_val", corr.get("b_buy", 0.0)) or 0.0)
                    b_sell = float(corr.get("sell_val", corr.get("b_sell", 0.0)) or 0.0)

                    p_matched_row = db.execute(
                        text("""
                            SELECT COALESCE(SUM(quantity * buy_price), 0.0), COALESCE(SUM(quantity * sell_price), 0.0)
                            FROM pnl
                            WHERE user_id = :uid
                              AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym OR (isin = :isin AND isin != ''))
                              AND (:fdate = '' OR sell_date >= :fdate)
                              AND (:tdate = '' OR sell_date <= :tdate)
                        """),
                        {
                            "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                            "like_sym": like_pattern, "isin": resolved_isin or "",
                            "fdate": from_date or "", "tdate": to_date or ""
                        }
                    ).first()
                    p_buy_val = float(p_matched_row[0] or 0.0) if p_matched_row else 0.0
                    p_sell_val = float(p_matched_row[1] or 0.0) if p_matched_row else 0.0

                    rem_buy_val = max(0.0, b_buy - p_buy_val) if b_buy > 0 else 0.0
                    rem_sell_val = max(0.0, b_sell - p_sell_val) if b_sell > 0 else 0.0

                    unit_b_price = round(rem_buy_val / missing_sell_qty, 4) if (rem_buy_val > 0 and missing_sell_qty > 0) else target_price
                    unit_s_price = round(rem_sell_val / missing_sell_qty, 4) if (rem_sell_val > 0 and missing_sell_qty > 0) else round(b_sell / quantity, 4)

                    mid_sell_date = to_date if to_date else (trade_date if trade_date and str(trade_date) >= "2024-01-01" else "2023-12-15")

                    if unit_b_price > 0:
                        db.execute(
                            text("""
                                INSERT IGNORE INTO transactions
                                (user_id, symbol, company_name, exchange, isin, segment,
                                 trade_date, quantity, price, trade_type,
                                 brokerage, tax_charges, broker, source_file, remarks, trade_id)
                                VALUES (:uid, :sym, :comp, 'NSE', :isin, 'EQ',
                                        :tdate, :qty, :price, 'BUY',
                                        0, 0, :broker, 'PL_Reconciliation_AutoAlign', 'Auto-created missing opening BUY balance', '')
                            """),
                            {
                                "uid": user_id, "sym": symbol, "comp": symbol, "isin": final_isin,
                                "tdate": effective_b_date, "qty": missing_sell_qty, "price": unit_b_price, "broker": broker or "Manual"
                            }
                        )
                    if unit_s_price > 0:
                        db.execute(
                            text("""
                                INSERT IGNORE INTO transactions
                                (user_id, symbol, company_name, exchange, isin, segment,
                                 trade_date, quantity, price, trade_type,
                                 brokerage, tax_charges, broker, source_file, remarks, trade_id)
                                VALUES (:uid, :sym, :comp, 'NSE', :isin, 'EQ',
                                        :tdate, :qty, :price, 'SELL',
                                        0, 0, :broker, 'PL_Reconciliation_AutoAlign', 'Auto-created missing SELL from broker statement (e.g. Buyback)', '')
                            """),
                            {
                                "uid": user_id, "sym": symbol, "comp": symbol, "isin": final_isin,
                                "tdate": mid_sell_date, "qty": missing_sell_qty, "price": unit_s_price, "broker": broker or "Manual"
                            }
                        )
                    db.commit()
                    actions.append({
                        "symbol": symbol,
                        "action_type": "CREATE_MISSING_TRADE_PORTION",
                        "quantity": missing_sell_qty,
                        "result": "CREATED",
                        "message": f"Auto-created missing {missing_sell_qty:g} {symbol} trades: BUY @ ₹{unit_b_price:,.2f} on {effective_b_date} and SELL @ ₹{unit_s_price:,.2f} on {mid_sell_date}."
                    })
                    continue

                if not txns:
                    # Smart Fallback: No prior BUY found in DB. Auto-create opening BUY lot at target broker price!
                    db.execute(
                        text("""
                            INSERT IGNORE INTO transactions
                            (user_id, symbol, company_name, exchange, isin, segment,
                             trade_date, quantity, price, trade_type,
                             brokerage, tax_charges, broker, source_file, remarks, trade_id)
                            VALUES (:uid, :sym, :comp, 'NSE', :isin, 'EQ',
                                    :tdate, :qty, :price, 'BUY',
                                    0, 0, :broker, 'PL_Reconciliation_AutoAlign', 'Auto-created Opening BUY from Broker P&L Statement', '')
                        """),
                        {
                            "uid": user_id, "sym": symbol, "comp": symbol, "isin": final_isin,
                            "tdate": effective_b_date, "qty": quantity, "price": target_price, "broker": broker or "Manual"
                        }
                    )
                    db.commit()
                    actions.append({
                        "symbol": symbol,
                        "action_type": "CREATE_OPENING_BUY",
                        "quantity": quantity,
                        "price": target_price,
                        "trade_date": effective_b_date,
                        "result": "CREATED",
                        "message": f"Auto-created opening BUY for {quantity:g} {symbol} @ ₹{target_price:,.2f} on {effective_b_date} (no prior buys existed)."
                    })
                    continue

                # Check 1: Detect unmatched / zero-cost intra-year delivery sales in pnl (only if no AutoAlign BUY already exists in this period)
                existing_auto_buys = [
                    t for t in txns
                    if str(t.source_file or "") == "PL_Reconciliation_AutoAlign"
                    and t.trade_type == "BUY"
                    and (not from_date or str(t.trade_date or "") >= from_date)
                    and (not to_date or str(t.trade_date or "") <= to_date)
                ]
                unmatched_pnl_rows = db.execute(
                    text("""
                        SELECT id, sell_date, quantity, sell_price, gross_pnl
                        FROM pnl
                        WHERE user_id = :uid
                          AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym OR (isin = :isin AND isin != ''))
                          AND buy_date IS NULL
                          AND (:fdate = '' OR sell_date >= :fdate)
                          AND (:tdate = '' OR sell_date <= :tdate)
                    """),
                    {
                        "uid": user_id,
                        "sym": symbol,
                        "raw_candidates": tuple(raw_candidates),
                        "like_sym": like_pattern,
                        "isin": resolved_isin or "",
                        "fdate": from_date or "",
                        "tdate": to_date or "",
                    }
                ).fetchall()
                unmatched_qty = sum(float(r.quantity or 0.0) for r in unmatched_pnl_rows)

                if unmatched_qty > 0 and not existing_auto_buys:
                    buy_val = float(corr.get("buy_val", corr.get("b_buy", 0.0)) or 0.0)
                    intra_buy_row = db.execute(
                        text("""
                            SELECT COALESCE(SUM(quantity * buy_price), 0.0)
                            FROM intraday
                            WHERE user_id = :uid
                              AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym)
                              AND (:fdate = '' OR trade_date >= :fdate)
                              AND (:tdate = '' OR trade_date <= :tdate)
                        """),
                        {"uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates), "like_sym": like_pattern, "fdate": from_date or "", "tdate": to_date or ""}
                    ).first()
                    intra_buy_val = float(intra_buy_row[0] or 0.0) if intra_buy_row else 0.0

                    matched_cost_row = db.execute(
                        text("""
                            SELECT COALESCE(SUM(quantity * buy_price), 0.0)
                            FROM pnl
                            WHERE user_id = :uid
                              AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym OR (isin = :isin AND isin != ''))
                              AND buy_date IS NOT NULL AND buy_price > 0.001
                              AND (:fdate = '' OR sell_date >= :fdate)
                              AND (:tdate = '' OR sell_date <= :tdate)
                        """),
                        {
                            "uid": user_id,
                            "sym": symbol,
                            "raw_candidates": tuple(raw_candidates),
                            "like_sym": like_pattern,
                            "isin": resolved_isin or "",
                            "fdate": from_date or "",
                            "tdate": to_date or "",
                        }
                    ).first()
                    matched_cost = float(matched_cost_row[0] or 0.0) if matched_cost_row else 0.0

                    if matched_cost >= buy_val and unmatched_qty > 0 and buy_val > 0:
                        # Prior historical trades carry unadjusted pre-corporate-action prices that exceed total broker buy cost.
                        # Calibrate consumed historical trades to broker target_price so remaining buy cost balances properly.
                        pnl_consumed_txns = db.execute(
                            text("""
                                SELECT DISTINCT t.id
                                FROM transactions t
                                JOIN pnl p ON p.user_id = t.user_id 
                                   AND p.symbol = t.symbol 
                                   AND p.buy_date = t.trade_date
                                WHERE t.user_id = :uid 
                                  AND (UPPER(t.symbol) = :sym OR UPPER(t.symbol) IN :raw_candidates OR UPPER(t.symbol) LIKE :like_sym OR (t.isin = :isin AND t.isin != ''))
                                  AND t.trade_type = 'BUY'
                                  AND t.trade_date < :fdate
                                  AND p.sell_date >= :fdate
                                  AND p.sell_date <= :tdate
                                  AND (t.source_file IS NULL OR t.source_file != 'PL_Reconciliation_AutoAlign')
                            """),
                            {
                                "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                                "like_sym": like_pattern, "isin": resolved_isin or "",
                                "fdate": from_date or "2025-04-01", "tdate": to_date or "2026-03-31"
                            }
                        ).fetchall()
                        for pt in pnl_consumed_txns:
                            db.execute(text("UPDATE transactions SET price = :new_price WHERE id = :tid"), {"tid": pt[0], "new_price": target_price})

                        hist_qty_row = db.execute(
                            text("""
                                SELECT COALESCE(SUM(quantity), 0.0)
                                FROM pnl
                                WHERE user_id = :uid
                                  AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym OR (isin = :isin AND isin != ''))
                                  AND buy_date IS NOT NULL
                                  AND buy_date < :fdate
                                  AND buy_price > 0.001
                                  AND (:fdate = '' OR sell_date >= :fdate)
                                  AND (:tdate = '' OR sell_date <= :tdate)
                            """),
                            {
                                "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                                "like_sym": like_pattern, "isin": resolved_isin or "",
                                "fdate": from_date or "", "tdate": to_date or ""
                            }
                        ).first()
                        hist_qty = float(hist_qty_row[0] or 0.0) if hist_qty_row else 0.0
                        matched_cost = hist_qty * target_price

                    remaining_buy_cost = max(0.0, buy_val - intra_buy_val - matched_cost) if buy_val > 0 else 0.0
                    balancing_price = round(remaining_buy_cost / unmatched_qty, 4) if (remaining_buy_cost > 0 and unmatched_qty > 0) else target_price

                    db.execute(
                        text("""
                            INSERT IGNORE INTO transactions
                            (user_id, symbol, company_name, exchange, isin, segment,
                             trade_date, quantity, price, trade_type,
                             brokerage, tax_charges, broker, source_file, remarks, trade_id)
                            VALUES (:uid, :sym, :comp, 'NSE', :isin, 'EQ',
                                    :tdate, :qty, :price, 'BUY',
                                    0, 0, :broker, 'PL_Reconciliation_AutoAlign', 'Auto-created opening BUY for unmatched intra-year sales', '')
                        """),
                        {
                            "uid": user_id, "sym": symbol, "comp": symbol, "isin": final_isin,
                            "tdate": effective_b_date, "qty": unmatched_qty, "price": balancing_price, "broker": broker or "Manual"
                        }
                    )
                    db.commit()
                    actions.append({
                        "symbol": symbol,
                        "action_type": "CREATE_OPENING_BUY_FOR_UNMATCHED",
                        "quantity": unmatched_qty,
                        "price": balancing_price,
                        "trade_date": effective_b_date,
                        "result": "CREATED",
                        "message": f"Auto-created opening BUY for {unmatched_qty:g} {symbol} @ ₹{balancing_price:,.2f} on {effective_b_date} to fix intra-year zero-cost sales."
                    })
                    continue

                # If existing buys do not cover the full delivery quantity, create the remaining missing opening balance
                intra_qty_row = db.execute(
                    text("""
                        SELECT COALESCE(SUM(quantity), 0.0)
                        FROM intraday
                        WHERE user_id = :uid
                          AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym)
                          AND (:fdate = '' OR trade_date >= :fdate)
                          AND (:tdate = '' OR trade_date <= :tdate)
                    """),
                    {"uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates), "like_sym": like_pattern, "fdate": from_date or "", "tdate": to_date or ""}
                ).first()
                intra_qty = float(intra_qty_row[0] or 0.0) if intra_qty_row else 0.0
                delivery_broker_qty = max(0.0, quantity - intra_qty)

                total_existing_buy_qty = sum(float(t.quantity or 0.0) for t in txns)
                project_qty = float(corr.get("project_qty", corr.get("p_qty", 0.0)) or 0.0)
                if delivery_broker_qty > (total_existing_buy_qty + 1e-4) and abs(project_qty - quantity) >= 0.01:
                    missing_qty = round(delivery_broker_qty - total_existing_buy_qty, 4)
                    db.execute(
                        text("""
                            INSERT IGNORE INTO transactions
                            (user_id, symbol, company_name, exchange, isin, segment,
                             trade_date, quantity, price, trade_type,
                             brokerage, tax_charges, broker, source_file, remarks, trade_id)
                            VALUES (:uid, :sym, :comp, 'NSE', :isin, 'EQ',
                                    :tdate, :qty, :price, 'BUY',
                                    0, 0, :broker, 'PL_Reconciliation_AutoAlign', 'Auto-created missing opening BUY balance', '')
                        """),
                        {
                            "uid": user_id, "sym": symbol, "comp": symbol, "isin": final_isin,
                            "tdate": effective_b_date, "qty": missing_qty, "price": target_price, "broker": broker or "Manual"
                        }
                    )
                    db.commit()
                    actions.append({
                        "symbol": symbol,
                        "action_type": "CREATE_MISSING_BUY_BALANCE",
                        "quantity": missing_qty,
                        "price": target_price,
                        "trade_date": effective_b_date,
                        "result": "CREATED",
                        "message": f"Created missing opening BUY of {missing_qty:g} {symbol} @ ₹{target_price:,.2f} on {effective_b_date} to complete required {delivery_broker_qty:g} delivery shares."
                    })

                # Target specific transaction if provided
                specific_id = corr.get("txn_id")
                chosen_txn = None
                if specific_id:
                    for t in txns:
                        if t.id == int(specific_id):
                            chosen_txn = t
                            break

                # Fetch buy dates consumed by FIFO in pnl and intraday dates
                pnl_buy_dates = set()
                try:
                    for r in db.execute(
                        text("""
                            SELECT buy_date FROM pnl
                            WHERE user_id = :uid
                              AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym OR (isin = :isin AND isin != ''))
                              AND buy_date IS NOT NULL
                        """),
                        {"uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates), "like_sym": like_pattern, "isin": resolved_isin or ""}
                    ).fetchall():
                        if r[0]:
                            pnl_buy_dates.add(str(r[0]))
                except Exception:
                    pass

                intraday_dates = set()
                try:
                    for r in db.execute(
                        text("""
                            SELECT trade_date FROM transactions
                            WHERE user_id = :uid AND trade_type = 'SELL'
                              AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym OR (isin = :isin AND isin != ''))
                        """),
                        {"uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates), "like_sym": like_pattern, "isin": resolved_isin or ""}
                    ).fetchall():
                        if r[0]:
                            intraday_dates.add(str(r[0]))
                except Exception:
                    pass

                holding_term = str(corr.get("holding_term", "")).strip().lower()

                # Multi-Factor Candidate Scoring Engine
                # Prioritizes exact trade quantity (e.g. 311 sold matches 311 bought, not 135)
                # Prioritizes trades actually consumed in FIFO P&L queue
                # Prioritizes holding term alignment (Delivery vs Intraday)
                def _score_txn(t):
                    s = 0.0
                    t_qty = float(t.quantity or 0.0)
                    t_price = float(t.price or 0.0)
                    t_date = str(t.trade_date or "")

                    # 1. Exact quantity match (crucial: 311 sold must match 311 bought)
                    if quantity > 0 and abs(t_qty - quantity) < 0.01:
                        s += 5000.0
                    elif quantity > 0 and t_qty >= quantity:
                        s += 1000.0

                    # 2. Prefer auto-created trades from reconciliation (designed specifically to balance P&L)
                    if "Reconciliation" in str(t.source_file or "") or "AutoAlign" in str(t.source_file or ""):
                        s += 4000.0

                    # 3. Consumed in FIFO P&L
                    if t_date in pnl_buy_dates:
                        s += 2000.0

                    # 4. Holding term alignment
                    if holding_term == "delivery" and t_date not in intraday_dates:
                        s += 800.0
                    elif holding_term == "intraday" and t_date in intraday_dates:
                        s += 800.0

                    # 5. Prefer candidates that actually need price adjustment
                    if abs(t_price - target_price) > 0.01:
                        s += 100.0

                    # 6. Minor distance tie-breaker
                    s -= abs(t_price - target_price) * 0.05
                    return s

                if not chosen_txn:
                    chosen_txn = max(txns, key=_score_txn)

                old_price = float(chosen_txn.price or 0.0)
                b_buy = float(corr.get("buy_val", corr.get("b_buy", corr.get("broker_buy_val", 0.0))) or 0.0)
                if b_buy <= 0.0 and target_price > 0 and quantity > 0:
                    b_buy = round(target_price * quantity, 2)
                p_buy = float(corr.get("project_buy_val", corr.get("p_buy", 0.0)) or 0.0)

                # Rule: Raw imported trades are immutable. Never mutate historical raw trades from prior years.
                # Look specifically for an active FY opening balance trade created for reconciliation:
                auto_align_buy = db.execute(
                    text("""
                        SELECT id, trade_date, quantity, price
                        FROM transactions
                        WHERE user_id = :uid
                          AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym OR (isin = :isin AND isin != ''))
                          AND source_file = 'PL_Reconciliation_AutoAlign'
                          AND trade_type = 'BUY'
                          AND (:fdate = '' OR trade_date >= :fdate)
                          AND (:tdate = '' OR trade_date <= :tdate)
                        ORDER BY trade_date ASC, id ASC LIMIT 1
                    """),
                    {
                        "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                        "like_sym": like_pattern, "isin": resolved_isin or "", "fdate": from_date or "", "tdate": to_date or ""
                    }
                ).first()

                # Check if auto_align_buy was actually consumed in FIFO P&L for this statement period
                pnl_consumed_qty = 0.0
                if auto_align_buy:
                    pnl_consumed_row = db.execute(
                        text("""
                            SELECT COALESCE(SUM(quantity), 0.0)
                            FROM pnl
                            WHERE user_id = :uid
                              AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym OR (isin = :isin AND isin != ''))
                              AND buy_date = :bdate
                              AND (:fdate = '' OR sell_date >= :fdate)
                              AND (:tdate = '' OR sell_date <= :tdate)
                        """),
                        {
                            "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                            "like_sym": like_pattern, "isin": resolved_isin or "",
                            "bdate": auto_align_buy[1], "fdate": from_date or "", "tdate": to_date or ""
                        }
                    ).first()
                    pnl_consumed_qty = float(pnl_consumed_row[0] or 0.0) if pnl_consumed_row else 0.0

                # Query any intraday purchases and other intra-year delivery purchases for this stock
                intra_buy_row = db.execute(
                    text("""
                        SELECT COALESCE(SUM(quantity * buy_price), 0.0)
                        FROM intraday
                        WHERE user_id = :uid
                          AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym)
                          AND (:fdate = '' OR trade_date >= :fdate)
                          AND (:tdate = '' OR trade_date <= :tdate)
                    """),
                    {
                        "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                        "like_sym": like_pattern, "fdate": from_date or "", "tdate": to_date or ""
                    }
                ).first()
                intra_buy_val = float(intra_buy_row[0] or 0.0) if intra_buy_row else 0.0

                # Query already matched delivery cost from other actual trades in pnl (excluding auto_align_buy)
                other_pnl_cost_row = db.execute(
                    text("""
                        SELECT COALESCE(SUM(quantity * buy_price), 0.0)
                        FROM pnl
                        WHERE user_id = :uid
                          AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym OR (isin = :isin AND isin != ''))
                          AND buy_date IS NOT NULL AND buy_price > 0.001
                          AND (:abdate = '' OR buy_date != :abdate)
                          AND (:fdate = '' OR sell_date >= :fdate)
                          AND (:tdate = '' OR sell_date <= :tdate)
                    """),
                    {
                        "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                        "like_sym": like_pattern, "isin": resolved_isin or "",
                        "abdate": auto_align_buy[1] if auto_align_buy else "",
                        "fdate": from_date or "", "tdate": to_date or ""
                    }
                ).first()
                other_matched_cost = float(other_pnl_cost_row[0] or 0.0) if other_pnl_cost_row else 0.0

                if auto_align_buy and pnl_consumed_qty > 0.01:
                    # Active opening lot exists and was consumed by FIFO: calibrate it to absorb the exact remaining buy value
                    chosen_txn_id = auto_align_buy[0]
                    chosen_txn_date = auto_align_buy[1]
                    chosen_txn_qty = float(auto_align_buy[2] or 0.0)
                    old_price = float(auto_align_buy[3] or 0.0)

                    rem_buy_val = max(0.0, b_buy - intra_buy_val - other_matched_cost)

                    # Check if historical trades consumed in pnl carry unadjusted pre-corporate-action prices
                    # that cause rem_buy_val to be <= 0.001 or other_matched_cost >= b_buy
                    pnl_consumed_txns = db.execute(
                        text("""
                            SELECT DISTINCT t.id, t.trade_date, t.price
                            FROM transactions t
                            JOIN pnl p ON p.user_id = t.user_id 
                               AND p.symbol = t.symbol 
                               AND p.buy_date = t.trade_date
                            WHERE t.user_id = :uid 
                              AND (UPPER(t.symbol) = :sym OR UPPER(t.symbol) IN :raw_candidates OR UPPER(t.symbol) LIKE :like_sym OR (t.isin = :isin AND t.isin != ''))
                              AND t.trade_type = 'BUY'
                              AND t.trade_date < :fdate
                              AND p.sell_date >= :fdate
                              AND p.sell_date <= :tdate
                              AND (t.source_file IS NULL OR t.source_file != 'PL_Reconciliation_AutoAlign')
                        """),
                        {
                            "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                            "like_sym": like_pattern, "isin": resolved_isin or "",
                            "fdate": from_date or "2025-04-01", "tdate": to_date or "2026-03-31"
                        }
                    ).fetchall()

                    if pnl_consumed_txns and (rem_buy_val <= 0.001 or other_matched_cost >= b_buy):
                        # Calibrate consumed historical trades to broker target cost basis
                        for pt in pnl_consumed_txns:
                            db.execute(text("UPDATE transactions SET price = :new_price WHERE id = :tid"), {"tid": pt[0], "new_price": target_price})

                        # Recalculate historical consumed quantity directly from pnl
                        hist_qty_row = db.execute(
                            text("""
                                SELECT COALESCE(SUM(quantity), 0.0)
                                FROM pnl
                                WHERE user_id = :uid
                                  AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym OR (isin = :isin AND isin != ''))
                                  AND buy_date IS NOT NULL
                                  AND buy_date < :fdate
                                  AND buy_price > 0.001
                                  AND (:fdate = '' OR sell_date >= :fdate)
                                  AND (:tdate = '' OR sell_date <= :tdate)
                            """),
                            {
                                "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                                "like_sym": like_pattern, "isin": resolved_isin or "",
                                "fdate": from_date or "", "tdate": to_date or ""
                            }
                        ).first()
                        hist_qty = float(hist_qty_row[0] or 0.0) if hist_qty_row else 0.0
                        new_hist_cost = hist_qty * target_price

                        # Any other intra-year delivery purchases (between fdate and tdate, excluding auto_align_buy)
                        intra_year_cost_row = db.execute(
                            text("""
                                SELECT COALESCE(SUM(quantity * buy_price), 0.0)
                                FROM pnl
                                WHERE user_id = :uid
                                  AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym OR (isin = :isin AND isin != ''))
                                  AND buy_date >= :fdate AND buy_date <= :tdate
                                  AND (:abdate = '' OR buy_date != :abdate)
                                  AND (:fdate = '' OR sell_date >= :fdate)
                                  AND (:tdate = '' OR sell_date <= :tdate)
                            """),
                            {
                                "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                                "like_sym": like_pattern, "isin": resolved_isin or "",
                                "abdate": auto_align_buy[1] if auto_align_buy else "",
                                "fdate": from_date or "", "tdate": to_date or ""
                            }
                        ).first()
                        intra_year_cost = float(intra_year_cost_row[0] or 0.0) if intra_year_cost_row else 0.0

                        rem_buy_val = max(0.0, b_buy - intra_buy_val - intra_year_cost - new_hist_cost)

                    effective_target_price = round(rem_buy_val / pnl_consumed_qty, 4) if (pnl_consumed_qty > 0 and rem_buy_val > 0) else target_price
                    new_auto_qty = pnl_consumed_qty if (chosen_txn_qty > pnl_consumed_qty and pnl_consumed_qty > 0.001) else chosen_txn_qty

                    db.execute(
                        text("UPDATE transactions SET price = :new_price, quantity = :new_qty WHERE id = :tid AND source_file = 'PL_Reconciliation_AutoAlign'"),
                        {"tid": chosen_txn_id, "new_price": effective_target_price, "new_qty": new_auto_qty}
                    )
                    # Clean up any duplicate 0-cost or redundant AutoAlign BUYs for this symbol within this statement period
                    db.execute(
                        text("""
                            DELETE FROM transactions 
                            WHERE user_id = :uid 
                              AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym OR (isin = :isin AND isin != ''))
                              AND source_file = 'PL_Reconciliation_AutoAlign'
                              AND trade_type = 'BUY'
                              AND (:fdate = '' OR trade_date >= :fdate)
                              AND (:tdate = '' OR trade_date <= :tdate)
                              AND id != :keep_id
                        """),
                        {
                            "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                            "like_sym": like_pattern, "isin": resolved_isin or "",
                            "fdate": from_date or "", "tdate": to_date or "",
                            "keep_id": chosen_txn_id
                        }
                    )
                    db.commit()

                    actions.append({
                        "symbol": symbol,
                        "action_type": "SYNC_BUY_PRICE",
                        "txn_id": chosen_txn_id,
                        "old_price": old_price,
                        "new_price": effective_target_price,
                        "quantity": new_auto_qty,
                        "result": "UPDATED",
                        "message": f"Calibrated active FY opening BUY #{chosen_txn_id} ({symbol}) buy price from ₹{old_price:,.2f} to ₹{effective_target_price:,.2f}."
                    })
                elif chosen_txn:
                    # Historical trades (prior years) were consumed by FIFO instead of a 2025 opening lot.
                    # 1. If the stock also has intraday trades in this period and this is a Combined row,
                    #    their buy cost is fixed in `intraday`, so delivery BUYs absorb (b_buy - intra_buy_val) / deliv_qty.
                    deliv_target_price = target_price
                    _is_combined_row = holding_term in ("combined", "")
                    _ht_filter = (
                        "('STCG', 'SHORT')" if holding_term == "stcg"
                        else ("('LTCG', 'LONG')" if holding_term == "ltcg" else "")
                    )
                    _ht_sql = f"AND UPPER(p.term_type) IN {_ht_filter}" if _ht_filter else ""
                    if holding_term != "intraday" and (not _is_combined_row or b_buy > intra_buy_val):
                        deliv_qty_row = db.execute(
                            text(f"""
                                SELECT COALESCE(SUM(p.quantity), 0.0)
                                FROM pnl p
                                WHERE p.user_id = :uid
                                  AND (UPPER(p.symbol) = :sym OR UPPER(p.symbol) IN :raw_candidates OR UPPER(p.symbol) LIKE :like_sym OR (p.isin = :isin AND p.isin != ''))
                                  AND (:fdate = '' OR p.sell_date >= :fdate)
                                  AND (:tdate = '' OR p.sell_date <= :tdate)
                                  {_ht_sql}
                            """),
                            {
                                "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                                "like_sym": like_pattern, "isin": resolved_isin or "",
                                "fdate": from_date or "", "tdate": to_date or ""
                            }
                        ).first()
                        deliv_pnl_qty = float(deliv_qty_row[0] or 0.0) if deliv_qty_row else 0.0
                        if deliv_pnl_qty > 0.001:
                            # If period pnl contains zero-cost bonus lots (no BUY txn on buy_date) and no pre-bonus
                            # BUY in this period is absorbing them, spread cost across the paid delivery lots.
                            paid_qty_row = db.execute(
                                text(f"""
                                    SELECT COALESCE(SUM(p.quantity), 0.0)
                                    FROM pnl p
                                    WHERE p.user_id = :uid
                                      AND (UPPER(p.symbol) = :sym OR UPPER(p.symbol) IN :raw_candidates OR UPPER(p.symbol) LIKE :like_sym OR (p.isin = :isin AND p.isin != ''))
                                      AND (:fdate = '' OR p.sell_date >= :fdate)
                                      AND (:tdate = '' OR p.sell_date <= :tdate)
                                      {_ht_sql}
                                      AND EXISTS (
                                          SELECT 1 FROM transactions t
                                          WHERE t.user_id = p.user_id
                                            AND (UPPER(t.symbol) = :sym OR UPPER(t.symbol) IN :raw_candidates OR UPPER(t.symbol) LIKE :like_sym OR (t.isin = :isin AND t.isin != ''))
                                            AND t.trade_type IN ('BUY', 'TRANSFER_IN', 'DEMERGER_IN', 'SPLIT_IN', 'BONUS_IN')
                                            AND t.trade_date = p.buy_date
                                      )
                                """),
                                {
                                    "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                                    "like_sym": like_pattern, "isin": resolved_isin or "",
                                    "fdate": from_date or "", "tdate": to_date or ""
                                }
                            ).first()
                            paid_deliv_qty = float(paid_qty_row[0] or 0.0) if paid_qty_row else 0.0
                            eff_deliv_qty = deliv_pnl_qty
                            if 0.001 < paid_deliv_qty < (deliv_pnl_qty - 0.001):
                                # Only spread across paid_deliv_qty if no pre-bonus BUY in this period's pnl
                                # is already absorbing the bonus via _ca_price_multiplier_for_buy.
                                has_absorbing_bonus = db.execute(
                                    text(f"""
                                        SELECT 1 FROM pnl p
                                        JOIN corporate_actions ca ON ca.user_id = p.user_id
                                        WHERE p.user_id = :uid
                                          AND (UPPER(p.symbol) = :sym OR UPPER(p.symbol) IN :raw_candidates OR UPPER(p.symbol) LIKE :like_sym OR (p.isin = :isin AND p.isin != ''))
                                          AND (:fdate = '' OR p.sell_date >= :fdate)
                                          AND (:tdate = '' OR p.sell_date <= :tdate)
                                          {_ht_sql}
                                          AND ca.action_type = 'BONUS'
                                          AND (UPPER(ca.symbol) = :sym OR UPPER(ca.symbol) IN :raw_candidates)
                                          AND ca.ex_date > p.buy_date
                                          AND (:tdate = '' OR ca.ex_date <= :tdate)
                                          AND EXISTS (
                                              SELECT 1 FROM transactions t
                                              WHERE t.user_id = p.user_id
                                                AND (UPPER(t.symbol) = :sym OR UPPER(t.symbol) IN :raw_candidates OR UPPER(t.symbol) LIKE :like_sym OR (t.isin = :isin AND t.isin != ''))
                                                AND t.trade_type IN ('BUY', 'TRANSFER_IN', 'DEMERGER_IN', 'SPLIT_IN', 'BONUS_IN')
                                                AND t.trade_date = p.buy_date
                                          )
                                        LIMIT 1
                                    """),
                                    {
                                        "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                                        "like_sym": like_pattern, "isin": resolved_isin or "",
                                        "fdate": from_date or "", "tdate": to_date or ""
                                    }
                                ).first()
                                if not has_absorbing_bonus:
                                    eff_deliv_qty = paid_deliv_qty
                            if (_is_combined_row and intra_buy_val > 0.0) or eff_deliv_qty < (deliv_pnl_qty - 0.001):
                                # Check if any intraday trades share the exact same trade_date as consumed delivery BUYs
                                # (updating that BUY's price shifts both delivery & intraday on that date).
                                overlap_intra_qty = 0.0
                                fixed_intra_val = 0.0
                                if _is_combined_row and intra_buy_val > 0.0:
                                    overlap_row = db.execute(
                                        text(f"""
                                            SELECT COALESCE(SUM(i.quantity), 0.0), COALESCE(SUM(i.quantity * i.buy_price), 0.0)
                                            FROM intraday i
                                            WHERE i.user_id = :uid
                                              AND (UPPER(i.symbol) = :sym OR UPPER(i.symbol) IN :raw_candidates OR UPPER(i.symbol) LIKE :like_sym)
                                              AND (:fdate = '' OR i.trade_date >= :fdate)
                                              AND (:tdate = '' OR i.trade_date <= :tdate)
                                              AND EXISTS (
                                                  SELECT 1 FROM pnl p
                                                  WHERE p.user_id = i.user_id
                                                    AND (UPPER(p.symbol) = :sym OR UPPER(p.symbol) IN :raw_candidates OR UPPER(p.symbol) LIKE :like_sym OR (p.isin = :isin AND p.isin != ''))
                                                    AND p.buy_date = i.trade_date
                                                    AND (:fdate = '' OR p.sell_date >= :fdate)
                                                    AND (:tdate = '' OR p.sell_date <= :tdate)
                                                    {_ht_sql}
                                              )
                                        """),
                                        {
                                            "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                                            "like_sym": like_pattern, "isin": resolved_isin or "",
                                            "fdate": from_date or "", "tdate": to_date or "",
                                        }
                                    ).first()
                                    overlap_intra_qty = float(overlap_row[0] or 0.0) if overlap_row else 0.0
                                    overlap_intra_val = float(overlap_row[1] or 0.0) if overlap_row else 0.0
                                    fixed_intra_val = max(0.0, intra_buy_val - overlap_intra_val)
                                denom_qty = eff_deliv_qty + overlap_intra_qty
                                if denom_qty > 0.001:
                                    deliv_target_price = round((b_buy - fixed_intra_val) / denom_qty, 4)

                    # 2. Fetch consumed BUYs in pnl for this period along with each BUY's max sell_date
                    #    so SPLIT scaling only applies to splits that happened BEFORE the shares were sold.
                    pnl_consumed_txns = db.execute(
                        text(f"""
                            SELECT t.id, t.trade_date, MAX(p.sell_date) AS max_sell_date
                            FROM transactions t
                            JOIN pnl p ON p.user_id = t.user_id 
                               AND (p.symbol = t.symbol OR (p.isin = t.isin AND t.isin IS NOT NULL AND t.isin != ''))
                               AND p.buy_date = t.trade_date
                            WHERE t.user_id = :uid 
                              AND (UPPER(t.symbol) = :sym OR UPPER(t.symbol) IN :raw_candidates OR UPPER(t.symbol) LIKE :like_sym OR (t.isin = :isin AND t.isin != ''))
                              AND t.trade_type = 'BUY'
                              AND t.trade_date <= :tdate
                              AND p.sell_date >= :fdate
                              AND p.sell_date <= :tdate
                              {_ht_sql}
                            GROUP BY t.id, t.trade_date
                        """),
                        {
                            "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                            "like_sym": like_pattern, "isin": resolved_isin or "",
                            "fdate": from_date or "2025-04-01", "tdate": to_date or "2026-03-31"
                        }
                    ).fetchall()
                    sell_cutoff_by_tid = {int(pt[0]): str(pt[2] or to_date or "")[:10] for pt in pnl_consumed_txns}

                    old_price = float(chosen_txn.price or 0.0)
                    chosen_cutoff = sell_cutoff_by_tid.get(int(chosen_txn.id), "")
                    if not chosen_cutoff:
                        # Check max sell date for chosen_txn's trade_date if matched by date
                        for pt in pnl_consumed_txns:
                            if str(pt[1] or "")[:10] == str(chosen_txn.trade_date or "")[:10]:
                                chosen_cutoff = str(pt[2] or "")[:10]
                                break
                    chosen_mult = _ca_price_multiplier_for_buy(
                        db, user_id, symbol, raw_candidates, str(chosen_txn.trade_date or ""), chosen_cutoff or (to_date or "")
                    )
                    chosen_adj_price = round(deliv_target_price * chosen_mult, 4)

                    if chosen_adj_price > 0.0 and (not pnl_consumed_txns or int(chosen_txn.id) in sell_cutoff_by_tid):
                        db.execute(
                            text("UPDATE transactions SET price = :new_price WHERE id = :tid"),
                            {"tid": chosen_txn.id, "new_price": chosen_adj_price}
                        )
                    for pt in pnl_consumed_txns:
                        pt_cutoff = str(pt[2] or to_date or "")[:10]
                        pt_mult = _ca_price_multiplier_for_buy(
                            db, user_id, symbol, raw_candidates, str(pt[1] or ""), pt_cutoff
                        )
                        pt_adj_price = round(deliv_target_price * pt_mult, 4)
                        if pt_adj_price > 0.0:
                            db.execute(
                                text("UPDATE transactions SET price = :new_price WHERE id = :tid"),
                                {"tid": pt[0], "new_price": pt_adj_price},
                            )

                    # For intraday discrepancies, also calibrate same-day BUY transactions in this period
                    if holding_term == "intraday":
                        intra_consumed_txns = db.execute(
                            text("""
                                SELECT DISTINCT t.id
                                FROM transactions t
                                JOIN intraday i ON i.user_id = t.user_id
                                   AND i.trade_date = t.trade_date
                                   AND (UPPER(i.symbol) = UPPER(t.symbol) OR UPPER(i.symbol) IN :raw_candidates OR UPPER(i.symbol) LIKE :like_sym)
                                WHERE t.user_id = :uid
                                  AND (UPPER(t.symbol) = :sym OR UPPER(t.symbol) IN :raw_candidates OR UPPER(t.symbol) LIKE :like_sym OR (t.isin = :isin AND t.isin != ''))
                                  AND t.trade_type = 'BUY'
                                  AND t.trade_date >= :fdate
                                  AND t.trade_date <= :tdate
                            """),
                            {
                                "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                                "like_sym": like_pattern, "isin": resolved_isin or "",
                                "fdate": from_date or "2025-04-01", "tdate": to_date or "2026-03-31"
                            }
                        ).fetchall()
                        for itxn in intra_consumed_txns:
                            db.execute(text("UPDATE transactions SET price = :new_price WHERE id = :tid"), {"tid": itxn[0], "new_price": target_price})

                    # 2. Clean up any unconsumed PL_Reconciliation_AutoAlign dummy buys for this symbol in this period to prevent phantom holdings
                    db.execute(
                        text("""
                            DELETE FROM transactions 
                            WHERE user_id = :uid 
                              AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym OR (isin = :isin AND isin != ''))
                              AND source_file = 'PL_Reconciliation_AutoAlign'
                              AND trade_type = 'BUY'
                              AND (:fdate = '' OR trade_date >= :fdate)
                              AND (:tdate = '' OR trade_date <= :tdate)
                        """),
                        {
                            "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                            "like_sym": like_pattern, "isin": resolved_isin or "",
                            "fdate": from_date or "", "tdate": to_date or ""
                        }
                    )
                    db.commit()

                    actions.append({
                        "symbol": symbol,
                        "action_type": "SYNC_BUY_PRICE",
                        "txn_id": chosen_txn.id,
                        "old_price": old_price,
                        "new_price": target_price,
                        "quantity": float(chosen_txn.quantity or 0.0),
                        "result": "UPDATED",
                        "message": f"Updated purchase cost on consumed trade #{chosen_txn.id} ({symbol}, {chosen_txn.trade_date}) from ₹{old_price:,.2f} to ₹{target_price:,.2f}."
                    })
                else:
                    # Fallback: create opening BUY on effective_b_date
                    adj_qty = quantity if quantity > 0 else 1.0
                    adj_price = round(target_price, 4) if target_price > 0 else (round(b_buy / adj_qty, 4) if adj_qty > 0 else 100.0)

                    db.execute(
                        text("""
                            INSERT IGNORE INTO transactions
                            (user_id, symbol, company_name, exchange, isin, segment,
                             trade_date, quantity, price, trade_type,
                             brokerage, tax_charges, broker, source_file, remarks, trade_id)
                            VALUES (:uid, :sym, :comp, 'NSE', :isin, 'EQ',
                                    :tdate, :qty, :price, 'BUY',
                                    0, 0, :broker, 'PL_Reconciliation_AutoAlign', 'Opening Balance Cost Calibration', '')
                        """),
                        {
                            "uid": user_id, "sym": symbol, "comp": symbol, "isin": final_isin,
                            "tdate": effective_b_date, "qty": adj_qty, "price": adj_price, "broker": broker or "Manual"
                        }
                    )
                    db.commit()
                    actions.append({
                        "symbol": symbol,
                        "action_type": "CREATE_OPENING_BUY",
                        "price": adj_price,
                        "quantity": adj_qty,
                        "trade_date": effective_b_date,
                        "result": "CREATED",
                        "message": f"Created active FY opening adjustment BUY for {adj_qty:g} {symbol} @ ₹{adj_price:,.2f} on {effective_b_date}."
                    })


            elif action_type in ("CREATE_MISSING_TRADE", "CREATE_TRADE"):
                buy_val = float(corr.get("buy_val", corr.get("broker_buy_val", 0.0)) or 0.0)
                sell_val = float(corr.get("sell_val", corr.get("broker_sell_val", 0.0)) or 0.0)
                project_buy_val = float(corr.get("project_buy_val", corr.get("p_buy", 0.0)) or 0.0)
                project_sell_val = float(corr.get("project_sell_val", corr.get("p_sell", 0.0)) or 0.0)
                project_qty = float(corr.get("project_qty", corr.get("p_qty", 0.0)) or 0.0)

                from_date_str = str(corr.get("from_date") or from_date or "").strip()
                to_date_str = str(corr.get("to_date") or to_date or "").strip()
                final_isin = isin or resolved_isin or ""

                # Step 1: Idempotency cleanup for this symbol's previous auto-created adjustments in this FY
                db.execute(
                    text("""
                        DELETE FROM transactions
                        WHERE user_id = :uid
                          AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym OR (isin = :isin AND isin != ''))
                          AND source_file = 'PL_Reconciliation_AutoAlign'
                          AND trade_type = 'SELL'
                          AND (:fdate = '' OR trade_date >= :fdate)
                          AND (:tdate = '' OR trade_date <= :tdate)
                    """),
                    {
                        "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                        "like_sym": like_pattern, "isin": final_isin,
                        "fdate": from_date_str, "tdate": to_date_str
                    }
                )
                db.commit()

                # Step 2: Determine missing quantity and amounts
                if project_qty > 0 and quantity > (project_qty + 1e-4):
                    eff_qty = round(quantity - project_qty, 4)
                    eff_buy_val = max(0.0, buy_val - project_buy_val) if buy_val > project_buy_val else round(buy_val * (eff_qty / quantity), 2)
                    eff_sell_val = max(0.0, sell_val - project_sell_val) if sell_val > project_sell_val else round(sell_val * (eff_qty / quantity), 2)
                else:
                    eff_qty = quantity
                    eff_buy_val = buy_val
                    eff_sell_val = sell_val

                if eff_qty > 0 and eff_buy_val > 0:
                    buy_price = round(eff_buy_val / eff_qty, 4)
                elif buy_val == 0.0 or eff_buy_val == 0.0:
                    # Explicit zero-cost basis (e.g. Rights Entitlements -RE or Bonus shares)
                    buy_price = 0.0
                else:
                    buy_price = float(corr.get("buy_price", 0.0) or target_price)

                sell_price = round(eff_sell_val / eff_qty, 4) if (eff_qty > 0 and eff_sell_val > 0) else float(corr.get("sell_price", 0.0) or 0.0)

                # Step 3: Date Resolution (Corporate Actions -> Trade Date -> Period Date)
                ca_date = None
                try:
                    ca_row = db.execute(
                        text("""
                            SELECT ex_date FROM corporate_actions
                            WHERE (UPPER(symbol) = :sym OR isin = :isin)
                              AND action_type = 'BUYBACK'
                              AND (:fdate = '' OR ex_date >= :fdate)
                              AND (:tdate = '' OR ex_date <= :tdate)
                            ORDER BY ex_date DESC LIMIT 1
                        """),
                        {"sym": symbol, "isin": final_isin, "fdate": from_date_str, "tdate": to_date_str}
                    ).first()
                    if ca_row and ca_row[0]:
                        ca_date = str(ca_row[0])
                except Exception:
                    pass

                b_date = corr.get("buy_date") or from_date_str or (trade_date if trade_date and str(trade_date) <= "2025-04-30" else "2023-04-01")
                s_date = corr.get("sell_date") or ca_date or to_date_str or (trade_date if trade_date and str(trade_date) >= "2023-04-01" else "2024-03-31")

                # Step 4: Check existing portfolio holding as of s_date
                holding_row = db.execute(
                    text("""
                        SELECT COALESCE(SUM(CASE WHEN trade_type IN ('BUY', 'TRANSFER_IN', 'DEMERGER_IN', 'SPLIT_IN', 'BONUS_IN') THEN quantity ELSE -quantity END), 0.0)
                        FROM transactions
                        WHERE user_id = :uid
                          AND (UPPER(symbol) = :sym OR UPPER(symbol) IN :raw_candidates OR UPPER(symbol) LIKE :like_sym OR (isin = :isin AND isin != ''))
                          AND trade_date <= :sdate
                          AND source_file != 'PL_Reconciliation_AutoAlign'
                    """),
                    {
                        "uid": user_id, "sym": symbol, "raw_candidates": tuple(raw_candidates),
                        "like_sym": like_pattern, "isin": final_isin, "sdate": s_date
                    }
                ).first()
                user_holding = float(holding_row[0] or 0.0) if holding_row else 0.0
                deficit_buy_qty = round(eff_qty - max(0.0, user_holding), 4)

                created_sub = []
                # Only create BUY if user has a holding deficit!
                if deficit_buy_qty > 0.001 and (buy_price > 0 or eff_buy_val == 0.0):
                    db.execute(
                        text("""
                            INSERT IGNORE INTO transactions
                            (user_id, symbol, company_name, exchange, isin, segment,
                             trade_date, quantity, price, trade_type,
                             brokerage, tax_charges, broker, source_file, remarks, trade_id)
                            VALUES (:uid, :sym, :comp, 'NSE', :isin, 'EQ',
                                    :tdate, :qty, :price, 'BUY',
                                    0, 0, :broker, 'PL_Reconciliation_AutoAlign', 'Auto-created BUY deficit from Broker P&L Statement', '')
                        """),
                        {
                            "uid": user_id, "sym": symbol, "comp": symbol, "isin": final_isin,
                            "tdate": b_date, "qty": deficit_buy_qty, "price": buy_price, "broker": broker or "Manual"
                        }
                    )
                    created_sub.append(f"BUY deficit {deficit_buy_qty:g} @ ₹{buy_price:,.2f}")

                # Always create missing SELL (including ₹0.00 write-offs for delisted/extinguished/lapsed shares)
                has_zero_sell_loss = (sell_price == 0.0 and (eff_buy_val > 0 or abs(float(corr.get("diff", 0.0) or 0.0)) > 0.01))
                if eff_qty > 0 and (sell_price > 0 or has_zero_sell_loss):
                    db.execute(
                        text("""
                            INSERT IGNORE INTO transactions
                            (user_id, symbol, company_name, exchange, isin, segment,
                             trade_date, quantity, price, trade_type,
                             brokerage, tax_charges, broker, source_file, remarks, trade_id)
                            VALUES (:uid, :sym, :comp, 'NSE', :isin, 'EQ',
                                    :tdate, :qty, :price, 'SELL',
                                    0, 0, :broker, 'PL_Reconciliation_AutoAlign', 'Auto-created missing SELL from broker statement (e.g. Buyback)', '')
                        """),
                        {
                            "uid": user_id, "sym": symbol, "comp": symbol, "isin": final_isin,
                            "tdate": s_date, "qty": eff_qty, "price": max(0.0, sell_price), "broker": broker or "Manual"
                        }
                    )
                    created_sub.append(f"SELL {eff_qty:g} @ ₹{max(0.0, sell_price):,.2f}")

                db.commit()
                actions.append({
                    "symbol": symbol,
                    "action_type": "CREATE_MISSING_TRADE",
                    "quantity": eff_qty,
                    "result": "CREATED",
                    "message": f"Created missing tradebook entries for {symbol}: " + " & ".join(created_sub) + "."
                })

            elif action_type in ("MAP_ALIAS", "MAP_SYMBOL"):
                raw_sym = str(corr.get("raw_symbol", "")).strip().upper()
                canon_sym = str(corr.get("canonical_symbol", symbol)).strip().upper()
                if raw_sym and canon_sym and raw_sym != canon_sym:
                    db.execute(
                        text("""
                            INSERT INTO symbol_normalisation (raw_symbol, canonical_symbol, last_used)
                            VALUES (:raw, :canon, NOW())
                            ON DUPLICATE KEY UPDATE canonical_symbol = :canon, last_used = NOW()
                        """),
                        {"raw": raw_sym, "canon": canon_sym}
                    )
                    if isin:
                        db.execute(
                            text("""
                                INSERT INTO user_stock_symbol_mapping (user_id, isin, broker, symbol)
                                VALUES (:uid, :isin, :broker, :sym)
                                ON DUPLICATE KEY UPDATE isin = :isin, updated_at = NOW()
                            """),
                            {"uid": user_id, "isin": isin, "broker": broker, "sym": raw_sym}
                        )
                    db.commit()
                    actions.append({
                        "symbol": symbol,
                        "action_type": "MAP_ALIAS",
                        "result": "MAPPED",
                        "message": f"Mapped scrip alias '{raw_sym}' ➔ '{canon_sym}'."
                    })

        # Recalculate derived FIFO engine if any equity changes were made
        if any(a.get("result") in ("UPDATED", "CREATED", "MAPPED") and not a.get("action_type", "").endswith("_FNO_TRADE") for a in actions):
            from backend.services.engine import recalculate_derived
            recalculate_derived(user_id, db)
            logger.info(f"[PL_Reconciliation] Applied {len(actions)} corrections and recalculated derived tables for user {user_id}")

        # Rebuild F&O FIFO P&L if any F&O trades were added, calibrated, or removed
        if any(a.get("action_type", "").endswith("_FNO_TRADE") for a in actions):
            from backend.services.fno_dividend_adjustment_service import rebuild_fno_pnl_with_synthetic
            rebuild_fno_pnl_with_synthetic(user_id, db)
            logger.info(f"[PL_Reconciliation] Rebuilt F&O P&L with synthetic for user {user_id}")

        return {
            "status": "success" if not errors else ("partial" if actions else "error"),
            "message": f"Applied {len(actions)} correction(s)" + (f"; {len(errors)} error(s)" if errors else ""),
            "actions_taken": actions,
            "errors": errors,
        }

    except Exception as e:
        db.rollback()
        logger.error(f"Error applying P&L corrections for user {user_id}: {e}", exc_info=True)
        return {
            "status": "error",
            "message": f"Failed to apply P&L corrections: {str(e)}",
            "actions_taken": actions,
            "errors": errors + [str(e)],
        }
    finally:
        if close_db:
            db.close()