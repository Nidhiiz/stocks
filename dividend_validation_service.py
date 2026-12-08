import sys
from pathlib import Path
import pandas as pd
import re
import math
import json
from datetime import datetime, timedelta

from sqlalchemy import text
from backend.database import SessionLocal
from backend.services.holdings_engine import (
    _load_transactions, _isin_or_sym_key, _ensure,
    _add_lot, _consume_fifo, _apply_split, _bonus_multiplier, _split_multiplier, _parse_ratio, _ensure_ca_columns
)
from backend.services.corp_actions_service import get_corporate_actions_fy

AMOUNT_TOLERANCE = 5.0   # rupees, for matching + gross/net mismatch flags
DPS_TOLERANCE = 0.01     # rupees per share, for DPS mismatch flag
BUYBACK_PRICE_TOLERANCE_PCT = 0.02  # 2% price band to match a SELL txn to a buyback

# --- Parsers ---
# NOTE ON COLUMN INDICES: verify these against a real exported file before
# trusting output. Different bank export tools place description/amount in
# different columns. If your bank's actual columns differ, change desc_col /
# amt_col below (or better: make the UI let the user pick which column is
# which, instead of hardcoding).

def parse_bank(df: pd.DataFrame) -> pd.DataFrame:
    desc_col = 1 if len(df.columns) > 1 else 0   # B = narration
    amt_col = 5 if len(df.columns) > 5 else len(df.columns) - 1   # F = actual amount
    date_col = 0   # A = date (as per user input)

    df['raw_description'] = df.iloc[:, desc_col].astype(str)

    _DIV_QUALIFIERS = r'(?:ORDI|EQ|NIL|FIN|INT2?|FNL|SPL|SPECIAL)?'

    def extract_bank_company(desc):
        raw = str(desc).strip()
        desc = raw
        m = re.search(r'ACH\s*C-\s*(.+)', desc, re.IGNORECASE)
        if m:
            desc = m.group(1)
        else:
            desc = re.sub(r'(?i)^NEFT\s*CR-\s*', '', desc)
        desc = re.sub(r'-\d{4,}\s*$', '', desc).strip()
        desc = re.sub(r'(?i)\s*' + _DIV_QUALIFIERS + r'\s*DIV(?:IDEND)?.*$', '', desc).strip()
        desc = re.sub(r'\d{6,}\s*$', '', desc).strip()
        desc = re.sub(r'[-\s]+$', '', desc).strip()
        return desc if desc else raw

    df['company'] = df['raw_description'].apply(extract_bank_company)
    df['net_amount'] = pd.to_numeric(df.iloc[:, amt_col], errors='coerce').fillna(0)
    df['txn_date'] = pd.to_datetime(df.iloc[:, date_col], errors='coerce', dayfirst=True)

    zero_rows = df[df['net_amount'] == 0]
    if not zero_rows.empty:
        print(f"[BankParse] WARNING: {len(zero_rows)} row(s) had amount=0 and will be dropped:")
        print(zero_rows[['raw_description']].to_string())

    df = df[df['net_amount'] != 0].copy()
    df['ex_date'] = pd.NaT
    df['source'] = 'Bank'
    df['isin'] = ''
    return df[['company', 'raw_description', 'isin', 'ex_date', 'net_amount', 'source', 'txn_date']]
    

def parse_ais(df: pd.DataFrame) -> pd.DataFrame:
    """
    AIS gross_amount per company may be a MIX of dividend + buyback proceeds
    reported under the same head (SFT-004 dividend + SFT-018/securities sale
    sometimes land in the same statement export depending on how the user
    downloaded it). We do NOT try to split them here — that's done later in
    reconcile_dividends() using the broker's own buyback CA + holdings data,
    since AIS itself doesn't label which portion is which.
    """
    df.rename(columns={1: 'company', 2: 'amount'}, inplace=True)

    def clean_gov_company(name):
        name = str(name).strip()
        name = re.sub(r'[^\x00-\x7F]+$', '', name).strip()
        name = re.sub(r'\s+\d+\s*$', '', name).strip()
        return name

    df['raw_description'] = df['company'].astype(str)
    df['company'] = df['company'].apply(clean_gov_company)
    df['gross_amount'] = pd.to_numeric(df['amount'], errors='coerce').fillna(0)
    df = df[df['gross_amount'] != 0].copy()
    df['ex_date'] = pd.NaT
    df['source'] = 'AIS'
    df['isin'] = ''
    return df[['company', 'raw_description', 'isin', 'ex_date', 'gross_amount', 'source']]

# --- Utils ---
from backend.services.isin_resolver import resolve_isin, isin_to_canonical

