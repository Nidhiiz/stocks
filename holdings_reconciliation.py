"""
Holdings Reconciliation Service
================================
Compares broker-provided holdings with transaction-derived holdings.
Detects mismatches and provides correction suggestions.

Key functions:
  - compare_holdings() — find matched, extra, and missing holdings
  - apply_corrections() — insert synthetic transactions/corporate actions
"""
from sqlalchemy import text
from backend.database import SessionLocal
import pandas as pd
import logging
from datetime import datetime
from backend.services.symbol_resolver import get_canonical
from backend.services.holdings_engine import get_ca_aware_holdings
logger = logging.getLogger(__name__)


import re
from difflib import SequenceMatcher

def _text_similarity(s1: str, s2: str) -> float:
    raw1 = str(s1 or "").strip().upper()
    raw2 = str(s2 or "").strip().upper()
    clean1 = "".join(ch for ch in raw1 if ch.isalnum())
    clean2 = "".join(ch for ch in raw2 if ch.isalnum())
    if not clean1 or not clean2:
        return 0.0
    if clean1 == clean2:
        return 1.0
    if clean1 in clean2 or clean2 in clean1:
        return 0.85

    stop_words = {"AND", "THE", "OF", "FOR", "LIMITED", "LTD", "CO", "CORP", "INDIA"}
    words1 = [w for w in re.split(r"[\s\-\.]+", raw1) if w and w not in stop_words]
    words2 = [w for w in re.split(r"[\s\-\.]+", raw2) if w and w not in stop_words]

    initials1 = "".join(w[0] for w in words1 if w[0].isalnum())
    initials2 = "".join(w[0] for w in words2 if w[0].isalnum())

    if (clean1 and initials2 and clean1 == initials2) or (clean2 and initials1 and clean2 == initials1):
        return 0.90
    if (clean1 and initials2 and clean1 in initials2) or (clean2 and initials1 and clean2 in initials1):
        return 0.80

    return SequenceMatcher(None, clean1, clean2).ratio()


def _resolve_key(user_id: int, symbol: str, isin: str, db) -> str:
    from backend.services.holdings_engine import _isin_or_sym_key
    from sqlalchemy import text

    # 1. Direct valid ISIN has highest priority
    if isin and str(isin).strip().upper().startswith("IN") and len(str(isin).strip()) == 12:
        return str(isin).strip().upper()

    # 2. Check user mappings first
    if symbol:
        row = db.execute(
            text("SELECT isin FROM user_stock_symbol_mapping WHERE user_id = :uid AND symbol = :sym"),
            {"uid": user_id, "sym": symbol}
        ).first()
        if row and row.isin:
            return row.isin

    # 3. Check symbol normalisation table
    if symbol:
        row_norm = db.execute(
            text("SELECT canonical_symbol FROM symbol_normalisation WHERE raw_symbol = :sym"),
            {"sym": symbol}
        ).first()
        if row_norm and row_norm.canonical_symbol:
            csym = row_norm.canonical_symbol
            row_isin = db.execute(
                text("SELECT isin FROM stock_master_mapping WHERE canonical_symbol = :csym LIMIT 1"),
                {"csym": csym}
            ).first()
            if row_isin and row_isin.isin:
                return row_isin.isin
            # Check scrip_master_cache
            row_sm = db.execute(
                text("SELECT isin FROM scrip_master_cache WHERE (symbol_root = :csym OR name = :csym) AND isin IS NOT NULL AND isin != '' LIMIT 1"),
                {"csym": csym}
            ).first()
            if row_sm and row_sm.isin:
                return row_sm.isin

    return _isin_or_sym_key(symbol, isin)