SYMBOL_ALIASES = {
    "SBIN": ["STATE BANK OF INDIA", "SBI"],
    "TATAMOTORS": ["TATA MOTORS", "TATA MOTORS LTD", "TATA MOTORS LIMITED", "TMPV"],
    "TCS": ["TATA CONSULTANCY SERVICES", "TCS"],
    "CAMS": ["COMPUTER AGE MANAGEMENT SERVICES", "CAMS"],
    "MAHSCOOTER": ["MAHARASHTRA SCOOTERS"],
    "BAJAJFINSV": ["BAJAJ FINSERV"],
    "ITC": ["ITC"],
    "HDFCBANK": ["HDFC BANK", "HOUSING DEVELOPMENT FINANCE CORP BANK", "HDFC BANK SPL", "HDFC BANK FINAL"],
    "BAJAJHLDNG": ["BAJAJ HOLDINGS AND INVESTMENT", "BAJAJ HOLDINGS"],
    "COALINDIA": ["COAL INDIA"],
    "BAYERCROP": ["BAYER CROPSCIENCE"],
    "DABUR": ["DABUR INDIA"],
    "HUDCO": ["HOUSING AND URBAN DEVELOPMENT CORP", "HUDCO", "HUDCO LTD-HD", "HOUSING AND URBAN DEVELOPMENT CORPORATION"],
    "PTL": ["PTL ENTERPRISES"],
    "INFY": ["INFOSYS"],
    "WIPRO": ["WIPRO", "WIPROLIMITED"],
    "ICICIBANK": ["ICICI BANK"],
    "RELIANCE": ["RELIANCE INDUSTRIES"],
    "ONGC": ["OIL AND NATURAL GAS CORP", "OIL AND NATURAL GAS CORPORATION"],
    "NMDC": ["NMDC", "NATIONAL MINERAL DEVELOPMENT CORP", "NATIONAL MINERAL DEVELOPMENT CORPORATION"],
    "SUNDARMHLD": ["SUNDARAM FINANCE HOLDINGS", "SUNDARAM FINANCE INVESTMENTS"],
    "TSFINV": ["SUNDARAM FINANCE HOLDINGS", "SUNDARAM FINANCE INVESTMENTS"],
    "HEROMOTOCO": ["HERO MOTOCORP", "HEROMOTOCORPLTD", "HERO MOTOCORP LTD"],
    "BHARTIHEXA": ["BHARTI HEXACOM", "BHARTIHEXACOMLIMIT"],
    "LICI": ["LIFE INSURANCE CORPORATION OF INDIA", "LIC"],
    "EIHOTEL": ["EIH", "EIH LIMITED"],
    "PNBHOUSING": ["PNB HOUSING FINANCE", "PNB HOU"],
    "NLCINDIA": ["NLC INDIA", "NEYVELI LIGNITE", "NLC INDIA LTD"],
    "NHPC": ["NHPC"],
    "HAL": ["HINDUSTAN AERONAUTICS", "HINDUSTANAERONAUTICS"],
    "IRCTC": ["INDIAN RAILWAY CATERING AND TOURISM CORP", "INDIAN RAILWAY CATERING AND TOURISM CORPORATION"],
    "GICRE": ["GENERAL INSURANCE CORPORATION OF INDIA"],
    "SCI": ["SHIPPING CORPORATION OF INDIA", "SHIPPING CORPORATION", "THE SHIPPING CORPORA"],
    "OIL": ["OIL INDIA", "OIL INDIA LIMITED"],
    "IRCON": ["IRCON INTERNATIONAL"],
    "SJVN": ["SJVN"],
    "MOIL": ["MOIL"],
    "BIOCON": ["BIOCON", "BIOCONLIMITED"],
    "ABSLAMC": ["ADITYA BIRLA SUN LIFE AMC"],
    "GPIL": ["GODAWARI POWER AND ISPAT", "GPIL FINL"],
    "BANDHANBNK": ["BANDHAN BANK"],
    "ARE&M": ["AMARA RAJA ENERGY AND MOBILITY", "AMARA RAJA BATTERIES", "AMARARAJA"],
    "ENGINERSIN": ["ENGINEERS INDIA"],
    "GPPL": ["GUJARAT PIPAVAV PORT", "GUJARATPIPAVAVPORT"],
    "SATIA": ["SATIA INDUSTRIES"],
    "HDBFS": ["HDB FINANCIAL SERVICES"],
    "UNITEDTEA": ["UNITED NILGIRI TEA ESTATES", "THE UNITED NILGIRI"],
    "SCILAL": ["SHIPPING CORPORATION OF INDIA LAND AND ASSETS"],
    "NXST": ["NEXUS SELECT TRUST"],
}

_ALIAS_TO_SYMBOL = {}
for _sym, _names in SYMBOL_ALIASES.items():
    for _n in _names:
        _ALIAS_TO_SYMBOL[_n.upper()] = _sym


def get_system_mappings():
    return _ALIAS_TO_SYMBOL


def normalize_company_name(name):
    if pd.isna(name) or not isinstance(name, str):
        return ""
    name = name.upper()
    name = name.replace('&', 'AND')
    for suffix in (' LIMITED', ' LTD.', ' LTD', ' PVT.', ' PVT', ' PRIVATE'):
        name = name.replace(suffix, '')
    name = re.sub(r'[^A-Z0-9 ]', ' ', name)
    name = re.sub(r'\s+', ' ', name).strip()
    return name


def alias_lookup(normalized_name):
    if not normalized_name:
        return None
    if normalized_name in _ALIAS_TO_SYMBOL:
        return _ALIAS_TO_SYMBOL[normalized_name]
    if normalized_name in SYMBOL_ALIASES:
        return normalized_name
    # CHANGED: only match alias_name AS a whole word/phrase INSIDE normalized_name.
    # Removed the reverse check (normalized_name inside alias_name) — that direction
    # is what let short/partial names falsely match unrelated aliases.
    best_sym, best_len = None, 0
    for alias_name, sym in _ALIAS_TO_SYMBOL.items():
        if re.search(r'\b' + re.escape(alias_name) + r'\b', normalized_name):
            if len(alias_name) > best_len:
                best_sym, best_len = sym, len(alias_name)
    if best_sym:
        # NEW: make fuzzy matches auditable
        print(f"[AliasFuzzy] '{normalized_name}' -> '{best_sym}' via partial alias '{'/'.join(k for k,v in _ALIAS_TO_SYMBOL.items() if v==best_sym)}' — verify correctness")
    return best_sym


def resolve_identifiers(df, manual_mappings=None):
    """
    Returns df with extra columns:
      normalized_company : resolved symbol (or normalized raw name if unresolved)
      resolution_source   : "manual" | "isin" | "alias" | "unresolved"
    """
    if manual_mappings is None:
        manual_mappings = {}
    df = df.copy()
    df['normalized_company'] = df['company'].apply(normalize_company_name)
    df['resolution_source'] = "unresolved"

    for idx, row in df.iterrows():
        comp_original = str(row.get('company', '')).strip()
        comp_normalized = row.get('normalized_company', '')

        if comp_original in manual_mappings:
            target = manual_mappings[comp_original]
            df.at[idx, 'normalized_company'] = comp_normalized if target == "<Unmap>" else target
            df.at[idx, 'resolution_source'] = "manual"
            continue
        elif comp_normalized in manual_mappings:
            target = manual_mappings[comp_normalized]
            df.at[idx, 'normalized_company'] = comp_normalized if target == "<Unmap>" else target
            df.at[idx, 'resolution_source'] = "manual"
            continue

        isin = row.get('isin', '')
        if pd.isna(isin) or str(isin).strip() == '':
            resolved_isin = resolve_isin(comp_normalized)
            if resolved_isin:
                df.at[idx, 'isin'] = resolved_isin

        if pd.notna(df.at[idx, 'isin']) and str(df.at[idx, 'isin']).strip() != '':
            sym = isin_to_canonical(df.at[idx, 'isin'])
            if sym:
                alias_sym = alias_lookup(sym)
                df.at[idx, 'normalized_company'] = alias_sym if alias_sym else sym
                df.at[idx, 'resolution_source'] = "isin"
                continue

        alias_sym = alias_lookup(comp_normalized)
        if alias_sym:
            df.at[idx, 'normalized_company'] = alias_sym
            df.at[idx, 'resolution_source'] = "alias"

    return df


# --- Holding Logic ---

def _load_all_corporate_actions(user_id: int) -> list[dict]:
    _ensure_ca_columns()
    db = SessionLocal()
    try:
        rows = db.execute(
            text("""SELECT id, symbol, isin, company_name, action_type, ex_date, record_date,
                      action_details, target_isin, target_symbol, cost_split_pct,
                      actual_tendered_qty, actual_tendered_price
               FROM corporate_actions
               WHERE user_id = :uid
               ORDER BY ex_date ASC, id ASC"""),
            {"uid": user_id},
        ).fetchall()
        return [dict(r._mapping) for r in rows]
    finally:
        db.close()


def _load_raw_transactions_df(user_id: int) -> pd.DataFrame:
    db = SessionLocal()
    try:
        rows = db.execute(
            text("""SELECT t.trade_date, t.symbol, t.company_name, 
                           COALESCE(m.isin, t.isin) as isin, 
                           t.trade_type, t.quantity, t.price, t.remarks
                    FROM transactions t
                    LEFT JOIN user_stock_symbol_mapping m 
                      ON t.user_id = m.user_id AND t.symbol = m.symbol
                    WHERE t.user_id=:uid AND t.segment='EQ' ORDER BY t.trade_date"""),
            {"uid": user_id},
        ).fetchall()
        return pd.DataFrame([dict(r._mapping) for r in rows])
    finally:
        db.close()


def _extract_buyback_price(details: dict) -> float:
    """
    Buyback price is rarely present in NSE's free-text 'purpose' field, so this
    mainly relies on a manually-entered action_details.buyback_price (added via
    the Corporate Actions "Add Manually" form -> Details field, e.g. "price:850").
    Falls back to parsing "Rs. X" patterns if present in raw text.
    """
    if not isinstance(details, dict):
        return 0.0
    for key in ("buyback_price", "price", "amount_per_share"):
        v = details.get(key)
        if v:
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    raw = str(details.get("raw", ""))
    m = re.search(r'(?:Rs\.?|Re\.?|₹)\s*([\d,]+\.?\d*)\s*(?:per\s*share)?', raw, re.IGNORECASE)
    if m:
        try:
            return float(m.group(1).replace(",", ""))
        except ValueError:
            pass
    return 0.0