def compare_holdings(user_id: int, broker_holdings: list[dict], as_of_date: str | None = None) -> dict:
    """
    Compare broker holdings with transaction-derived holdings.

    Args:
        user_id: Portfolio user ID
        broker_holdings: List of dicts from parsed holding file:
            [{"symbol", "isin", "quantity", "avg_cost", "market_price", "market_value"}, ...]
        as_of_date: Optional statement cutoff date (YYYY-MM-DD). If omitted, extracted from broker_holdings.

    Returns:
        {
            "matched": [
                {"symbol", "isin", "key", "broker_qty", "your_qty", "difference", "status"}
            ],
            "extra": [
                {"symbol", "isin", "key", "broker_qty", "your_qty", "difference", "avg_cost"}
            ],
            "missing": [
                {"symbol", "isin", "key", "broker_qty", "your_qty", "difference"}
            ],
            "comparison_date": "YYYY-MM-DD",
        }
    """
    if not as_of_date and broker_holdings:
        as_of_date = next((bh.get("as_of_date") for bh in broker_holdings if bh.get("as_of_date")), None)

    db = SessionLocal()
    try:
        txn_count = db.execute(
            text("SELECT COUNT(*) FROM transactions WHERE user_id = :uid"),
            {"uid": user_id}
        ).scalar() or 0

        min_txn_date = None
        max_txn_date = None
        if txn_count > 0:
            row_dates = db.execute(
                text("SELECT MIN(trade_date), MAX(trade_date) FROM transactions WHERE user_id = :uid"),
                {"uid": user_id}
            ).fetchone()
            if row_dates:
                min_txn_date = row_dates[0]
                max_txn_date = row_dates[1]

        date_check = {
            "status": "ALIGNED",
            "holding_date": as_of_date,
            "earliest_txn_date": str(min_txn_date) if min_txn_date else None,
            "latest_txn_date": str(max_txn_date) if max_txn_date else None,
            "txn_count": txn_count,
            "gap_days": 0,
            "message": "",
        }

        if txn_count == 0:
            date_check["status"] = "NO_TRANSACTIONS"
            date_check["message"] = "No transactions found in database for this user. Please upload trade files first."
        elif as_of_date and min_txn_date and str(as_of_date) < str(min_txn_date):
            date_check["status"] = "HISTORICAL_BEFORE_TRADES"
            date_check["message"] = (
                f"Holdings statement is dated {as_of_date}, but your earliest recorded trade is {min_txn_date}. "
                f"The extra items below represent opening holdings or IPO allotments acquired prior to your trade history."
            )
        elif as_of_date and max_txn_date and str(max_txn_date) < str(as_of_date):
            try:
                from datetime import datetime as _dt
                d_hold = _dt.strptime(str(as_of_date)[:10], "%Y-%m-%d")
                d_txn = _dt.strptime(str(max_txn_date)[:10], "%Y-%m-%d")
                gap_days = (d_hold - d_txn).days
                if gap_days > 0:
                    date_check["status"] = "DATE_GAP"
                    date_check["gap_days"] = gap_days
                    date_check["message"] = (
                        f"Holdings statement is dated {as_of_date}, but latest recorded trade is {max_txn_date} "
                        f"({gap_days} days difference)."
                    )
            except Exception:
                pass

        # Load CA-aware transaction-derived holdings up to as_of_date
        ca_df = get_ca_aware_holdings(user_id, as_of_date=as_of_date)

        txn_dict = {}
        if not ca_df.empty:
            for _, row in ca_df.iterrows():
                qty = float(row.get("quantity", 0))
                if qty > 0:
                    symbol = row["symbol"]
                    isin = row.get("isin", "")
                    key = _resolve_key(user_id, symbol, isin, db)
                    txn_dict[key] = {
                        "symbol": symbol,
                        "isin": isin,
                        "quantity": qty,
                        "avg_cost": float(row.get("avg_buy_price", 0)),
                        "total_invested": float(row.get("total_invested", 0)),
                    }

        # Build broker holdings dict with same keys
        broker_dict = {}
        for bh in broker_holdings:
            key = _resolve_key(user_id, bh["symbol"], bh.get("isin", ""), db)
            if key in broker_dict:
                # 🚨 CRITICAL: Sum quantities if the same key appears (e.g., Pledge + Beneficiary)
                broker_dict[key]["quantity"] += float(bh["quantity"])
                # Optional: Recalculate avg cost if needed (simple average here, or keep existing)
                existing_avg = broker_dict[key]["avg_cost"]
                new_avg = float(bh.get("avg_cost", 0))
                broker_dict[key]["avg_cost"] = (existing_avg + new_avg) / 2
            else:
                broker_dict[key] = {
                    "symbol": bh["symbol"],
                    "isin": bh.get("isin", ""),
                    "quantity": float(bh["quantity"]),
                    "avg_cost": float(bh.get("avg_cost", 0)),
                    "market_price": float(bh.get("market_price", 0)),
                    "market_value": float(bh.get("market_value", 0)),
                }

        # Compare
        matched = []
        quantity_mismatches = []
        candidate_missing = []
        qty_tolerance = 2.0  # Allow ±2 shares for fractional matches

        # 1. First pass: Match by key (ISIN or canonical symbol)
        for key, txn_data in txn_dict.items():
            if key in broker_dict:
                broker_data = broker_dict[key]
                qty_diff = abs(txn_data["quantity"] - broker_data["quantity"])
                if qty_diff <= qty_tolerance:
                    matched.append({
                        "symbol": txn_data["symbol"],
                        "isin": txn_data["isin"],
                        "key": key,
                        "broker_qty": broker_data["quantity"],
                        "your_qty": txn_data["quantity"],
                        "difference": 0,
                        "status": "MATCHED",
                    })
                else:
                    # Quantity mismatch on an existing, recognized stock
                    quantity_mismatches.append({
                        "symbol": txn_data["symbol"],
                        "broker_symbol": broker_data["symbol"],
                        "isin": txn_data["isin"] or broker_data.get("isin", ""),
                        "key": key,
                        "broker_qty": broker_data["quantity"],
                        "your_qty": txn_data["quantity"],
                        "difference": broker_data["quantity"] - txn_data["quantity"],
                        "avg_cost": broker_data["avg_cost"],
                        "market_price": broker_data["market_price"],
                        "status": "QTY_MISMATCH",
                    })
            else:
                candidate_missing.append(txn_data)

        candidate_extra = []
        for key, broker_data in broker_dict.items():
            if key not in txn_dict:
                candidate_extra.append(broker_data)

        # 2. Second pass: Detect Mirror Alias pairs between candidate_extra and candidate_missing
        alias_mismatches = []
        matched_extra_indices = set()
        matched_missing_indices = set()

        for e_idx, e_item in enumerate(candidate_extra):
            e_sym = (e_item.get("symbol") or "").strip().upper()
            e_isin = (e_item.get("isin") or "").strip().upper()
            e_qty = float(e_item.get("quantity", 0))

            best_m_idx = None
            best_score = 0.0

            for m_idx, m_item in enumerate(candidate_missing):
                if m_idx in matched_missing_indices:
                    continue
                m_sym = (m_item.get("symbol") or "").strip().upper()
                m_isin = (m_item.get("isin") or "").strip().upper()
                m_qty = float(m_item.get("quantity", 0))

                # Check A: Exact ISIN match (both non-empty and start with 'IN')
                if e_isin and m_isin and e_isin == m_isin and e_isin.startswith("IN"):
                    best_m_idx = m_idx
                    best_score = 1.0
                    break

                # Check B: Resolving one symbol's ISIN matches the other's ISIN
                if e_isin and e_isin.startswith("IN"):
                    from backend.services.holdings_engine import _resolve_isin
                    m_res_isin = _resolve_isin(m_sym, m_isin)
                    if m_res_isin == e_isin:
                        best_m_idx = m_idx
                        best_score = 1.0
                        break
                if m_isin and m_isin.startswith("IN"):
                    from backend.services.holdings_engine import _resolve_isin
                    e_res_isin = _resolve_isin(e_sym, e_isin)
                    if e_res_isin == m_isin:
                        best_m_idx = m_idx
                        best_score = 1.0
                        break

                # Check C: Canonical symbol match via symbol_normalisation or get_canonical
                e_canon = get_canonical(e_sym)
                m_canon = get_canonical(m_sym)
                if e_canon and m_canon and e_canon == m_canon:
                    best_m_idx = m_idx
                    best_score = 0.95
                    break

                # Check D: Quantity match within tolerance + Name/Abbreviation similarity
                qty_diff = abs(e_qty - m_qty)
                if qty_diff <= qty_tolerance or (e_qty > 0 and qty_diff / e_qty <= 0.05):
                    sim = _text_similarity(e_sym, m_sym)
                    if sim >= 0.60 and sim > best_score:
                        best_score = sim
                        best_m_idx = m_idx

            if best_m_idx is not None:
                m_item = candidate_missing[best_m_idx]
                matched_extra_indices.add(e_idx)
                matched_missing_indices.add(best_m_idx)

                pair_isin = e_item.get("isin") or m_item.get("isin") or ""
                pair_canon = get_canonical(e_item.get("symbol", "")) or get_canonical(m_item.get("symbol", "")) or e_item.get("symbol", "")

                alias_mismatches.append({
                    "broker_symbol": e_item.get("symbol"),
                    "broker_isin": e_item.get("isin", ""),
                    "broker_qty": float(e_item.get("quantity", 0)),
                    "avg_cost": float(e_item.get("avg_cost", 0)),
                    "market_price": float(e_item.get("market_price", 0)),
                    "your_symbol": m_item.get("symbol"),
                    "your_isin": m_item.get("isin", ""),
                    "your_qty": float(m_item.get("quantity", 0)),
                    "difference": float(e_item.get("quantity", 0)) - float(m_item.get("quantity", 0)),
                    "canonical_symbol": pair_canon,
                    "isin": pair_isin,
                })

        # Remaining items become true extra and missing
        extra = []
        for idx, item in enumerate(candidate_extra):
            if idx not in matched_extra_indices:
                extra.append({
                    "symbol": item["symbol"],
                    "isin": item["isin"],
                    "key": _resolve_key(user_id, item["symbol"], item.get("isin", ""), db),
                    "broker_qty": item["quantity"],
                    "your_qty": 0.0,
                    "difference": item["quantity"],
                    "avg_cost": item["avg_cost"],
                    "market_price": item["market_price"],
                    "source": "",
                })

        missing = []
        for idx, item in enumerate(candidate_missing):
            if idx not in matched_missing_indices:
                missing.append({
                    "symbol": item["symbol"],
                    "isin": item["isin"],
                    "key": _resolve_key(user_id, item["symbol"], item.get("isin", ""), db),
                    "broker_qty": 0.0,
                    "your_qty": item["quantity"],
                    "difference": item["quantity"],
                })

        # 3. Match true extra items against IPO master with strict chronological & history guardrails
        try:
            from backend.services.ipo_service import find_ipo_match
            for item in extra:
                sym_clean = (item.get("symbol") or "").strip().upper()
                isin_clean = (item.get("isin") or "").strip().upper()

                # Guard 1: Never suggest IPO if user already has transactions for this stock/ISIN
                has_prior_txns = db.execute(
                    text("""
                        SELECT 1 FROM transactions 
                        WHERE user_id = :uid 
                          AND (UPPER(symbol) = :sym OR (isin = :isin AND isin IS NOT NULL AND isin != ''))
                        LIMIT 1
                    """),
                    {"uid": user_id, "sym": sym_clean, "isin": isin_clean}
                ).first() is not None

                if has_prior_txns:
                    continue

                ipo_info = find_ipo_match(sym_clean, isin_clean, db)
                if not ipo_info:
                    continue

                listing_date_str = str(ipo_info.get("listing_date") or "")[:10]
                if not listing_date_str:
                    continue

                # Guard 2: Future listing date relative to statement cutoff
                if as_of_date and listing_date_str > str(as_of_date)[:10]:
                    continue

                # Guard 3: Historical vs Recent listing date feasibility
                is_feasible_ipo = False
                if min_txn_date and listing_date_str < str(min_txn_date)[:10]:
                    # Legitimate pre-tradebook opening holding
                    is_feasible_ipo = True
                    item["ipo_type_desc"] = "Opening Holding (Pre-Tradebook)"
                elif as_of_date:
                    try:
                        d_as_of = datetime.strptime(str(as_of_date)[:10], "%Y-%m-%d")
                        d_list = datetime.strptime(listing_date_str, "%Y-%m-%d")
                        days_since_listing = (d_as_of - d_list).days
                        # Only allow if listed recently (within 365 days of statement cutoff)
                        if 0 <= days_since_listing <= 365:
                            is_feasible_ipo = True
                            item["ipo_type_desc"] = "Recent IPO Allotment"
                    except Exception:
                        pass

                if is_feasible_ipo:
                    item["is_ipo"] = True
                    item["ipo_details"] = ipo_info
                    # Default suggested price to broker reported average cost if available
                    if float(item.get("avg_cost", 0)) > 0:
                        item["ipo_details"]["suggested_price"] = float(item["avg_cost"])
                    else:
                        item["ipo_details"]["suggested_price"] = float(ipo_info.get("issue_price", 0.0))

        except Exception as ie:
            logger.warning(f"Could not check IPO matches: {ie}")

        # Match extra and missing items against unresolved adverse F&O positions with strict 60-day guard
        try:
            from backend.services.adverse_position_service import check_unresolved_adverse_settlements
            unresolved_adv = check_unresolved_adverse_settlements(user_id, as_of_date=as_of_date, db=db)

            ref_date_str = str(as_of_date)[:10] if as_of_date else datetime.now().strftime("%Y-%m-%d")
            d_ref = datetime.strptime(ref_date_str, "%Y-%m-%d")

            for item in extra:
                item_sym = (item.get("symbol") or "").strip().upper()
                for adv in unresolved_adv:
                    if adv.get("trade_type") != "BUY":
                        continue
                    exp_str = str(adv.get("expiry_date", ""))[:10]
                    if not exp_str:
                        continue
                    try:
                        d_exp = datetime.strptime(exp_str, "%Y-%m-%d")
                        diff_days = (d_ref - d_exp).days
                        # Strict 60-day guard: Only link recent adverse F&O settlements (within 60 days of statement)
                        if diff_days < 0 or diff_days > 60:
                            continue
                    except Exception:
                        continue

                    adv_sym = (adv.get("symbol") or "").strip().upper()
                    if item_sym == adv_sym or item_sym in adv_sym or adv_sym in item_sym:
                        item["is_adverse_fno"] = True
                        item["adverse_fno_details"] = adv
                        break

            for item in missing:
                item_sym = (item.get("symbol") or "").strip().upper()
                for adv in unresolved_adv:
                    if adv.get("trade_type") != "SELL":
                        continue
                    exp_str = str(adv.get("expiry_date", ""))[:10]
                    if not exp_str:
                        continue
                    try:
                        d_exp = datetime.strptime(exp_str, "%Y-%m-%d")
                        diff_days = (d_ref - d_exp).days
                        # Strict 60-day guard: Only link recent adverse F&O settlements (within 60 days of statement)
                        if diff_days < 0 or diff_days > 60:
                            continue
                    except Exception:
                        continue

                    adv_sym = (adv.get("symbol") or "").strip().upper()
                    if item_sym == adv_sym or item_sym in adv_sym or adv_sym in item_sym:
                        item["is_adverse_fno"] = True
                        item["adverse_fno_details"] = adv
                        break
        except Exception as ae:
            logger.warning(f"Could not check adverse F&O matches: {ae}")

        return {
            "matched": matched,
            "alias_mismatches": alias_mismatches,
            "quantity_mismatches": quantity_mismatches,
            "extra": extra,
            "missing": missing,
            "comparison_date": as_of_date or datetime.now().strftime("%Y-%m-%d"),
            "date_check": date_check,
            "summary": {
                "total_matched": len(matched),
                "total_aliases": len(alias_mismatches),
                "total_qty_mismatches": len(quantity_mismatches),
                "total_extra": len(extra),
                "total_missing": len(missing),
            },
        }

    finally:
        db.close()