def compute_expected_dividends_and_buybacks(user_id: int, fy_start: str, fy_end: str) -> tuple[list[dict], list[dict]]:
    """
    Replays transactions + corporate actions chronologically.
    Returns (expected_dividends, expected_buybacks) — two separate lists,
    each item: company, normalized_company(symbol), isin, ex_date, quantity,
    and either dps/expected_gross (dividend) or buyback_price/proceeds/type (buyback).
    """
    txns = _load_transactions(user_id)
    cas = _load_all_corporate_actions(user_id)
    raw_txn_df = _load_raw_transactions_df(user_id)

    # Load system-wide buyback prices from buyback_price_master
    db_bb = SessionLocal()
    master_prices = {}
    try:
        rows_bb = db_bb.execute(text("SELECT symbol, ex_date, buyback_price FROM buyback_price_master")).fetchall()
        for r_bb in rows_bb:
            sym_k = str(r_bb[0]).strip().upper()
            ex_k = str(r_bb[1])[:10]
            master_prices[(sym_k, ex_k)] = float(r_bb[2])
    except Exception as e_bb:
        print(f"[BuybackMaster] Error loading master prices: {e_bb}")
    finally:
        db_bb.close()

    events = []
    for r in txns:
        events.append({
            "date": str(r["trade_date"])[:10], "sort_order": 1, "kind": "TXN",
            "trade_type": str(r.get("trade_type", "")), "symbol": str(r.get("symbol", "")),
            "company": str(r.get("company_name") or r.get("symbol", "")),
            "isin_raw": str(r.get("isin") or ""),
            "qty": float(r.get("quantity", 0) or 0), "price": float(r.get("price", 0) or 0),
        })
    for r in cas:
        try:
            details = json.loads(str(r.get("action_details") or "{}"))
        except Exception:
            details = {}
        events.append({
            "id": r.get("id"),
            "date": str(r.get("ex_date") or "")[:10], "sort_order": 0, "kind": "CA",
            "action_type": str(r.get("action_type", "")), "symbol": str(r.get("symbol", "")),
            "company": str(r.get("company_name") or r.get("symbol", "")),
            "isin_raw": str(r.get("isin") or ""),
            "record_date": str(r.get("record_date") or r.get("ex_date") or "")[:10],
            "target_isin": str(r.get("target_isin") or "").strip().upper(),
            "target_symbol": str(r.get("target_symbol") or "").strip().upper(),
            "cost_split_pct": float(r.get("cost_split_pct") or 0.0),
            "actual_tendered_qty": r.get("actual_tendered_qty"),
            "actual_tendered_price": r.get("actual_tendered_price"),
            "details": details,
        })
    events.sort(key=lambda e: (e["date"], e["sort_order"]))

    portfolio = {}
    expected_dividends = []
    expected_buybacks = []

    for ev in events:
        ev_date = ev["date"]

        if ev["kind"] == "CA" and ev["action_type"] in ("DIVIDEND", "BUYBACK"):
            symbol = ev["symbol"]
            key = _isin_or_sym_key(symbol, ev["isin_raw"])
            check_date = ev.get("record_date") or ev_date

            if fy_start <= ev_date <= fy_end and key in portfolio and portfolio[key]["qty"] >= 0.01:
                state = portfolio[key]
                details = ev["details"]

                if ev["action_type"] == "DIVIDEND":
                    dps = details.get('amount_per_share', 0)
                    if dps == 0 and 'raw' in details:
                        m = re.search(r'(?:Rs\.?|Re\.?)\s*([\d\.]+)', str(details['raw']), re.IGNORECASE)
                        if m:
                            dps = float(m.group(1))
                    if dps > 0:
                        expected_dividends.append({
                            'company': state["company"] or state["symbol"],
                            'normalized_company': symbol,
                            'isin': key if not key.startswith("SYM:") else "",
                            'ex_date': ev_date, 'action_type': 'DIVIDEND',
                            'dps': float(dps), 'quantity': state["qty"],
                            'expected_gross': float(dps) * state["qty"],
                        })

                elif ev["action_type"] == "BUYBACK":
                    buyback_price = _extract_buyback_price(details)
                    if buyback_price <= 0:
                        m_key = (symbol.upper(), ev_date)
                        if m_key in master_prices:
                            buyback_price = master_prices[m_key]

                    qty_at_record = state["qty"]

                    actual_qty = 0.0
                    actual_value = 0.0
                    match_type = "ESTIMATED"

                    window_start = ev_date
                    window_end = str((pd.to_datetime(ev_date) + timedelta(days=60)).date())

                    if ev.get("actual_tendered_qty") is not None:
                        # TIER 1: User Manual Input
                        used_qty = float(ev.get("actual_tendered_qty"))
                        eff_price = ev.get("actual_tendered_price")
                        if eff_price is None or float(eff_price) <= 0.0:
                            eff_price = buyback_price
                        proceeds = used_qty * float(eff_price)
                        match_type = "✅ USER_MANUAL"
                    else:
                        # TIER 2 & 3: Detected or Estimated
                        if buyback_price > 0 and not raw_txn_df.empty:
                            band = buyback_price * BUYBACK_PRICE_TOLERANCE_PCT
                            cand = raw_txn_df[
                                (raw_txn_df["symbol"].astype(str).str.upper() == symbol.upper())
                                & (raw_txn_df["trade_type"].astype(str).str.upper() == "SELL")
                                & (raw_txn_df["trade_date"].astype(str) >= window_start)
                                & (raw_txn_df["trade_date"].astype(str) <= window_end)
                                & (raw_txn_df["price"].astype(float) >= buyback_price - band)
                                & (raw_txn_df["price"].astype(float) <= buyback_price + band)
                            ]
                            if not cand.empty:
                                actual_qty = float(cand["quantity"].sum())
                                actual_value = float((cand["quantity"] * cand["price"]).sum())
                                match_type = "ACTUAL"

                        if buyback_price <= 0 and not raw_txn_df.empty:
                            cand2 = raw_txn_df[
                                (raw_txn_df["symbol"].astype(str).str.upper() == symbol.upper())
                                & (raw_txn_df["trade_type"].astype(str).str.upper() == "SELL")
                                & (raw_txn_df["trade_date"].astype(str) >= window_start)
                                & (raw_txn_df["trade_date"].astype(str) <= window_end)
                            ]
                            if not cand2.empty:
                                actual_qty = float(cand2["quantity"].sum())
                                actual_value = float((cand2["quantity"] * cand2["price"]).sum())
                                match_type = "ACTUAL_NO_PRICE_MATCH"

                        if match_type in ("ACTUAL", "ACTUAL_NO_PRICE_MATCH") and actual_value > 0:
                            proceeds = actual_value
                            used_qty = actual_qty
                        else:
                            # TIER 3: Fallback / Guess
                            proceeds = qty_at_record * buyback_price
                            used_qty = qty_at_record
                            match_type = "⚠️ ESTIMATED (No tender data provided)" if buyback_price > 0 else "NO_PRICE_NO_SELLS"

                    # CHANGED: always append (even proceeds == 0) so it's visible in
                    # the mapping/verification flow instead of vanishing silently.
                    # A zero-proceeds buyback with match_type NO_PRICE_NO_SELLS tells
                    # you exactly why nothing was deducted — go add the price manually
                    # via Corporate Actions → Add Manually → Details ("price:1800").
                    expected_buybacks.append({
                        'ca_id': ev.get("id"),
                        'company': state["company"] or state["symbol"],
                        'normalized_company': symbol,
                        'isin': key if not key.startswith("SYM:") else "",
                        'ex_date': ev_date, 'action_type': 'BUYBACK',
                        'buyback_price': buyback_price, 'quantity': used_qty,
                        'expected_gross': proceeds, 'match_type': match_type,
                        'actual_tendered_qty': ev.get('actual_tendered_qty'),
                        'actual_tendered_price': ev.get('actual_tendered_price') or (buyback_price if buyback_price > 0 else None),
                    })
        # Apply portfolio changes
        if ev["kind"] == "TXN":
            symbol = ev["symbol"]; company = ev["company"]
            key = _isin_or_sym_key(symbol, ev["isin_raw"])
            state = _ensure(portfolio, key, symbol, company)
            tt = ev["trade_type"]; qty = ev["qty"]; price = ev["price"]

            if tt == "BUY":
                _add_lot(state, ev_date, qty, price, "BUY")
            elif tt == "SELL":
                _consume_fifo(state, qty, ev_date)
            elif tt == "TRANSFER_IN":
                _add_lot(state, ev_date, qty, price, "TRANSFER_IN")
            elif tt == "TRANSFER_OUT":
                _consume_fifo(state, qty, ev_date)
            elif tt == "BONUS":
                _add_lot(state, ev_date, qty, 0.0, "BONUS_TXN")
            elif tt == "DEMERGER_IN":
                _add_lot(state, ev_date, qty, 0.0, "DEMERGER_IN")
            elif tt == "MERGER_OUT":
                _consume_fifo(state, state["qty"], ev_date)

        elif ev["kind"] == "CA":
            symbol = ev["symbol"]
            key = _isin_or_sym_key(symbol, ev["isin_raw"])
            if key not in portfolio or portfolio[key]["qty"] < 0.01:
                continue
            state = portfolio[key]
            atype = ev["action_type"]; details = ev["details"]
            ratio = str(details.get("ratio") or "1:1")
            if atype == "SPLIT":
                mult = _split_multiplier(ratio, details)
                if mult > 1.001:
                    _apply_split(state, mult, ev_date)
            elif atype == "BONUS":
                frac = _bonus_multiplier(ratio)
                if frac > 0:
                    bonus_qty = round(state["qty"] * frac, 4)
                    _add_lot(state, ev_date, bonus_qty, 0.0, "BONUS_CA")
            elif atype == "MERGER":
                target_isin = ev.get("target_isin", "").strip().upper()
                target_symbol = ev.get("target_symbol", symbol).strip().upper()
                if not target_isin:
                    continue
                new_per, old_per = _parse_ratio(ratio)
                if old_per <= 0 or state["qty"] < 0.01:
                    continue
                old_qty = state["qty"]; old_value = state["invested_value"]
                new_qty = math.floor((old_qty * new_per) / old_per)
                if new_qty <= 0:
                    continue
                state["qty"] = 0.0; state["invested_value"] = 0.0; state["lots"] = []
                new_state = _ensure(portfolio, target_isin, target_symbol, ev.get("company", symbol))
                avg_new_price = round(old_value / new_qty, 4) if new_qty > 0 else 0.0
                _add_lot(new_state, ev_date, new_qty, avg_new_price, f"MERGER_FROM:{symbol}({ev_date})")
            elif atype == "DEMERGER":
                target_isin = ev.get("target_isin", "").strip().upper()
                target_symbol = ev.get("target_symbol", "").strip().upper()
                cost_pct = float(ev.get("cost_split_pct", details.get("cost_split_pct", 0.0)))
                if not target_isin:
                    continue
                new_per, old_per = _parse_ratio(ratio)
                if old_per <= 0 or state["qty"] < 0.01:
                    continue
                old_qty = state["qty"]; old_value = state["invested_value"]
                child_qty = math.floor((old_qty * new_per) / old_per)
                child_value = round(old_value * cost_pct, 2)
                parent_value = round(old_value - child_value, 4)
                if old_value > 0:
                    factor = parent_value / old_value
                    for lot in state["lots"]:
                        lot["price"] = round(lot["price"] * factor, 4)
                state["invested_value"] = parent_value
                if child_qty > 0:
                    child_state = _ensure(portfolio, target_isin, target_symbol, ev.get("company", ""))
                    avg_child = round(child_value / child_qty, 4) if child_qty > 0 else 0.0
                    _add_lot(child_state, ev_date, child_qty, avg_child, f"DEMERGER_FROM:{symbol}({ev_date})")

    return expected_dividends, expected_buybacks