def apply_corrections(user_id: int, corrections: list[dict]) -> dict:
    """
    Apply user-confirmed corrections to holdings.

    Args:
        user_id: Portfolio user ID
        corrections: List of dicts from UI:
            [
                {
                    "symbol": "TCS",
                    "isin": "INE467B01014",
                    "quantity": 10,
                    "source": "IPO|BONUS|SPLIT|MERGER|DEMERGER|TRANSFER|MANUAL_BUY|SELL|IGNORE",
                    "price": 2000 (optional, for IPO/MANUAL_BUY),
                },
                ...
            ]

    Returns:
        {
            "status": "success/error",
            "message": "...",
            "actions_taken": [
                {"symbol", "source", "qty", "action_type", "result"}
            ],
            "errors": [...]
        }
    """
    db = SessionLocal()
    actions = []
    errors = []
    today = datetime.now().strftime("%Y-%m-%d")

    try:
        for corr in corrections:
            symbol = corr.get("symbol", "").strip().upper()
            isin = corr.get("isin", "").strip().upper()
            qty = float(corr.get("quantity", 0))
            source = corr.get("source", "").strip().upper()
            price = float(corr.get("price", 0))
            note = corr.get("note", "").strip()
            note_suffix = f" - Note: {note}" if note else ""

            if qty <= 0 or not symbol or not source:
                errors.append(f"Invalid correction for {symbol}: qty={qty}, source={source}")
                continue

            canonical_sym = symbol
            if isin:
                row_c = db.execute(
                    text("SELECT canonical_symbol FROM stock_master_mapping WHERE isin = :isin LIMIT 1"),
                    {"isin": isin}
                ).first()
                if row_c and row_c[0]:
                    canonical_sym = str(row_c[0]).strip().upper()
            if canonical_sym == symbol:
                for suf in ("6", "-BL", "-Z", "-BE", "-SM", "-ST"):
                    if canonical_sym.endswith(suf):
                        canonical_sym = canonical_sym[:-len(suf)]
                        break
            if symbol != canonical_sym:
                save_symbol_mapping(user_id, corr.get("broker") or "Zerodha", symbol, canonical_sym, isin=isin)

            try:
                if source in ("LINK_ALIAS", "MAP_SYMBOL"):
                    broker_name = corr.get("broker") or "Manual"
                    broker_sym = (corr.get("broker_symbol") or corr.get("symbol") or "").strip().upper()
                    canon_sym = (corr.get("canonical_symbol") or corr.get("your_symbol") or broker_sym).strip().upper()
                    corr_isin = (corr.get("isin") or "").strip().upper()
                    your_sym = (corr.get("your_symbol") or "").strip().upper()

                    if not corr_isin and your_sym:
                        row_is = db.execute(
                            text("SELECT isin FROM transactions WHERE user_id = :uid AND UPPER(symbol) = :ysym AND isin LIKE 'IN%' LIMIT 1"),
                            {"uid": user_id, "ysym": your_sym}
                        ).first()
                        if row_is and row_is.isin:
                            corr_isin = row_is.isin

                    save_symbol_mapping(user_id, broker_name, broker_sym, canon_sym, isin=corr_isin)

                    if your_sym and your_sym != canon_sym:
                        save_symbol_mapping(user_id, "Manual", your_sym, canon_sym, isin=corr_isin)

                    if corr_isin:
                        db.execute(
                            text("""
                                UPDATE transactions 
                                SET isin = :isin 
                                WHERE user_id = :uid 
                                  AND (UPPER(symbol) = :bsym OR UPPER(symbol) = :ysym)
                            """),
                            {"isin": corr_isin, "uid": user_id, "bsym": broker_sym, "ysym": your_sym}
                        )
                        db.commit()

                    actions.append({
                        "symbol": broker_sym,
                        "source": "LINK_ALIAS",
                        "qty": qty,
                        "action_type": "MAPPED_SYMBOL",
                        "result": "LINKED",
                    })

                elif source == "IPO":
                    # Insert a BUY transaction
                    if price <= 0:
                        price = 1000  # Default IPO price if not provided
                    db.execute(
                        text("""
                            INSERT INTO transactions
                            (user_id, symbol, company_name, exchange, isin, segment,
                             trade_date, quantity, price, trade_type,
                             brokerage, tax_charges, broker, source_file, remarks, trade_id)
                            VALUES (:uid, :sym, :comp, :exch, :isin, :seg,
                                    :tdate, :qty, :price, :tt,
                                    0, 0, 'Manual', :src, :rem, '')
                        """),
                        {
                            "uid": user_id,
                            "sym": canonical_sym,
                            "comp": canonical_sym,
                            "exch": "NSE",
                            "isin": isin,
                            "seg": "EQ",
                            "tdate": corr.get("date") or today,
                            "qty": qty,
                            "price": price,
                            "tt": "BUY",
                            "src": "IPO_Reconciliation",
                            "rem": f"IPO allocation from reconciliation{note_suffix}",
                        },
                    )
                    db.commit()
                    actions.append({
                        "symbol": symbol,
                        "source": "IPO",
                        "qty": qty,
                        "action_type": "INSERT_TRANSACTION_BUY",
                        "result": "CREATED",
                    })

                elif source in ("ADVERSE_FNO", "ADVERSE_FNO_BUY", "ADVERSE_FNO_SELL"):
                    # Insert BUY or SELL transaction resulting from adverse F&O physical delivery
                    tt = "SELL" if source == "ADVERSE_FNO_SELL" or corr.get("trade_type") == "SELL" else "BUY"
                    trade_px = price if price > 0 else 100.0
                    adverse_rem = note or f"From Position Adverse (Physical Settlement - {symbol})"
                    db.execute(
                        text("""
                            INSERT INTO transactions
                            (user_id, symbol, company_name, exchange, isin, segment,
                             trade_date, quantity, price, trade_type,
                             brokerage, tax_charges, broker, source_file, remarks, trade_id)
                            VALUES (:uid, :sym, :comp, :exch, :isin, :seg,
                                    :tdate, :qty, :price, :tt,
                                    0, 0, 'Physical_Settlement', :src, :rem, '')
                        """),
                        {
                            "uid": user_id,
                            "sym": canonical_sym,
                            "comp": canonical_sym,
                            "exch": "NSE",
                            "isin": isin,
                            "seg": "EQ",
                            "tdate": corr.get("date") or today,
                            "qty": qty,
                            "price": trade_px,
                            "tt": tt,
                            "src": "Adverse_Physical_Settlement",
                            "rem": adverse_rem,
                        },
                    )
                    db.commit()
                    actions.append({
                        "symbol": symbol,
                        "source": source,
                        "qty": qty,
                        "action_type": f"INSERT_TRANSACTION_{tt}",
                        "result": "CREATED",
                    })

                elif source in ("BONUS", "SPLIT"):
                    # Insert corporate action
                    ratio = corr.get("ratio", "1:1")
                    db.execute(
                        text("""
                            INSERT INTO corporate_actions
                            (user_id, symbol, isin, company_name, action_type,
                             ex_date, action_details, source, notes)
                            VALUES (:uid, :sym, :isin, :comp, :type,
                                    :exdate, :details, :src, :notes)
                            ON DUPLICATE KEY UPDATE action_details = :details
                        """),
                        {
                            "uid": user_id,
                            "sym": symbol,
                            "isin": isin,
                            "comp": symbol,
                            "type": source,
                            "exdate": today,
                            "details": f'{{"ratio": "{ratio}"}}',
                            "src": "Reconciliation",
                            "notes": f"{source} detected from reconciliation{note_suffix}",
                        },
                    )
                    db.commit()
                    actions.append({
                        "symbol": symbol,
                        "source": source,
                        "qty": qty,
                        "action_type": "INSERT_CORPORATE_ACTION",
                        "result": "CREATED",
                    })

                elif source in ("TRANSFER", "TRANSFER_IN"):
                    # Insert TRANSFER_IN transaction
                    db.execute(
                        text("""
                            INSERT INTO transactions
                            (user_id, symbol, company_name, exchange, isin, segment,
                             trade_date, quantity, price, trade_type,
                             brokerage, tax_charges, broker, source_file, remarks, trade_id)
                            VALUES (:uid, :sym, :comp, :exch, :isin, :seg,
                                    :tdate, :qty, :price, :tt,
                                    0, 0, 'Manual', :src, :rem, '')
                        """),
                        {
                            "uid": user_id,
                            "sym": canonical_sym,
                            "comp": canonical_sym,
                            "exch": "NSE",
                            "isin": isin,
                            "seg": "EQ",
                            "tdate": corr.get("date") or today,
                            "qty": qty,
                            "price": 0.0,
                            "tt": "TRANSFER_IN",
                            "src": "Transfer_Reconciliation",
                            "rem": f"Transfer in detected from reconciliation{note_suffix}",
                        },
                    )
                    db.commit()
                    actions.append({
                        "symbol": symbol,
                        "source": "TRANSFER",
                        "qty": qty,
                        "action_type": "INSERT_TRANSFER_IN",
                        "result": "CREATED",
                    })

                elif source == "MANUAL_BUY":
                    # Insert a manual BUY transaction at broker's avg cost
                    if price <= 0:
                        price = 100  # Default if not provided
                    db.execute(
                        text("""
                            INSERT INTO transactions
                            (user_id, symbol, company_name, exchange, isin, segment,
                             trade_date, quantity, price, trade_type,
                             brokerage, tax_charges, broker, source_file, remarks, trade_id)
                            VALUES (:uid, :sym, :comp, :exch, :isin, :seg,
                                    :tdate, :qty, :price, :tt,
                                    0, 0, 'Manual', :src, :rem, '')
                        """),
                        {
                            "uid": user_id,
                            "sym": canonical_sym,
                            "comp": canonical_sym,
                            "exch": "NSE",
                            "isin": isin,
                            "seg": "EQ",
                            "tdate": corr.get("date") or today,
                            "qty": qty,
                            "price": price,
                            "tt": "BUY",
                            "src": "Manual_Reconciliation",
                            "rem": f"Manual buy from reconciliation{note_suffix}",
                        },
                    )
                    db.commit()
                    actions.append({
                        "symbol": symbol,
                        "source": "MANUAL_BUY",
                        "qty": qty,
                        "action_type": "INSERT_TRANSACTION_BUY",
                        "result": "CREATED",
                    })

                elif source == "SELL":
                    # User confirms they sold unrecorded — insert SELL transaction
                    if price <= 0:
                        price = 100  # Default sell price if not provided
                    db.execute(
                        text("""
                            INSERT INTO transactions
                            (user_id, symbol, company_name, exchange, isin, segment,
                             trade_date, quantity, price, trade_type,
                             brokerage, tax_charges, broker, source_file, remarks, trade_id)
                            VALUES (:uid, :sym, :comp, :exch, :isin, :seg,
                                    :tdate, :qty, :price, :tt,
                                    0, 0, 'Manual', :src, :rem, '')
                        """),
                        {
                            "uid": user_id,
                            "sym": canonical_sym,
                            "comp": canonical_sym,
                            "exch": "NSE",
                            "isin": isin,
                            "seg": "EQ",
                            "tdate": corr.get("date") or today,
                            "qty": qty,
                            "price": price,
                            "tt": "SELL",
                            "src": "Sell_Reconciliation",
                            "rem": f"Unrecorded sell from reconciliation{note_suffix}",
                        },
                    )
                    db.commit()
                    actions.append({
                        "symbol": symbol,
                        "source": "SELL",
                        "qty": qty,
                        "action_type": "INSERT_TRANSACTION_SELL",
                        "result": "CREATED",
                    })

                elif source in ("RIGHTS", "TRANSFER_OUT"):
                    # Rights Entitlements lapse/expire or Transfer Out. Removing them from holdings via a transfer out.
                    rem_text = f"Transfer out from reconciliation{note_suffix}" if source == "TRANSFER_OUT" else f"Rights Entitlement (-RE) removed from reconciliation{note_suffix}"
                    db.execute(
                        text("""
                            INSERT INTO transactions
                            (user_id, symbol, company_name, exchange, isin, segment,
                             trade_date, quantity, price, trade_type,
                             brokerage, tax_charges, broker, source_file, remarks, trade_id)
                            VALUES (:uid, :sym, :comp, :exch, :isin, :seg,
                                    :tdate, :qty, :price, :tt,
                                    0, 0, 'Manual', :src, :rem, '')
                        """),
                        {
                            "uid": user_id,
                            "sym": canonical_sym,
                            "comp": canonical_sym,
                            "exch": "NSE",
                            "isin": isin,
                            "seg": "EQ",
                            "tdate": corr.get("date") or today,
                            "qty": qty,
                            "price": 0.0,
                            "tt": "TRANSFER_OUT",
                            "src": "Transfer_Reconciliation",
                            "rem": rem_text,
                        },
                    )
                    db.commit()
                    actions.append({
                        "symbol": symbol,
                        "source": source,
                        "qty": qty,
                        "action_type": "INSERT_TRANSFER_OUT",
                        "result": "REMOVED",
                    })
                        
                elif source == "IGNORE":
                    # User ignores the discrepancy
                    actions.append({
                        "symbol": symbol,
                        "source": "IGNORE",
                        "qty": qty,
                        "action_type": "NO_ACTION",
                        "result": "IGNORED",
                    })

            except Exception as e:
                db.rollback()
                err_str = str(e)
                if "Duplicate entry" in err_str or "IntegrityError" in str(e.__class__.__name__):
                    actions.append({
                        "symbol": symbol,
                        "source": source,
                        "qty": qty,
                        "action_type": "SKIPPED",
                        "result": "ALREADY_EXISTS",
                    })
                else:
                    errors.append(f"Error processing {symbol} ({source}): {e}")
                    logger.error(f"Holdings reconciliation error: {e}", exc_info=True)

        # After all corrections, auto-populate Stock Master mapping and rebuild FIFO holdings/P&L
        if actions:
            try:
                from backend.services.stock_master_service import auto_populate
                auto_populate(user_id)
            except Exception as ape:
                logger.warning(f"[Reconciliation] auto_populate warning: {ape}")

            from backend.services.engine import recalculate_derived

            recalculate_derived(user_id, db)
            logger.info(
                f"[Reconciliation] User {user_id}: {len(actions)} actions applied, stock master populated, holdings rebuilt"
            )

        return {
            "status": "success" if not errors else "partial",
            "message": f"Applied {len(actions)} correction(s)" + (f"; {len(errors)} error(s)" if errors else ""),
            "actions_taken": actions,
            "errors": errors,
        }

    except Exception as e:
        db.rollback()
        logger.error(f"[Reconciliation] Fatal error for user {user_id}: {e}", exc_info=True)
        return {
            "status": "error",
            "message": f"Reconciliation failed: {e}",
            "actions_taken": actions,
            "errors": [str(e)],
        }
    finally:
        db.close()