def _expected_tds_rate(gross_amount, tds_rate, tds_threshold):
    return tds_rate if gross_amount > tds_threshold else 0.0


def get_broker_canonical_symbols(user_id: int) -> list[str]:
    """
    The authoritative list of symbols the broker (holdings) recognises for this
    user — used to restrict the mapping-override dropdown, since 'broker is
    master' per requirement.
    """
    db = SessionLocal()
    try:
        rows = db.execute(
            text("""
                SELECT DISTINCT smm.canonical_symbol
                FROM user_stock_symbol_mapping usm
                JOIN stock_master_mapping smm ON smm.isin = usm.isin
                WHERE usm.user_id = :uid AND smm.canonical_symbol IS NOT NULL AND smm.canonical_symbol != ''
                ORDER BY smm.canonical_symbol
            """),
            {"uid": user_id},
        ).fetchall()
        return [r[0] for r in rows if r[0]]
    finally:
        db.close()


def build_mapping_verification_table(b_df: pd.DataFrame, g_df: pd.DataFrame, manual_mappings: dict) -> pd.DataFrame:
    """
    Shows every distinct raw name from Bank+AIS for this run, how it resolved,
    and allows overriding. Distinct by (Source, Raw Name) with unresolved entries
    sorted to the very top.
    """
    rows = []
    seen = set()
    for src_name, df in [("Bank", b_df), ("AIS", g_df)]:
        if df is None or df.empty:
            continue
        for _, r in df.iterrows():
            raw = str(r["company"]).strip()
            key = (src_name, raw)
            if key in seen:
                continue
            seen.add(key)
            res_source = r.get("resolution_source", "unresolved")
            resolved_sym = r.get("normalized_company", "")
            is_unresolved = (res_source == "unresolved") or (not resolved_sym)
            rows.append({
                "Source": src_name,
                "Raw Name": raw,
                "Resolved Symbol": "" if is_unresolved else resolved_sym,
                "Resolution": "unresolved" if is_unresolved else res_source,
                "Manually Mapped": raw in manual_mappings,
                "_sort_priority": 0 if is_unresolved else 1,
            })
    if not rows:
        return pd.DataFrame(columns=["Source", "Raw Name", "Resolved Symbol", "Resolution", "Manually Mapped"])
    df_out = pd.DataFrame(rows)
    df_out = df_out.sort_values(by=["_sort_priority", "Raw Name"]).drop(columns=["_sort_priority"]).reset_index(drop=True)
    return df_out