def save_symbol_mapping(user_id: int, broker: str, broker_symbol: str, canonical_symbol: str, isin: str | None = None) -> dict:
    """
    Saves a mapping between a broker's custom symbol and our canonical ticker.
    Bidirectional & ISIN-aware: handles cases where broker_symbol is the canonical ticker
    and canonical_symbol is the raw tradebook name, or vice versa.
    """
    db = SessionLocal()
    try:
        s1 = str(broker_symbol or "").strip().upper()
        s2 = str(canonical_symbol or "").strip().upper()
        explicit_isin = str(isin or "").strip().upper()

        if not s1 or not s2:
            return {"status": "error", "message": "Both symbols must be provided."}

        # 1. Determine ISIN
        resolved_isin = ""
        if explicit_isin and explicit_isin.startswith("IN") and len(explicit_isin) == 12:
            resolved_isin = explicit_isin

        # Check s2 in stock_master_mapping
        if not resolved_isin:
            row = db.execute(
                text("SELECT isin FROM stock_master_mapping WHERE canonical_symbol = :sym LIMIT 1"),
                {"sym": s2}
            ).first()
            if row and row.isin:
                resolved_isin = row.isin

        # Check s1 in stock_master_mapping
        if not resolved_isin:
            row = db.execute(
                text("SELECT isin FROM stock_master_mapping WHERE canonical_symbol = :sym LIMIT 1"),
                {"sym": s1}
            ).first()
            if row and row.isin:
                resolved_isin = row.isin

        # Check scrip_master_cache for s2 or s1
        if not resolved_isin:
            row_sm = db.execute(
                text("SELECT isin FROM scrip_master_cache WHERE (symbol_root = :sym OR name = :sym) AND isin IS NOT NULL AND isin != '' LIMIT 1"),
                {"sym": s2}
            ).first()
            if row_sm and row_sm.isin:
                resolved_isin = row_sm.isin

        if not resolved_isin:
            row_sm = db.execute(
                text("SELECT isin FROM scrip_master_cache WHERE (symbol_root = :sym OR name = :sym) AND isin IS NOT NULL AND isin != '' LIMIT 1"),
                {"sym": s1}
            ).first()
            if row_sm and row_sm.isin:
                resolved_isin = row_sm.isin

        # Check nse_equity_master
        if not resolved_isin:
            try:
                row_nse = db.execute(
                    text("SELECT isin FROM nse_equity_master WHERE symbol = :sym AND isin IS NOT NULL AND isin != '' LIMIT 1"),
                    {"sym": s2}
                ).first()
                if row_nse and row_nse.isin:
                    resolved_isin = row_nse.isin
            except Exception:
                pass

        if not resolved_isin:
            try:
                row_nse = db.execute(
                    text("SELECT isin FROM nse_equity_master WHERE symbol = :sym AND isin IS NOT NULL AND isin != '' LIMIT 1"),
                    {"sym": s1}
                ).first()
                if row_nse and row_nse.isin:
                    resolved_isin = row_nse.isin
            except Exception:
                pass

        # Check fuzzy resolver from fivepaisa_holdings
        if not resolved_isin:
            try:
                from backend.parsers.fivepaisa_holdings import _resolve_isin_and_canonical
                r_isin, _ = _resolve_isin_and_canonical(s2)
                if not r_isin:
                    r_isin, _ = _resolve_isin_and_canonical(s1)
                if r_isin:
                    resolved_isin = r_isin
            except Exception:
                pass

        # Check transactions table for any existing ISIN associated with s1 or s2
        if not resolved_isin:
            row_tx = db.execute(
                text("SELECT isin FROM transactions WHERE (UPPER(symbol) = :s1 OR UPPER(symbol) = :s2) AND isin LIKE 'IN%' LIMIT 1"),
                {"s1": s1, "s2": s2}
            ).first()
            if row_tx and row_tx.isin:
                resolved_isin = row_tx.isin

        if not resolved_isin:
            return {
                "status": "error",
                "message": f"Could not find valid ISIN for either '{s1}' or '{s2}'. Please verify Stock Master."
            }

        # 2. Determine which symbol is canonical
        canon_sym = s2
        row_c1 = db.execute(text("SELECT 1 FROM stock_master_mapping WHERE canonical_symbol = :sym"), {"sym": s1}).first()
        row_c2 = db.execute(text("SELECT 1 FROM stock_master_mapping WHERE canonical_symbol = :sym"), {"sym": s2}).first()
        if row_c1 and not row_c2:
            canon_sym = s1
        elif row_c2:
            canon_sym = s2
        else:
            try:
                row_n1 = db.execute(text("SELECT 1 FROM nse_equity_master WHERE symbol = :sym"), {"sym": s1}).first()
                if row_n1:
                    canon_sym = s1
            except Exception:
                pass

        # 3. Ensure canonical symbol is in stock_master_mapping
        db.execute(
            text("""
                INSERT INTO stock_master_mapping (isin, canonical_symbol, standard_name)
                VALUES (:isin, :canon, :canon)
                ON DUPLICATE KEY UPDATE canonical_symbol = VALUES(canonical_symbol)
            """),
            {"isin": resolved_isin, "canon": canon_sym}
        )

        # 4. Populate global symbol_normalisation for both variations
        for sym_val in (s1, s2):
            db.execute(
                text("""
                    INSERT INTO symbol_normalisation (raw_symbol, canonical_symbol)
                    VALUES (:raw, :canon)
                    ON DUPLICATE KEY UPDATE canonical_symbol = :canon
                """),
                {"raw": sym_val, "canon": canon_sym}
            )

        # 5. Insert user_stock_symbol_mapping for both variations
        for sym_val in (s1, s2):
            db.execute(
                text("""
                    INSERT INTO user_stock_symbol_mapping (user_id, broker, symbol, isin)
                    VALUES (:uid, :broker, :sym, :isin)
                    ON DUPLICATE KEY UPDATE isin = :isin
                """),
                {"uid": user_id, "broker": broker, "sym": sym_val, "isin": resolved_isin}
            )

        # 6. Update existing transactions so their ISIN matches
        db.execute(
            text("""
                UPDATE transactions
                SET isin = :isin
                WHERE user_id = :uid
                  AND (UPPER(symbol) = :s1 OR UPPER(symbol) = :s2)
            """),
            {"isin": resolved_isin, "uid": user_id, "s1": s1, "s2": s2}
        )
        db.commit()

        # 7. Recalculate derived so user's holdings immediately reflect the mapping
        try:
            from backend.services.engine import recalculate_derived
            recalculate_derived(user_id, db)
        except Exception as re_err:
            logger.warning(f"recalculate_derived notice: {re_err}")

        return {"status": "success", "message": f"Successfully mapped '{s1}' ↔ '{canon_sym}' ({resolved_isin}). Please re-upload your file to refresh."}
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to save symbol mapping: {e}", exc_info=True)
        return {"status": "error", "message": f"Database error: {e}"}
    finally:
        db.close()