def reconcile_dividends(user_id: int, fy_start: str, fy_end: str, b_df: pd.DataFrame, g_df: pd.DataFrame,
                        manual_mappings: dict, tds_rate: float, tds_threshold: float, use_custom_dates: bool = False):

    if use_custom_dates and not b_df.empty:
        fs = pd.to_datetime(fy_start)
        fe = pd.to_datetime(fy_end)
        b_df = b_df[(b_df['txn_date'] >= fs) & (b_df['txn_date'] <= fe)].copy()

    # Guard: resolve_identifiers requires a 'company' column; skip on bare empty DataFrames
    b_df = resolve_identifiers(b_df, manual_mappings) if not b_df.empty else b_df
    g_df = resolve_identifiers(g_df, manual_mappings) if not g_df.empty else g_df

    expected_dividends, expected_buybacks = compute_expected_dividends_and_buybacks(user_id, fy_start, fy_end)
    z_df = pd.DataFrame(expected_dividends)
    bb_df = pd.DataFrame(expected_buybacks)

    def combine_dates(dates):
        valid_dates = [d for d in dates if pd.notnull(d)]
        return ", ".join(sorted(set(valid_dates))) if valid_dates else ""

    def combine_amounts(amounts):
        valid = [f"{float(a):g}" for a in amounts if pd.notnull(a)]
        return ", ".join(valid) if valid else ""

    def combine_quantities(quantities):
        valid = [f"{float(q):g}" for q in quantities if pd.notnull(q)]
        if not valid: return ""
        unique_q = []
        for q in valid:
            if q not in unique_q: unique_q.append(q)
        return ", ".join(unique_q)

    if not z_df.empty:
        z_agg = z_df.groupby('normalized_company').agg(
            company=('company', 'first'), isin=('isin', 'first'),
            gross_amount=('expected_gross', 'sum'),
            gross_list=('expected_gross', combine_amounts),
            dps_list=('dps', combine_amounts),
            ex_date=('ex_date', combine_dates), quantity=('quantity', combine_quantities),
        ).reset_index()
        z_agg['expected_net'] = z_agg['gross_amount'].apply(lambda x: round(x * (1 - _expected_tds_rate(x, tds_rate, tds_threshold)), 2))
    else:
        z_agg = pd.DataFrame(columns=['normalized_company', 'company', 'isin', 'gross_amount', 'gross_list', 'expected_net', 'ex_date', 'quantity', 'dps_list'])

    if not bb_df.empty:
        bb_agg = bb_df.groupby('normalized_company').agg(
            sell_value=('expected_gross', 'sum'),
            buyback_qty=('quantity', 'sum'),
            match_type=('match_type', lambda x: "ACTUAL" if "ACTUAL" in set(x) else "ESTIMATED"),
        ).reset_index()
    else:
        bb_agg = pd.DataFrame(columns=['normalized_company', 'sell_value', 'buyback_qty', 'match_type'])

    if not b_df.empty:
        b_agg = b_df.groupby('normalized_company').agg(
            company=('company', 'first'), net_amount=('net_amount', 'sum'),
            net_list=('net_amount', combine_amounts),
            raw_description=('raw_description', lambda x: " | ".join(x.astype(str))),
            row_count=('raw_description', 'count'),
            # NEW: carry the transaction date(s) through so the UI can show it
            bank_date=('txn_date', lambda x: ", ".join(sorted(set(
                d.strftime("%Y-%m-%d") for d in x if pd.notnull(d)
            )))),
        ).reset_index()
        # NEW: flag companies where more than one distinct bank row got merged -
        # this is exactly the bug that produced the wrong BSE total
        suspicious = b_agg[b_agg['row_count'] > 1]
        if not suspicious.empty:
            print(f"[BankAgg] WARNING: {len(suspicious)} compan(ies) merged multiple bank rows - verify these:")
            print(suspicious[['normalized_company', 'row_count', 'net_amount', 'raw_description']].to_string())
    else:
        b_agg = pd.DataFrame(columns=['normalized_company', 'company', 'net_amount', 'net_list', 'raw_description', 'row_count', 'bank_date'])

    if not g_df.empty:
        g_agg = g_df.groupby('normalized_company').agg(
            company=('company', 'first'), gross_amount_raw=('gross_amount', 'sum'),
            raw_description=('raw_description', lambda x: " | ".join(x.astype(str))),
        ).reset_index()
    else:
        g_agg = pd.DataFrame(columns=['normalized_company', 'company', 'gross_amount_raw', 'raw_description'])

    merged = pd.merge(z_agg, b_agg, how='outer', on='normalized_company')
    merged = pd.merge(merged, g_agg, how='outer', on='normalized_company')
    merged = pd.merge(merged, bb_agg, how='outer', on='normalized_company')

    matched_all, matched_bank_only, matched_gov_only, matched_none_z = [], [], [], []
    bank_gov_no_broker = []   # NEW: money in Bank+AIS but broker has no CA record
    unmatched_bank_list, unmatched_gov_list = [], []

    all_companies = set(z_agg['normalized_company']).union(b_agg['normalized_company']).union(g_agg['normalized_company'])
    total_corp_gross = 0

    for comp in all_companies:
        z_row = z_agg[z_agg['normalized_company'] == comp]
        b_row = b_agg[b_agg['normalized_company'] == comp]
        g_row = g_agg[g_agg['normalized_company'] == comp]
        bb_row = bb_agg[bb_agg['normalized_company'] == comp]

        has_z, has_b, has_g = not z_row.empty, not b_row.empty, not g_row.empty

        bb_amount = float(bb_row['sell_value'].iloc[0]) if not bb_row.empty else 0.0
        bb_match_type = str(bb_row['match_type'].iloc[0]) if not bb_row.empty else ""

        z_gross = float(z_row['gross_amount'].iloc[0]) if has_z else 0.0
        z_net = float(z_row['expected_net'].iloc[0]) if has_z else 0.0
        z_dates = z_row['ex_date'].iloc[0] if has_z else ""
        isin = str(z_row['isin'].iloc[0]) if has_z else ""
        qty = str(z_row['quantity'].iloc[0]) if has_z else None
        c_gross = z_gross
        total_corp_gross += c_gross
        c_dps_list = str(z_row['dps_list'].iloc[0]) if has_z else ""

        if has_z: display_comp = z_row['company'].iloc[0]
        elif has_b: display_comp = b_row['company'].iloc[0]
        else: display_comp = g_row['company'].iloc[0]

        b_net = float(b_row['net_amount'].iloc[0]) if has_b else 0.0
        b_desc = str(b_row['raw_description'].iloc[0]) if has_b else ""
        b_date = str(b_row['bank_date'].iloc[0]) if has_b and 'bank_date' in b_row.columns else ""
        b_row_count = int(b_row['row_count'].iloc[0]) if has_b and 'row_count' in b_row.columns else 1

        # ── AIS dividend-only isolation: subtract expected buyback proceeds ──
        g_gross_raw = float(g_row['gross_amount_raw'].iloc[0]) if has_g else 0.0
        g_gross = max(0.0, g_gross_raw - bb_amount)
        g_net = round(g_gross * (1 - _expected_tds_rate(g_gross, tds_rate, tds_threshold)), 2)
        g_desc = str(g_row['raw_description'].iloc[0]) if has_g else ""

        gross_match = abs(z_gross - g_gross) <= AMOUNT_TOLERANCE if (has_g and has_z) else False
        net_match = abs(z_net - b_net) <= AMOUNT_TOLERANCE if (has_b and has_z) else False

        def _format_with_breakdown(total, lst_str):
            if not lst_str or ',' not in str(lst_str):
                return total
            return f"{total:.2f} ({lst_str})"

        formatted_expected_gross = _format_with_breakdown(z_gross, z_row['gross_list'].iloc[0]) if has_z else None
        formatted_bank_net = _format_with_breakdown(b_net, b_row['net_list'].iloc[0]) if has_b else None

        record = {
            'Company': display_comp, 'ISIN': isin, 'Ex-Dates': z_dates,
            'Quantity': qty if has_z else None,
            'Expected Dividend Gross': formatted_expected_gross,
            'Expected Dividend Net': z_net if has_z else None,
            'AIS Gross (Raw)': g_gross_raw if has_g else None,
            'Buyback Deducted': bb_amount if bb_amount > 0 else None,
            'Buyback Source': bb_match_type or None,
            'AIS Gross (Dividend-only)': g_gross if has_g else None,
            'Bank Net': formatted_bank_net,
            'Bank Date': b_date if has_b else None,          # NEW
            'Bank Row Count': b_row_count if has_b else None, # NEW — >1 means merged rows, go verify
            'AIS Net (Dividend-only)': g_net if has_g else None,
            'Corp Action DPS': c_dps_list,
            'Bank Narration': b_desc, 'AIS Narration': g_desc,
            'Mismatch Flag': False,
        }

        if has_z:
            if has_b and has_g:
                if gross_match and net_match:
                    record['Status'] = '✅ Perfect Match'
                else:
                    record['Status'] = '⚠️ Mismatch'
                    record['Mismatch Flag'] = True
                matched_all.append(record)
            elif has_b and not has_g:
                record['Status'] = '✅ Broker+Bank | ❌ AIS Missing' if net_match else '⚠️ Broker+Bank Mismatch'
                record['Mismatch Flag'] = not net_match
                matched_bank_only.append(record)
            elif not has_b and has_g:
                record['Status'] = '✅ Broker+AIS | ❌ Bank Missing' if gross_match else '⚠️ Broker+AIS Mismatch'
                record['Mismatch Flag'] = not gross_match
                matched_gov_only.append(record)
            else:
                record['Status'] = '❌ Matched Nowhere (Broker expects, nothing arrived)'
                matched_none_z.append(record)
        else:
            if has_b and has_g:
                # CHANGED: use the SAME key names as matched_all/matched_gov_only/etc.
                # so concat() lines these rows up under the correct UI columns
                # instead of leaving 'AIS Gross (Raw)' etc. blank.
                bank_gov_no_broker.append({
                    'Company': display_comp,
                    'ISIN': isin,
                    'Bank Net': formatted_bank_net,
                    'Bank Date': b_date if has_b else None,
                    'AIS Gross (Raw)': g_gross_raw,
                    'Buyback Deducted': bb_amount if bb_amount > 0 else None,
                    'AIS Gross (Dividend-only)': g_gross,
                    'AIS Net (Dividend-only)': g_net,
                    'Bank Narration': b_desc,
                    'AIS Narration': g_desc,
                    'Bank Row Count': b_row_count if has_b else None,
                    'Note': 'No matching corporate action found in broker records — CA may be missing/unseeded.',
                })
            elif has_b:
                unmatched_bank_list.append({
                    'company': display_comp, 'raw_description': b_desc,
                    'net_amount': formatted_bank_net, 'txn_date': b_date,
                    'row_count': b_row_count,
                })
            elif has_g:
                # CHANGED: include the already-computed dividend-only/net/buyback figures
                # instead of dropping them — they exist, just weren't carried over.
                unmatched_gov_list.append({
                    'company': display_comp,
                    'raw_description': g_desc,
                    'gross_amount': g_gross_raw,
                    'gross_dividend_only': g_gross,
                    'net_dividend_only': g_net,
                    'buyback_deducted': bb_amount if bb_amount > 0 else None,
                })

    mismatch_count = sum(1 for r in matched_all if r.get('Mismatch Flag'))

    buyback_details = []
    if not bb_df.empty:
        bb_df = bb_df.copy()
        # NEW: show the EFFECTIVE price (value/qty) actually used in the calc,
        # not the announced buyback_price field which is 0 when unparsed/missing
        bb_df['effective_price'] = bb_df.apply(
            lambda r: round(r['expected_gross'] / r['quantity'], 2) if r['quantity'] else 0.0,
            axis=1
        )
        buyback_details = bb_df[[
            'ca_id', 'normalized_company', 'company', 'isin', 'ex_date', 'quantity',
            'buyback_price', 'effective_price', 'expected_gross', 'match_type',
            'actual_tendered_qty', 'actual_tendered_price'
        ]].rename(columns={
            'ca_id': 'CA ID', 'normalized_company': 'Symbol', 'company': 'Company', 'ex_date': 'Date',
            'quantity': 'Qty', 'buyback_price': 'Announced Price/Share',
            'effective_price': 'Effective Price/Share (used)',
            'expected_gross': 'Value', 'match_type': 'Match Type',
            'actual_tendered_qty': 'Tendered Qty (Actual)',
            'actual_tendered_price': 'Effective Price (Actual)'
        }).to_dict(orient='records')

    def df_to_dict(df):
        if isinstance(df, pd.DataFrame):
            df = df.fillna('')
            return df.to_dict(orient='records')
        return df

    db = SessionLocal()
    try:
        rows = db.execute(
            text("SELECT DISTINCT symbol FROM transactions WHERE user_id = :uid UNION SELECT DISTINCT symbol FROM corporate_actions WHERE user_id = :uid UNION SELECT DISTINCT symbol FROM holdings WHERE user_id = :uid"),
            {"uid": user_id}
        ).fetchall()
        broker_symbols = [r[0] for r in rows if r[0]]
    finally:
        db.close()

    canonical_symbols = get_broker_canonical_symbols(user_id)
    final_active_symbols = sorted(set(list(all_companies) + broker_symbols + canonical_symbols))
    mapping_table = build_mapping_verification_table(b_df, g_df, manual_mappings)

    date_wise_bank = []
    ais_vs_broker_totals = []
    
    AMOUNT_TOLERANCE_LOCAL = 2.0
    # Date-wise matching logic for Broker vs Bank
    matched_bank_indices = set()
    for ex in expected_dividends:
        comp = ex['normalized_company']
        ex_d = pd.to_datetime(ex['ex_date'])
        bank_net = 0.0
        bank_date = ""
        if not b_df.empty:
            # Widen the window to cover typical Indian dividend settlement (up to 45 days after ex-date)
            matched = b_df[(b_df['normalized_company'] == comp) & ((b_df['txn_date'] - ex_d).dt.days.between(-5, 45))]
            if not matched.empty:
                bank_net = matched['net_amount'].sum()
                bank_date = ", ".join(sorted(set(d.strftime("%Y-%m-%d") for d in matched['txn_date'] if pd.notnull(d))))
                matched_bank_indices.update(matched.index)
        
        exp_net = round(ex['expected_gross'] * (1 - _expected_tds_rate(ex['expected_gross'], tds_rate, tds_threshold)), 2)
        
        mismatch = abs(exp_net - bank_net) > AMOUNT_TOLERANCE_LOCAL if exp_net > 0 else False
        if bank_net == 0:
            status = '❌ Missing'
        elif mismatch:
            status = '⚠️ Mismatch'
        else:
            status = '✅ Matched'
            
        date_wise_bank.append({
            'Company': ex['company'],
            'Ex-Date': ex['ex_date'],
            'Broker Expected Amount': exp_net,
            'Bank Matching Date': bank_date,
            'Bank Received Amount': bank_net,
            'Status': status,
            'Mismatch Flag': mismatch or (bank_net == 0)
        })
        
    # Append unmatched bank rows so they are visible
    if not b_df.empty:
        unmatched_b_df = b_df.drop(index=list(matched_bank_indices))
        for _, r in unmatched_b_df.iterrows():
            date_wise_bank.append({
                'Company': r['company'],
                'Ex-Date': "",
                'Broker Expected Amount': 0.0,
                'Bank Matching Date': r['txn_date'].strftime("%Y-%m-%d") if pd.notnull(r['txn_date']) else "",
                'Bank Received Amount': r['net_amount'],
                'Status': '🆕 Unmatched Bank',
                'Mismatch Flag': True
            })

    # AIS by company totals
    all_comps_custom = set(z_df['normalized_company'] if not z_df.empty else []).union(g_df['normalized_company'] if not g_df.empty else [])
    for comp in all_comps_custom:
        comp_display = ""
        exp_gross = 0.0
        if not z_df.empty:
            z_match = z_df[z_df['normalized_company'] == comp]
            if not z_match.empty:
                exp_gross = z_match['expected_gross'].sum()
                comp_display = z_match['company'].iloc[0]
        
        ais_gross_raw = 0.0
        if not g_df.empty:
            g_match = g_df[g_df['normalized_company'] == comp]
            if not g_match.empty:
                ais_gross_raw = g_match['gross_amount'].sum()
                if not comp_display:
                    comp_display = g_match['company'].iloc[0]
                    
        bb_amt = 0.0
        if not bb_df.empty:
            bb_match = bb_df[bb_df['normalized_company'] == comp]
            if not bb_match.empty:
                bb_amt = bb_match['expected_gross'].sum()
                
        ais_gross = max(0.0, ais_gross_raw - bb_amt)
        diff = ais_gross - exp_gross
        
        ais_vs_broker_totals.append({
            'Company': comp_display if comp_display else comp,
            'Broker Expected Total': exp_gross,
            'AIS Reported Total': ais_gross_raw,
            'AIS Deducted Buyback': bb_amt if bb_amt > 0 else None,
            'Net Difference': diff,
        })

    return {
        'matched_all': df_to_dict(pd.DataFrame(matched_all)),
        'matched_bank_only': df_to_dict(pd.DataFrame(matched_bank_only)),
        'matched_gov_only': df_to_dict(pd.DataFrame(matched_gov_only)),
        'matched_none_z': df_to_dict(pd.DataFrame(matched_none_z)),
        'bank_gov_no_broker': df_to_dict(pd.DataFrame(bank_gov_no_broker)),
        'unmatched_bank': df_to_dict(pd.DataFrame(unmatched_bank_list)),
        'unmatched_gov': df_to_dict(pd.DataFrame(unmatched_gov_list)),
        'mapping_table': df_to_dict(mapping_table),
        'total_expected_gross': total_corp_gross,
        'total_expected_net': float(z_agg['expected_net'].sum()) if not z_agg.empty else 0.0,
        'total_bank_net': float(b_df['net_amount'].sum()) if not b_df.empty else 0.0,
        'total_gov_gross_raw': float(g_df['gross_amount'].sum()) if not g_df.empty else 0.0,
        'total_buyback_deducted': float(bb_agg['sell_value'].sum()) if not bb_agg.empty else 0.0,
        'mismatch_count': mismatch_count,
        'active_symbols': final_active_symbols,
        'canonical_symbols': canonical_symbols,
        'buyback_details': buyback_details,
        'date_wise_bank': df_to_dict(pd.DataFrame(date_wise_bank)),
        'ais_vs_broker_totals': df_to_dict(pd.DataFrame(ais_vs_broker_totals)),
    }