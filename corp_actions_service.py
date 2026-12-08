import io, json, re, time, requests, logging
logger = logging.getLogger(__name__)
import urllib.parse
from datetime import datetime, date, timedelta
from sqlalchemy import text
from backend.database import SessionLocal
from backend.models import CorporateAction
from typing import Optional
from concurrent.futures import ThreadPoolExecutor, as_completed

# ---------- NSE fetch helpers (same as old corporate_actions.py) ----------
NSE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
}

def _nse_session():
    """Return a requests session with cookies set."""
    s = requests.Session()
    s.headers.update(NSE_HEADERS)
    try:
        s.get("https://www.nseindia.com/", timeout=10)
        time.sleep(1)
    except:
        pass
    return s

def _normalise_action_type(purpose: str) -> str:
    for pat, atype in [(re.compile(r'split|sub.?division', re.I), "SPLIT"),
                       (re.compile(r'bonus', re.I), "BONUS"),
                       (re.compile(r'dividend', re.I), "DIVIDEND"),
                       (re.compile(r'buy.?back', re.I), "BUYBACK"),
                       (re.compile(r'demerger|spin.?off', re.I), "DEMERGER"),
                       (re.compile(r'merger|amalgam', re.I), "MERGER"),
                       (re.compile(r'rights?(\s+issue|\s+\d+[:/]\d+|\b)', re.I), "RIGHTS"),
                       (re.compile(r'transfer', re.I), "TRANSFER"),
                       (re.compile(r'financial\s+results?|quarterly\s+results?|audited\s+results?|board\s+meeting|investor\s+meet|presentation|announcement|intimation|press\s+release|agm|egm', re.I), "ANNOUNCEMENT")]:
        if pat.search(purpose):
            return atype
    return "OTHER"

def _extract_details(purpose: str, action_type: str, face_value: str = "") -> dict:
    details = {"raw": purpose}
    if action_type == "SPLIT":
        m = re.search(r'from\s+rs\.?\s*([\d.]+).*?to\s+re?s?\.?\s*([\d.]+)', purpose, re.I)
        if m:
            details["old_fv"], details["new_fv"] = float(m.group(1)), float(m.group(2))
            if details["old_fv"] > 0 and details["new_fv"] > 0:
                ratio = details["old_fv"] / details["new_fv"]
                details["ratio"] = f"{int(ratio)}:1"
    elif action_type == "BONUS":
        m = re.search(r'(\d+)\s*[:/]\s*(\d+)', purpose)
        if m:
            details["ratio"] = f"{m.group(1)}:{m.group(2)}"
    elif action_type == "DIVIDEND":
        # Find all occurrences of dividend amounts in the string
        matches = re.findall(r'(?:rs\.?|re\.?|₹)\s*([\d.]+)\s*(?:/-)?\s*per\s*share', purpose, re.I)
        if matches:
            # Sum them all up (e.g., 30 + 30 = 60)
            total_dividend = sum(float(m) for m in matches)
            details["amount_per_share"] = total_dividend
    elif action_type == "BUYBACK":
        # NSE purpose text examples:
        #   "Buy Back of Equity Shares by Infosys Limited (Tender Route)... Rs.1800/- per equity share"
        #   "Buyback of shares at Rs. 850 per share"
        m = re.search(
            r'(?:Rs\.?|Re\.?|₹)\s*([\d,]+\.?\d*)\s*/?-?\s*(?:per\s*(?:equity\s*)?share)?',
            purpose, re.I
        )
        if m:
            try:
                details["buyback_price"] = float(m.group(1).replace(",", ""))
            except ValueError:
                pass
        # Some NSE buyback notices only state aggregate amount + total shares,
        # not a per-share price — flag this so the UI can prompt a manual entry
        # instead of silently treating the buyback as ₹0.
        if "buyback_price" not in details:
            details["buyback_price_missing"] = True
    elif action_type in ("DEMERGER", "MERGER"):
        m = re.search(r'(\d+)\s*[:/]\s*(\d+)', purpose)
        if m:
            details["ratio"] = f"{m.group(1)}:{m.group(2)}"
        # Extract candidate target company name if present in purpose
        m_cand = re.search(r'(?:into|with|and)\s+([A-Za-z0-9\s\.\&\(\)\-]+?\b(?:Limited|Ltd|Corporation|Corp)\b)', purpose, re.I) or re.search(r'(?:into|with|and)\s+([A-Za-z0-9\s\.\&\(\)\-]+?\b(?:Bank)\b)', purpose, re.I)
        if m_cand:
            details["target_company_candidate"] = m_cand.group(1).strip()
        # Extract potential cost split % if mentioned
        m_cost = re.search(r'(\d+(?:\.\d+)?)\s*%\s*(?:cost|apportionment|split)', purpose, re.I)
        if m_cost:
            details["cost_split_pct"] = float(m_cost.group(1)) / 100.0
    elif action_type == "RIGHTS":
        m = re.search(r'(\d+)\s*[:/]\s*(\d+)', purpose)
        if m:
            details["ratio"] = f"{m.group(1)}:{m.group(2)}"
        m_price = re.search(r'(?:Rs\.?|Re\.?|₹|Premium\s*Rs\.?)\s*([\d,]+\.?\d*)', purpose, re.I)
        if m_price:
            details["rights_price"] = m_price.group(1).replace(",", "")
    elif action_type == "ANNOUNCEMENT":
        p = purpose.lower()
        if any(k in p for k in ("financial result", "quarterly result", "audited result", "unaudited result", "financials", "accounts", "interim result")):
            details["announcement_type"] = "📊 Financial / Quarterly Results"
        elif any(k in p for k in ("board meeting", "meeting")):
            details["announcement_type"] = "🗓️ Board Meeting"
        elif any(k in p for k in ("agm", "annual general meeting")):
            details["announcement_type"] = "👥 Annual General Meeting (AGM)"
        elif any(k in p for k in ("egm", "extra-ordinary general meeting")):
            details["announcement_type"] = "👥 Extra-ordinary General Meeting (EGM)"
        elif any(k in p for k in ("investor presentation", "investor meet", "concall", "analyst")):
            details["announcement_type"] = "📑 Investor Presentation / Concall"
        elif any(k in p for k in ("press release", "media release")):
            details["announcement_type"] = "📰 Press Release"
        else:
            details["announcement_type"] = "📢 Corporate Announcement"
    elif action_type == "OTHER":
        p = purpose.lower()
        if any(k in p for k in ("interest", "distribution", "capital repayment")):
            details["other_type"] = "💰 Trust / Bond Distribution"
        elif "capital reduction" in p or "reduction of capital" in p:
            details["other_type"] = "✂️ Capital Reduction"
        elif "consolidation" in p:
            details["other_type"] = "🔄 Share Consolidation"
    return details

def _norm_date(d: str) -> str:
    if not d or d.lower() in ("-", "n.a.", ""):
        return ""
    for fmt in ("%d-%b-%Y", "%d-%b-%y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(d.strip(), fmt).strftime("%Y-%m-%d")
        except:
            continue
    return d[:10]

def fetch_nse_buyback_price(symbol: str, session=None) -> dict:
    """
    Fetch buyback price/details from NSE's dedicated buyback endpoint.
    Returns {} if not found.
    """
    if session is None:
        session = _nse_session()
    url = "https://www.nseindia.com/api/corporate-buyback"
    try:
        resp = session.get(url, timeout=15)
        if resp.status_code == 200:
            data = resp.json()
            rows = data.get("data", []) if isinstance(data, dict) else data
            for row in rows:
                if str(row.get("symbol", "")).strip().upper() == symbol.upper():
                    price = row.get("buyBackPrice") or row.get("buybackPrice") or row.get("price")
                    if price:
                        return {
                            "buyback_price": float(str(price).replace(",", "")),
                            "buyback_record_date": _norm_date(row.get("recordDate", "")),
                            "buyback_opendate": _norm_date(row.get("bBDate", "") or row.get("openDate", "")),
                        }
    except Exception:
        pass
    return {}

def fetch_nse_corp_actions(symbol: str, session=None) -> list[dict]:
    """Fetch corporate actions from NSE API for a symbol."""
    if session is None:
        session = _nse_session()
    url = f"https://www.nseindia.com/api/corporates-corporateActions?index=equities&symbol={urllib.parse.quote(symbol.upper())}"
    try:
        resp = session.get(url, timeout=15)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, list):
                return data
            if isinstance(data, dict):
                return data.get("data", [])
    except:
        pass
    return []

# ---------- Service functions ----------
def seed_from_transactions(user_id: int) -> dict:
    """Seed corporate_actions from BONUS/DEMERGER rows in transactions."""
    db = SessionLocal()
    try:
        rows = db.execute(
            text("""SELECT symbol, company_name, isin, trade_type, trade_date, quantity, price, remarks
                   FROM transactions
                   WHERE user_id = :uid AND trade_type IN ('BONUS','DEMERGER_IN','MERGER_OUT','TRANSFER_IN','TRANSFER_OUT')
                   ORDER BY trade_date"""),
            {"uid": user_id}
        ).fetchall()

        inserted, skipped = 0, 0
        for r in rows:
            atype = r.trade_type
            action = {"BONUS":"BONUS","DEMERGER_IN":"DEMERGER","MERGER_OUT":"MERGER","TRANSFER_IN":"TRANSFER","TRANSFER_OUT":"TRANSFER"}.get(atype)
            details = {"qty": float(r.quantity), "price": float(r.price), "source_type": atype}
            remarks = str(r.remarks or "")
            m = re.search(r'(\d+)\s*[:/]\s*(\d+)', remarks)
            if m and action == "BONUS":
                details["ratio"] = f"{m.group(1)}:{m.group(2)}"

            # check exists
            ex = db.execute(text("SELECT id FROM corporate_actions WHERE user_id=:u AND symbol=:s AND action_type=:a AND ex_date=:e"),
                            {"u": user_id, "s": r.symbol, "a": action, "e": r.trade_date}).first()
            if ex:
                skipped += 1
                continue

            db.execute(text("""INSERT INTO corporate_actions
                               (user_id, symbol, isin, company_name, action_type, ex_date, record_date,
                                action_details, source, is_verified, notes)
                               VALUES (:uid,:sym,:isin,:comp,:act,:ex,:ex,:det,'transaction_file',1,:rem)"""),
                       {"uid": user_id, "sym": r.symbol, "isin": r.isin or "", "comp": r.company_name or r.symbol,
                        "act": action, "ex": r.trade_date, "det": json.dumps(details), "rem": remarks})
            inserted += 1
        db.commit()
        return {"inserted": inserted, "skipped": skipped}
    finally:
        db.close()


def sync_nse_for_user(user_id: int, force_refresh: bool = False) -> dict:
    """
    Fetch NSE corporate actions for all stocks held by user_id and upsert.

    DB-First Optimization:
      1. Collects symbols held by the user.
      2. If force_refresh=False:
         - Checks if corporate actions already exist in DB (from other users).
         - Copies existing CA market rows directly to user_id (0 network calls, instant).
         - Syncs master buyback prices from buyback_price_master.
         - Only queries external NSE API for unseen/new symbols.
      3. If force_refresh=True:
         - Fetches from NSE for all symbols and refreshes.
    """
    db = SessionLocal()
    try:
        # Collect unique symbols from user transactions, holdings, and open F&O positions
        syms = db.execute(
            text("""
                SELECT symbol FROM transactions WHERE user_id=:uid GROUP BY symbol
                UNION
                SELECT underlying AS symbol FROM fno_open_positions WHERE user_id=:uid AND open_qty != 0 GROUP BY underlying
                UNION
                SELECT underlying AS symbol FROM fno_transactions WHERE user_id=:uid GROUP BY underlying
                UNION
                SELECT symbol FROM holdings WHERE user_id=:uid GROUP BY symbol
            """),
            {"uid": user_id}
        ).fetchall()
        symbols = sorted(set(s.strip().upper() for s in [r[0] for r in syms] if s))

        # Fallback: if user has no transactions/holdings yet, include canonical symbols from stock_master_mapping
        if not symbols:
            fallback_syms = db.execute(
                text("SELECT canonical_symbol FROM stock_master_mapping WHERE canonical_symbol IS NOT NULL AND canonical_symbol != ''")
            ).fetchall()
            symbols = sorted(set(s.strip().upper() for s in [r[0] for r in fallback_syms] if s))

        if not symbols:
            return {"fetched": 0, "inserted": 0, "db_copied": 0, "errors": 0}

        db_copied = 0
        symbols_to_fetch = list(symbols)

        if not force_refresh:
            # ── 1. DB-FIRST CHECK & COPY ──────────────────────────────────────
            existing_rows = db.execute(
                text("""
                    SELECT DISTINCT symbol 
                    FROM corporate_actions 
                    WHERE symbol IN :syms AND user_id != :uid
                """),
                {"syms": tuple(symbols), "uid": user_id}
            ).fetchall()
            db_symbols = set(r[0].strip().upper() for r in existing_rows if r[0])

            if db_symbols:
                copy_res = db.execute(
                    text("""
                        INSERT INTO corporate_actions
                            (user_id, symbol, isin, company_name, action_type, ex_date, record_date,
                             action_details, source, is_verified, notes)
                        SELECT
                            :uid, symbol, MAX(isin), MAX(company_name), action_type, ex_date, MAX(record_date),
                            MAX(action_details), MAX(source), MAX(is_verified), MAX(notes)
                        FROM corporate_actions
                        WHERE symbol IN :db_syms AND user_id != :uid
                        GROUP BY symbol, action_type, ex_date
                        ON DUPLICATE KEY UPDATE
                            isin = COALESCE(NULLIF(VALUES(isin),''), isin),
                            company_name = COALESCE(NULLIF(VALUES(company_name),''), company_name),
                            record_date = COALESCE(NULLIF(VALUES(record_date),''), record_date),
                            action_details = VALUES(action_details),
                            updated_at = NOW()
                    """),
                    {"uid": user_id, "db_syms": tuple(db_symbols)}
                )
                db_copied = copy_res.rowcount
                db.commit()

                # Sync master buyback prices onto copied rows if available
                try:
                    db.execute(
                        text("""
                            UPDATE corporate_actions ca
                            JOIN buyback_price_master bpm
                              ON ca.symbol = bpm.symbol AND ca.ex_date = bpm.ex_date
                            SET ca.actual_tendered_price = bpm.buyback_price
                            WHERE ca.user_id = :uid 
                              AND (ca.actual_tendered_price IS NULL OR ca.actual_tendered_price = 0)
                        """),
                        {"uid": user_id}
                    )
                    db.commit()
                except Exception:
                    pass

                # Check which symbols user_id now has
                user_existing = db.execute(
                    text("SELECT DISTINCT symbol FROM corporate_actions WHERE user_id = :uid AND symbol IN :syms"),
                    {"uid": user_id, "syms": tuple(symbols)}
                ).fetchall()
                user_has_syms = set(r[0].strip().upper() for r in user_existing if r[0])

                # Only fetch from NSE for symbols neither this user nor any other user has!
                symbols_to_fetch = [s for s in symbols if s not in user_has_syms]

        # ── 2. FETCH FROM NSE FOR REMAINING / UNSEEN SYMBOLS ──────────────────
        fetched, inserted, errors = 0, 0, 0
        if symbols_to_fetch:
            session = _nse_session()
            
            def _fetch_one(sym):
                return sym, fetch_nse_corp_actions(sym, session)
                
            results = {}
            with ThreadPoolExecutor(max_workers=6) as ex:
                futures = {ex.submit(_fetch_one, sym): sym for sym in symbols_to_fetch}
                for fut in as_completed(futures):
                    sym, rows = fut.result()
                    results[sym] = rows

            for sym, rows in results.items():
                if rows is None:
                    errors += 1
                    continue
                for r in rows:
                    purpose = str(r.get("purpose") or r.get("subject") or "").strip()
                    if not purpose:
                        continue
                    action_type = _normalise_action_type(purpose)
                    ex_date = _norm_date(r.get("exDate") or r.get("exdate") or r.get("ex_date") or "")
                    rec_date = _norm_date(r.get("recordDate") or r.get("record_date") or "")
                    if not ex_date:
                        continue
                    fv = str(r.get("faceVal") or "")
                    details = _extract_details(purpose, action_type, fv)
                    if action_type == "BUYBACK":
                        bb_info = fetch_nse_buyback_price(sym, session)
                        if bb_info.get("buyback_price"):
                            details["buyback_price"] = bb_info["buyback_price"]
                            details.pop("buyback_price_missing", None)
                        if not rec_date and bb_info.get("buyback_record_date"):
                            rec_date = bb_info["buyback_record_date"]
                        if bb_info.get("buyback_opendate"):
                            details["buyback_opendate"] = bb_info["buyback_opendate"]
                    comp = str(r.get("comp") or r.get("companyName") or sym)
                    isin = str(r.get("isin") or "")
                    t_isin = ""
                    t_sym = ""
                    c_split = float(details.get("cost_split_pct") or 0.0)
                    cand = details.get("target_company_candidate", "")
                    if cand:
                        try:
                            cand_row = db.execute(
                                text("SELECT isin, canonical_symbol FROM stock_master_mapping WHERE company_name LIKE :c OR canonical_symbol LIKE :c LIMIT 1"),
                                {"c": f"%{cand}%"}
                            ).first()
                            if cand_row:
                                t_isin = cand_row[0] or ""
                                t_sym = cand_row[1] or ""
                        except Exception:
                            pass

                    # Upsert
                    result = db.execute(text("""INSERT INTO corporate_actions
                                                 (user_id, symbol, isin, company_name, action_type, ex_date, record_date,
                                                  action_details, source, is_verified, notes, target_isin, target_symbol, cost_split_pct)
                                                 VALUES (:uid,:sym,:isin,:comp,:act,:ex,:rec,:det,'nse_api',1,:purp,:t_isin,:t_sym,:c_split)
                                                 ON DUPLICATE KEY UPDATE isin=COALESCE(NULLIF(VALUES(isin),''),isin),
                                                         company_name=COALESCE(NULLIF(VALUES(company_name),''),company_name),
                                                         record_date=COALESCE(NULLIF(VALUES(record_date),''),record_date),
                                                         target_isin=COALESCE(NULLIF(target_isin,''), VALUES(target_isin)),
                                                         target_symbol=COALESCE(NULLIF(target_symbol,''), VALUES(target_symbol)),
                                                         cost_split_pct=COALESCE(NULLIF(cost_split_pct, 0.0), VALUES(cost_split_pct)),
                                                         action_details=VALUES(action_details), updated_at=NOW()"""),
                                        {"uid": user_id, "sym": sym, "isin": isin, "comp": comp,
                                         "act": action_type, "ex": ex_date, "rec": rec_date,
                                         "det": json.dumps(details), "purp": purpose,
                                         "t_isin": t_isin, "t_sym": t_sym, "c_split": c_split})
                    if result.rowcount:
                        inserted += 1
                fetched += 1
            db.commit()

        return {
            "fetched": fetched,
            "inserted": inserted,
            "db_copied": db_copied,
            "errors": errors,
            "total_symbols": len(symbols),
            "nse_called_symbols": len(symbols_to_fetch)
        }
    finally:
        db.close()


def get_corporate_actions(user_id: int) -> list[dict]:
    db = SessionLocal()
    try:
        rows = db.execute(text("SELECT * FROM corporate_actions WHERE user_id=:uid ORDER BY ex_date DESC"),
                          {"uid": user_id}).fetchall()
        result = []
        for r in rows:
            d = dict(r._mapping)
            try:
                d["action_details"] = json.loads(d.get("action_details", "{}"))
            except:
                d["action_details"] = {}
            result.append(d)
        return result
    finally:
        db.close()

def get_corporate_actions_fy(user_id: int, fy_start: str, fy_end: str, action_types: list[str]) -> list[dict]:
    db = SessionLocal()
    try:
        if not action_types:
            return []

        # Map UI action types to database types
        db_types = list(action_types)
        # If RIGHTS is requested, also check if any legacy rows were stored under OTHER
        check_legacy_rights = "RIGHTS" in action_types
        check_legacy_announcements = "ANNOUNCEMENT" in action_types

        rows = db.execute(
            text("SELECT * FROM corporate_actions WHERE user_id=:uid AND ex_date BETWEEN :start AND :end AND action_type IN :types ORDER BY ex_date DESC"),
            {"uid": user_id, "start": fy_start, "end": fy_end, "types": tuple(db_types)}
        ).fetchall()

        result = []
        seen_keys = set()
        for r in rows:
            d = dict(r._mapping)
            try:
                d["action_details"] = json.loads(d.get("action_details", "{}"))
            except:
                d["action_details"] = {}

            # Enrich raw text & announcement / rights details
            raw_text = str(d["action_details"].get("raw") or d.get("notes") or "").strip()
            act_type = str(d.get("action_type") or "").upper()

            # Dynamic reclassification for legacy OTHER rows
            if act_type == "OTHER" and raw_text:
                if re.search(r'rights?(\s+issue|\s+\d+[:/]\d+|\b)', raw_text, re.I):
                    if check_legacy_rights:
                        d["action_type"] = "RIGHTS"
                        act_type = "RIGHTS"
                elif any(k in raw_text.lower() for k in ("board meeting", "financial result", "quarterly result", "agm", "annual general meeting")):
                    if check_legacy_announcements:
                        d["action_type"] = "ANNOUNCEMENT"
                        act_type = "ANNOUNCEMENT"

            # Detail enrichment
            if act_type == "ANNOUNCEMENT":
                p_lower = raw_text.lower()
                if "announcement_type" not in d["action_details"]:
                    if any(k in p_lower for k in ("result", "financial", "earning")):
                        d["action_details"]["announcement_type"] = "📊 Financial / Quarterly Results"
                    elif "board meeting" in p_lower or "meeting" in p_lower:
                        d["action_details"]["announcement_type"] = "🗓️ Board Meeting"
                    elif "agm" in p_lower or "annual general meeting" in p_lower:
                        d["action_details"]["announcement_type"] = "👥 Annual General Meeting (AGM)"
                    elif "presentation" in p_lower or "investor" in p_lower or "concall" in p_lower:
                        d["action_details"]["announcement_type"] = "📑 Investor Presentation / Concall"
                    else:
                        d["action_details"]["announcement_type"] = "📢 Corporate Announcement"
            elif act_type == "OTHER":
                p_lower = raw_text.lower()
                if any(k in p_lower for k in ("interest", "distribution", "capital repayment")):
                    d["action_details"]["other_type"] = "💰 Trust / Bond Distribution"

            if raw_text and "raw" not in d["action_details"]:
                d["action_details"]["raw"] = raw_text

            key = (str(d.get("symbol")).upper(), str(d.get("ex_date")), d.get("action_type"))
            seen_keys.add(key)
            result.append(d)

        # Pull announcements from upcoming_corporate_events if ANNOUNCEMENT selected
        if "ANNOUNCEMENT" in action_types:
            try:
                sym_rows = db.execute(
                    text("""
                        SELECT DISTINCT symbol FROM (
                            SELECT symbol FROM holdings WHERE user_id=:uid AND quantity > 0
                            UNION
                            SELECT underlying AS symbol FROM fno_open_positions WHERE user_id=:uid AND open_qty != 0
                            UNION
                            SELECT symbol FROM transactions WHERE user_id=:uid
                        ) t WHERE symbol IS NOT NULL AND symbol != ''
                    """),
                    {"uid": user_id}
                ).fetchall()
                user_syms = [s[0].strip().upper() for s in sym_rows if s[0]]

                if user_syms:
                    placeholders = ",".join([f":s{i}" for i in range(len(user_syms))])
                    q_params = {f"s{i}": s for i, s in enumerate(user_syms)}
                    q_params["start"] = fy_start
                    q_params["end"] = fy_end

                    ev_rows = db.execute(
                        text(f"""
                            SELECT symbol, company_name, event_type, purpose, description, event_date, source
                            FROM upcoming_corporate_events
                            WHERE symbol IN ({placeholders})
                              AND event_date BETWEEN :start AND :end
                              AND event_type IN ('ANNOUNCEMENT', 'RESULTS', 'MEETING')
                            ORDER BY event_date DESC
                        """),
                        q_params
                    ).fetchall()

                    for ev in ev_rows:
                        e_sym = str(ev[0]).strip().upper()
                        e_date = str(ev[5])[:10]
                        k = (e_sym, e_date, "ANNOUNCEMENT")
                        if k not in seen_keys:
                            seen_keys.add(k)
                            p_str = str(ev[3] or "")
                            p_lower = p_str.lower()

                            if any(k_w in p_lower for k_w in ("result", "financial", "earning")):
                                sub = "📊 Financial / Quarterly Results"
                            elif "board meeting" in p_lower or "meeting" in p_lower:
                                sub = "🗓️ Board Meeting"
                            elif "agm" in p_lower or "annual general meeting" in p_lower:
                                sub = "👥 Annual General Meeting (AGM)"
                            elif "presentation" in p_lower or "investor" in p_lower or "concall" in p_lower:
                                sub = "📑 Investor Presentation / Concall"
                            else:
                                sub = "📢 Corporate Announcement"

                            result.append({
                                "id": None,
                                "user_id": user_id,
                                "symbol": e_sym,
                                "isin": "",
                                "company_name": str(ev[1] or e_sym),
                                "action_type": "ANNOUNCEMENT",
                                "ex_date": e_date,
                                "record_date": e_date,
                                "action_details": {
                                    "announcement_type": sub,
                                    "raw": p_str,
                                    "description": str(ev[4] or "")
                                },
                                "source": str(ev[6] or "nse_announcements"),
                                "is_verified": 1,
                                "notes": p_str
                            })
            except Exception as e:
                logger.debug(f"[get_corporate_actions_fy] announcements lookup exception: {e}")

        result.sort(key=lambda x: str(x.get("ex_date", "")), reverse=True)
        return result
    finally:
        db.close()


def add_manual_corp_action(user_id: int, data: dict) -> dict:
    db = SessionLocal()
    try:
        # Check if identical action already exists for user
        existing = db.execute(
            text("""SELECT id FROM corporate_actions 
                    WHERE user_id = :uid AND symbol = :sym AND action_type = :act AND ex_date = :ex LIMIT 1"""),
            {"uid": user_id, "sym": data["symbol"].upper(), "act": data["action_type"], "ex": data["ex_date"]}
        ).first()
        if existing:
            return {"status": "error", "error": "Entry already exists."}

        price = data.get("actual_tendered_price")
        if price is not None:
            try:
                price = float(price)
            except (ValueError, TypeError):
                price = None

        db.execute(text("""INSERT INTO corporate_actions
                           (user_id, symbol, isin, company_name, action_type, ex_date, record_date,
                            action_details, source, is_verified, notes, actual_tendered_price)
                           VALUES (:uid,:sym,:isin,:comp,:act,:ex,:rec,:det,'manual',1,:notes,:price)"""),
                   {"uid": user_id, "sym": data["symbol"].upper(), "isin": data.get("isin",""),
                    "comp": data.get("company_name",""), "act": data["action_type"],
                    "ex": data["ex_date"], "rec": data.get("record_date", data["ex_date"]),
                    "det": json.dumps(data.get("action_details", {})), "notes": data.get("notes",""),
                    "price": price})

        if data.get("action_type") == "BUYBACK" and price and price > 0:
            db.execute(text("""
                INSERT INTO buyback_price_master (symbol, ex_date, price, source)
                VALUES (:sym, :ex_date, :price, 'manual_entry')
                ON DUPLICATE KEY UPDATE price = VALUES(price), source = VALUES(source), updated_at = NOW()
            """), {"sym": data["symbol"].upper(), "ex_date": data["ex_date"], "price": price})

        db.commit()
        return {"status": "success"}
    except Exception as e:
        db.rollback()
        err_str = str(e).lower()
        if "duplicate" in err_str or "unique" in err_str or "1062" in err_str:
            return {"status": "error", "error": "Entry already exists."}
        return {"status": "error", "error": str(e)}
    finally:
        db.close()


def update_corp_action_price(user_id: int, ca_id: int, price: float) -> dict:
    """Updates the action_details and actual_tendered_price of a corporate action and syncs to buyback_price_master."""
    db = SessionLocal()
    try:
        row = db.execute(text("SELECT symbol, ex_date, isin, action_details FROM corporate_actions WHERE id=:id AND user_id=:uid"), 
                         {"id": ca_id, "uid": user_id}).first()
        if not row:
            return {"error": "Corporate action not found"}
        
        sym, ex_d, isin, act_det = row[0], row[1], row[2], row[3]
        try:
            details = json.loads(act_det or "{}")
        except:
            details = {}
            
        flt_price = float(price)
        details["buyback_price"] = flt_price
        details.pop("buyback_price_missing", None)
        
        db.execute(text("UPDATE corporate_actions SET action_details=:det, actual_tendered_price=:p WHERE id=:id AND user_id=:uid"),
                   {"det": json.dumps(details), "p": flt_price, "id": ca_id, "uid": user_id})
        
        # Persist to system-wide buyback_price_master so all users get it
        try:
            from backend.models import BuybackPriceMaster
            bb_master = db.query(BuybackPriceMaster).filter_by(symbol=sym, ex_date=ex_d).first()
            if bb_master:
                bb_master.buyback_price = flt_price
            else:
                db.add(BuybackPriceMaster(symbol=sym, isin=isin, ex_date=ex_d, buyback_price=flt_price, source="manual_update"))
        except Exception:
            pass

        db.commit()
        return {"status": "success"}
    except Exception as e:
        db.rollback()
        return {"error": str(e)}
    finally:
        db.close()



def resolve_corporate_action(
    user_id: int,
    ca_id: int,
    target_symbol: str,
    target_isin: str,
    cost_split_pct: float = 0.0,
    apply_to_all_users: bool = True
) -> dict:
    """
    Configures target_symbol, target_isin, and cost_split_pct for a corporate action (Merger/Demerger).
    If apply_to_all_users=True, updates matching corporate actions across all users on the server.
    """
    db = SessionLocal()
    try:
        row = db.execute(
            text("SELECT symbol, action_type, ex_date, notes FROM corporate_actions WHERE id = :id AND user_id = :uid"),
            {"id": ca_id, "uid": user_id}
        ).first()
        if not row:
            return {"status": "error", "error": "Corporate action not found"}

        sym, act_type, ex_d, notes = row[0], row[1], row[2], str(row[3] or "")
        t_sym = str(target_symbol or "").strip().upper()
        t_isin = str(target_isin or "").strip().upper()
        c_split = float(cost_split_pct or 0.0)

        # Fix action_type if it was misclassified as MERGER when notes indicate Demerger
        final_atype = "DEMERGER" if "demerg" in notes.lower() else act_type

        if apply_to_all_users:
            db.execute(
                text("""
                    UPDATE corporate_actions
                    SET target_symbol = :tsym,
                        target_isin = :tisin,
                        cost_split_pct = :csplit,
                        action_type = :final_atype,
                        updated_at = NOW()
                    WHERE symbol = :sym AND ex_date = :exd
                """),
                {"tsym": t_sym, "tisin": t_isin, "csplit": c_split, "final_atype": final_atype, "sym": sym, "exd": ex_d}
            )
        else:
            db.execute(
                text("""
                    UPDATE corporate_actions
                    SET target_symbol = :tsym,
                        target_isin = :tisin,
                        cost_split_pct = :csplit,
                        action_type = :final_atype,
                        updated_at = NOW()
                    WHERE id = :id AND user_id = :uid
                """),
                {"tsym": t_sym, "tisin": t_isin, "csplit": c_split, "final_atype": final_atype, "id": ca_id, "uid": user_id}
            )
        db.commit()
        return {
            "status": "success",
            "message": f"Successfully updated {final_atype} for {sym} (Target: {t_sym} / {t_isin})"
        }
    except Exception as e:
        db.rollback()
        return {"status": "error", "error": str(e)}
    finally:
        db.close()


def fix_misclassified_demergers() -> int:
    """
    One-time data integrity fix: Updates historical corporate actions that were misclassified
    as MERGER when the notes or purpose clearly state Demerger.
    """
    db = SessionLocal()
    try:
        res = db.execute(text("""
            UPDATE corporate_actions
            SET action_type = 'DEMERGER', updated_at = NOW()
            WHERE action_type = 'MERGER'
              AND (
                  LOWER(notes) LIKE '%demerger%'
                  OR LOWER(notes) LIKE '%spinoff%'
                  OR LOWER(action_details) LIKE '%demerger%'
                  OR LOWER(action_details) LIKE '%spinoff%'
              )
        """))
        db.commit()
        return res.rowcount or 0
    except Exception:
        db.rollback()
        return 0
    finally:
        db.close()

# ─────────────────────────────────────────────────────────────────────────────
# UPCOMING CORPORATE EVENTS & RESULTS RADAR (DB-BACKED & FAST)
# ─────────────────────────────────────────────────────────────────────────────

def _ensure_upcoming_events_table(db):
    """Self-healing: Ensures upcoming_corporate_events table exists before query."""
    try:
        db.execute(text("""
            CREATE TABLE IF NOT EXISTS upcoming_corporate_events (
                id INT AUTO_INCREMENT PRIMARY KEY,
                symbol VARCHAR(100) NOT NULL,
                company_name VARCHAR(200) NULL,
                event_type VARCHAR(50) NOT NULL,
                purpose VARCHAR(500) NOT NULL,
                description TEXT NULL,
                event_date DATE NOT NULL,
                source VARCHAR(50) DEFAULT 'nse_api',
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                UNIQUE KEY uq_upcoming_event (symbol, event_type, event_date, purpose(190)),
                KEY idx_upcoming_sym_date (symbol, event_date),
                KEY idx_upcoming_date (event_date),
                KEY idx_upcoming_type_date (event_type, event_date)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
        """))
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"[_ensure_upcoming_events_table] {e}")


def classify_event_type(purpose: str, default: str = "OTHER") -> str:
    """Classify corporate purpose into structured event types for metrics and UI."""
    p = str(purpose or "").lower()
    if any(k in p for k in ("financial result", "quarterly result", "audited result", "unaudited result", "financials", "accounts", "interim result")):
        return "RESULTS"
    if "dividend" in p:
        return "DIVIDEND"
    if "bonus" in p:
        return "BONUS"
    if any(k in p for k in ("split", "sub-division", "sub division", "subdivision", "face value")):
        return "SPLIT"
    if any(k in p for k in ("buyback", "buy back", "buy-back")):
        return "BUYBACK"
    if any(k in p for k in ("rights issue", "right issue")):
        return "RIGHTS"
    if any(k in p for k in ("demerger", "spin-off", "spinoff")):
        return "DEMERGER"
    if any(k in p for k in ("merger", "amalgamation")):
        return "MERGER"
    if any(k in p for k in ("board meeting", "meeting", "agm", "egm")):
        return "MEETING"
    if any(k in p for k in ("announcement", "intimation", "press release", "outcome", "concall", "investor meet")):
        return "ANNOUNCEMENT"
    if "result" in p or "earning" in p:
        return "RESULTS"
    return default


def _parse_nse_event_item(item: dict, default_type: str = "OTHER", source_tag: str = "nse_api") -> Optional[dict]:
    """Defensively parses an event dictionary from any NSE endpoint format."""
    if not isinstance(item, dict):
        return None

    sym = (
        item.get("symbol")
        or item.get("bm_symbol")
        or item.get("sm_symbol")
        or ""
    )
    sym = str(sym).strip().upper()
    if not sym or sym in ("-", "N.A.", "NONE", "NULL"):
        return None

    comp = (
        item.get("companyName")
        or item.get("company")
        or item.get("comp")
        or item.get("sm_name")
        or sym
    )
    comp = str(comp).strip()

    purpose = (
        item.get("purpose")
        or item.get("bm_purpose")
        or item.get("subject")
        or item.get("desc")
        or item.get("event")
        or item.get("attmntText")
        or ""
    )
    purpose = str(purpose).strip()
    if not purpose:
        return None

    desc = (
        item.get("details")
        or item.get("bm_desc")
        or item.get("description")
        or item.get("attmntText")
        or ""
    )
    desc = str(desc).strip()

    raw_date = (
        item.get("meetingDate")
        or item.get("bm_date")
        or item.get("exDate")
        or item.get("exdate")
        or item.get("date")
        or item.get("eventDate")
        or item.get("an_dt")
        or item.get("bcastDate")
        or item.get("recordDate")
        or ""
    )
    norm_d = _norm_date(str(raw_date).strip())
    if not norm_d:
        return None

    etype = classify_event_type(purpose, default=default_type)

    return {
        "symbol": sym,
        "company_name": comp,
        "event_type": etype,
        "purpose": purpose[:500],
        "description": desc,
        "event_date": norm_d,
        "source": source_tag,
    }


def upsert_upcoming_events(db, items: list[dict]) -> int:
    """Upsert parsed events into upcoming_corporate_events table."""
    if not items:
        return 0
    sql = text("""
        INSERT INTO upcoming_corporate_events
            (symbol, company_name, event_type, purpose, description, event_date, source)
        VALUES
            (:symbol, :company_name, :event_type, :purpose, :description, :event_date, :source)
        ON DUPLICATE KEY UPDATE
            company_name = COALESCE(NULLIF(VALUES(company_name),''), company_name),
            description = COALESCE(NULLIF(VALUES(description),''), description),
            event_date = VALUES(event_date),
            updated_at = NOW()
    """)
    inserted = 0
    for it in items:
        try:
            res = db.execute(sql, it)
            if res.rowcount:
                inserted += 1
        except Exception:
            pass
    db.commit()
    return inserted


def fetch_nse_upcoming_events(session=None) -> list[dict]:
    """
    Fetches market-wide upcoming events from NSE:
    - Board meetings (Quarterly Results, Dividends, etc.)
    - Event calendar (scheduled corporate events)
    - Corporate actions (Upcoming Dividends, Splits, Bonus, etc.)
    - Corporate announcements
    """
    if session is None:
        session = _nse_session()

    endpoints = [
        ("https://www.nseindia.com/api/corporate-board-meetings?index=equities", "RESULTS", "nse_board_meetings"),
        ("https://www.nseindia.com/api/event-calendar?index=equities", "MEETING", "nse_event_calendar"),
        ("https://www.nseindia.com/api/corporates-corporateActions?index=equities", "DIVIDEND", "nse_corp_actions"),
        ("https://www.nseindia.com/api/corporate-announcements?index=equities", "ANNOUNCEMENT", "nse_announcements"),
    ]

    all_items: list[dict] = []
    for url, def_type, src_tag in endpoints:
        try:
            resp = session.get(url, timeout=12)
            if resp.status_code == 200:
                data = resp.json()
                rows = data.get("data", data) if isinstance(data, dict) else data
                if isinstance(rows, list):
                    for r in rows:
                        parsed = _parse_nse_event_item(r, default_type=def_type, source_tag=src_tag)
                        if parsed:
                            all_items.append(parsed)
        except Exception as e:
            logger.debug(f"[fetch_nse_upcoming_events] error on {url}: {e}")

    return all_items


def fetch_nse_upcoming_for_symbol(symbol: str, session=None) -> list[dict]:
    """Per-symbol fallback fetch from NSE corporateActions & top-corp-info."""
    if session is None:
        session = _nse_session()

    items: list[dict] = []
    clean_s = symbol.strip().upper()

    # 1. Corporate actions for this symbol
    try:
        url_ca = f"https://www.nseindia.com/api/corporates-corporateActions?index=equities&symbol={urllib.parse.quote(clean_s)}"
        resp = session.get(url_ca, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            rows = data.get("data", data) if isinstance(data, dict) else data
            if isinstance(rows, list):
                for r in rows:
                    p = _parse_nse_event_item(r, default_type="DIVIDEND", source_tag="nse_symbol_ca")
                    if p:
                        items.append(p)
    except Exception:
        pass

    # 2. Board meetings & announcements for this symbol
    try:
        url_info = f"https://www.nseindia.com/api/top-corp-info?symbol={urllib.parse.quote(clean_s)}&market=equities"
        resp = session.get(url_info, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict):
                bm_list = data.get("boardMeetings", []) or []
                for bm in bm_list:
                    if isinstance(bm, dict):
                        bm["symbol"] = clean_s
                        p = _parse_nse_event_item(bm, default_type="RESULTS", source_tag="nse_symbol_bm")
                        if p:
                            items.append(p)
                ann_list = data.get("corporateDisclosures", []) or data.get("announcements", []) or []
                for an in ann_list:
                    if isinstance(an, dict):
                        an["symbol"] = clean_s
                        p = _parse_nse_event_item(an, default_type="ANNOUNCEMENT", source_tag="nse_symbol_ann")
                        if p:
                            items.append(p)
    except Exception:
        pass

    return items


def sync_upcoming_corporate_events(target_symbols: Optional[list[str]] = None) -> dict:
    """
    Syncs upcoming corporate events (quarterly results, board meetings, announcements, dividends)
    into upcoming_corporate_events table.
    """
    db = SessionLocal()
    try:
        _ensure_upcoming_events_table(db)

        # 1. Fetch market-wide feeds from NSE
        session = _nse_session()
        items = fetch_nse_upcoming_events(session)

        # 2. For target symbols, fetch targeted endpoints if provided
        if target_symbols:
            seen_syms = set(it["symbol"] for it in items)
            missing_syms = [s for s in target_symbols if s not in seen_syms][:20]
            if missing_syms:
                for sym in missing_syms:
                    sym_items = fetch_nse_upcoming_for_symbol(sym, session)
                    items.extend(sym_items)

        # 3. Also pull upcoming actions from corporate_actions table (e.g. dividends, bonus)
        try:
            ca_rows = db.execute(text("""
                SELECT symbol, company_name, action_type, notes, action_details, ex_date
                FROM corporate_actions
                WHERE ex_date >= CURDATE()
                GROUP BY symbol, action_type, ex_date
            """)).fetchall()
            for r in ca_rows:
                items.append({
                    "symbol": str(r[0]).strip().upper(),
                    "company_name": str(r[1] or r[0]),
                    "event_type": str(r[2] or "OTHER").upper(),
                    "purpose": str(r[3] or f"{r[2]} Corporate Action"),
                    "description": str(r[4] or ""),
                    "event_date": str(r[5])[:10],
                    "source": "corp_actions_db"
                })
        except Exception as e:
            logger.debug(f"[sync_upcoming_corporate_events] corporate_actions copy error: {e}")

        # 4. Upsert into upcoming_corporate_events
        inserted = upsert_upcoming_events(db, items)
        return {"status": "success", "total_items": len(items), "upserted": inserted}
    except Exception as e:
        logger.error(f"[sync_upcoming_corporate_events] error: {e}", exc_info=True)
        return {"status": "error", "error": str(e)}
    finally:
        db.close()


def get_upcoming_corporate_events_for_user(user_id: int, days: int = 30, refresh: bool = False) -> list[dict]:
    """
    Returns upcoming corporate actions (Board meetings, quarterly results, dividends,
    bonus, splits, announcements) for stocks the user holds as equity or active open F&O positions.
    Powered directly by indexed database queries (<15ms response).
    """
    db = SessionLocal()
    try:
        from datetime import date, timedelta
        today = date.today()
        max_date = today + timedelta(days=days)

        _ensure_upcoming_events_table(db)

        # 1. Active Equity holdings
        h_rows = db.execute(
            text("SELECT symbol, quantity FROM holdings WHERE user_id=:uid AND quantity > 0"),
            {"uid": user_id}
        ).fetchall()

        positions_by_sym: dict[str, dict] = {}
        for r in h_rows:
            raw_sym = str(r[0]).strip().upper()
            positions_by_sym.setdefault(raw_sym, {"holdings_qty": 0.0, "fno": []})
            positions_by_sym[raw_sym]["holdings_qty"] += float(r[1] or 0)
            clean_sym = re.sub(r"(-EQ\d*|_EQ\d*|-NSE|-BSE|_NSE|_BSE)$", "", raw_sym).strip()
            if clean_sym and clean_sym != raw_sym:
                positions_by_sym.setdefault(clean_sym, {"holdings_qty": 0.0, "fno": []})
                positions_by_sym[clean_sym]["holdings_qty"] += float(r[1] or 0)

        # 2. Active Open FNO positions
        fno_list = []
        try:
            f_rows = db.execute(
                text("SELECT underlying, instrument_type, open_qty, strike_price, expiry_date FROM fno_open_positions WHERE user_id=:uid"),
                {"uid": user_id}
            ).fetchall()
            if f_rows:
                fno_list = [dict(r._mapping) for r in f_rows]
            else:
                from backend.routers.fno_positions import _compute_from_transactions
                fno_list = _compute_from_transactions(user_id, db)
        except Exception as e:
            logger.warning(f"[get_upcoming_corporate_events_for_user] FNO lookup error: {e}")

        for p in fno_list:
            und = str(p.get("underlying") or p.get("symbol") or "").strip().upper()
            if not und:
                continue
            qty = float(p.get("open_qty", 0) or 0)
            if abs(qty) < 0.001:
                continue
            clean_und = re.sub(r"(-EQ\d*|_EQ\d*|-NSE|-BSE|_NSE|_BSE)$", "", und).strip()
            for s_key in set([und, clean_und]):
                if not s_key: continue
                positions_by_sym.setdefault(s_key, {"holdings_qty": 0.0, "fno": []})
                positions_by_sym[s_key]["fno"].append({
                    "itype": str(p.get("instrument_type", "")).upper(),
                    "qty": qty,
                    "strike": float(p.get("strike_price", 0) or 0),
                    "expiry": str(p.get("expiry_date", "") or "")[:10]
                })

        all_syms = list(positions_by_sym.keys())
        if not all_syms:
            return []

        # If refresh is requested or if upcoming_corporate_events is empty, sync events
        if refresh:
            try:
                sync_upcoming_corporate_events(target_symbols=all_syms)
            except Exception as e:
                logger.warning(f"[get_upcoming_corporate_events_for_user] refresh sync error: {e}")
        else:
            try:
                cnt = db.execute(text("SELECT COUNT(*) FROM upcoming_corporate_events WHERE event_date >= :today"), {"today": today}).scalar() or 0
                if cnt == 0:
                    sync_upcoming_corporate_events(target_symbols=all_syms)
            except Exception:
                pass

        placeholders = ",".join([f":s{i}" for i in range(len(all_syms))])
        params = {f"s{i}": s for i, s in enumerate(all_syms)}
        params["start_d"] = today
        params["end_d"] = max_date

        query = f"""
            SELECT symbol, company_name, event_type, purpose, description, event_date
            FROM upcoming_corporate_events
            WHERE symbol IN ({placeholders})
              AND event_date BETWEEN :start_d AND :end_d
            ORDER BY event_date ASC, symbol ASC
        """
        try:
            events = db.execute(text(query), params).fetchall()
        except Exception as e:
            logger.warning(f"[get_upcoming_corporate_events_for_user] upcoming_corporate_events query error: {e}")
            events = []

        # Also pull any matching upcoming actions from corporate_actions for user
        try:
            ca_params = {f"s{i}": s for i, s in enumerate(all_syms)}
            ca_params["uid"] = user_id
            ca_params["start_d"] = today.strftime("%Y-%m-%d")
            ca_params["end_d"] = max_date.strftime("%Y-%m-%d")
            ca_rows = db.execute(text(f"""
                SELECT symbol, company_name, action_type, notes, action_details, ex_date
                FROM corporate_actions
                WHERE user_id = :uid
                  AND symbol IN ({placeholders})
                  AND ex_date BETWEEN :start_d AND :end_d
                ORDER BY ex_date ASC
            """), ca_params).fetchall()
        except Exception:
            ca_rows = []

        # Combine & deduplicate
        seen_events = set()
        unified_events = []

        for ev in events:
            s = str(ev[0]).strip().upper()
            d = str(ev[5])[:10]
            et = str(ev[2] or "OTHER").upper()
            key = (s, d, et)
            if key not in seen_events:
                seen_events.add(key)
                unified_events.append(ev)

        for r in ca_rows:
            s = str(r[0]).strip().upper()
            d = str(r[5])[:10]
            et = str(r[2] or "OTHER").upper()
            key = (s, d, et)
            if key not in seen_events:
                seen_events.add(key)
                unified_events.append((r[0], r[1], r[2], r[3], r[4], r[5]))

        results = []
        for ev in unified_events:
            sym = str(ev[0]).strip().upper()
            c_name = str(ev[1] or sym)
            etype = str(ev[2] or "OTHER").upper()
            purpose = str(ev[3] or "")
            desc = str(ev[4] or "")
            ev_date = ev[5]

            # Safely parse date
            if isinstance(ev_date, date):
                ev_date_obj = ev_date
            else:
                try:
                    ev_date_obj = datetime.strptime(str(ev_date)[:10], "%Y-%m-%d").date()
                except Exception:
                    ev_date_obj = today

            ev_date_str = ev_date_obj.strftime("%Y-%m-%d")

            pos = positions_by_sym.get(sym) or positions_by_sym.get(re.sub(r"(-EQ\d*|_EQ\d*|-NSE|-BSE|_NSE|_BSE)$", "", sym).strip()) or {}
            h_qty = pos.get("holdings_qty", 0.0)
            fno = pos.get("fno", [])

            pos_parts = []
            if h_qty > 0:
                pos_parts.append(f"Holding ({int(h_qty):,} shares)" if h_qty.is_integer() else f"Holding ({h_qty:,.2f} shares)")

            futs = [f for f in fno if f["itype"] == "FUT"]
            ces = [f for f in fno if f["itype"] == "CE"]
            pes = [f for f in fno if f["itype"] == "PE"]

            for f in futs:
                side = "Long" if f["qty"] > 0 else "Short"
                pos_parts.append(f"FUT {side} ({int(abs(f['qty']))})")
            for c in ces:
                side = "Long" if c["qty"] > 0 else "Short"
                pos_parts.append(f"CE {int(c['strike'])} {side} ({int(abs(c['qty']))})")
            for p_opt in pes:
                side = "Long" if p_opt["qty"] > 0 else "Short"
                pos_parts.append(f"PE {int(p_opt['strike'])} {side} ({int(abs(p_opt['qty']))})")

            pos_desc = " | ".join(pos_parts) if pos_parts else "Holding / Active"

            days_left = (ev_date_obj - today).days
            if days_left == 0:
                days_str = "Today"
            elif days_left == 1:
                days_str = "Tomorrow"
            elif days_left < 0:
                days_str = f"{abs(days_left)} days ago"
            else:
                days_str = f"In {days_left} days"

            fno_alert = "—"
            has_fno = bool(fno)
            if etype == "RESULTS":
                if has_fno:
                    fno_alert = "⚠️ High Volatility Expected (Earnings)"
                else:
                    fno_alert = "📊 Earnings Announcement"
            elif etype == "DIVIDEND":
                if has_fno:
                    fno_alert = "💰 F&O Dividend Adjustment (if >= 2% of price)"
                else:
                    fno_alert = "💰 Cash Dividend Record Date"
            elif etype in ("SPLIT", "BONUS"):
                if has_fno:
                    fno_alert = "🔄 Contract Lot & Strike Recalibration"
                else:
                    fno_alert = f"🔄 Corporate Action ({etype.title()})"
            elif etype in ("MEETING", "ANNOUNCEMENT"):
                if has_fno:
                    fno_alert = "📢 Market Update / F&O Monitored"
                else:
                    fno_alert = "📢 Corporate Announcement"

            results.append({
                "symbol": sym,
                "company_name": c_name,
                "event_type": etype,
                "purpose": purpose,
                "description": desc,
                "event_date": ev_date_str,
                "days_left": days_left,
                "days_str": days_str,
                "position_desc": pos_desc,
                "has_holding": h_qty > 0,
                "has_fno": has_fno,
                "fno_alert": fno_alert,
            })

        results.sort(key=lambda x: (x["event_date"], x["symbol"]))
        return results
    except Exception as e:
        logger.error(f"[get_upcoming_corporate_events_for_user] Fatal error: {e}", exc_info=True)
        return []
    finally:
        db.close()


def get_upcoming_events_map_for_symbols(symbols: list[str], days: int = 30) -> dict[str, list[dict]]:
    """
    Returns a mapping of UPPERCASE symbol -> list of upcoming corporate events within `days`.
    Each event contains:
      - symbol: str
      - event_type: str ("RESULTS", "DIVIDEND", "SPLIT", "BONUS", "BUYBACK", etc.)
      - purpose: str
      - event_date: str (YYYY-MM-DD)
      - days_left: int
      - badge: str (e.g. '⚠️ Results in 3d', '💰 Div ₹1.50 (13-Nov)')
      - alert: str
      - dividend_amount: float
      - buyback_price: float
    """
    if not symbols:
        return {}
    clean_syms = list({str(s).strip().upper() for s in symbols if s})
    if not clean_syms:
        return {}
    
    today = date.today()
    max_date = today + timedelta(days=days)
    db = SessionLocal()
    try:
        _ensure_upcoming_events_table(db)
        placeholders = ",".join([f":s{i}" for i in range(len(clean_syms))])
        params = {f"s{i}": s for i, s in enumerate(clean_syms)}
        params["start_d"] = today
        params["end_d"] = max_date
        
        rows = db.execute(text(f"""
            SELECT symbol, company_name, event_type, purpose, description, event_date
            FROM upcoming_corporate_events
            WHERE symbol IN ({placeholders})
              AND event_date BETWEEN :start_d AND :end_d
            ORDER BY event_date ASC
        """), params).fetchall()
        
        events_map: dict[str, list[dict]] = {}
        for r in rows:
            sym = str(r[0]).strip().upper()
            c_name = str(r[1] or sym)
            etype = str(r[2] or "OTHER").upper()
            purpose = str(r[3] or "")
            desc = str(r[4] or "")
            ev_date = r[5]
            
            if isinstance(ev_date, date):
                ev_date_obj = ev_date
            else:
                try:
                    ev_date_obj = datetime.strptime(str(ev_date)[:10], "%Y-%m-%d").date()
                except:
                    ev_date_obj = today
                    
            days_left = (ev_date_obj - today).days
            ev_date_str = ev_date_obj.strftime("%Y-%m-%d")
            
            div_amount = 0.0
            if etype == "DIVIDEND":
                matches = re.findall(r'(?:rs\.?|re\.?|₹)\s*([\d.]+)\s*(?:/-)?\s*per\s*share', purpose, re.I)
                if matches:
                    div_amount = sum(float(m) for m in matches)
                    
            buyback_price = 0.0
            if etype == "BUYBACK":
                m_bb = re.search(r'(?:Rs\.?|Re\.?|₹)\s*([\d,]+\.?\d*)\s*/?-?\s*(?:per\s*(?:equity\s*)?share)?', purpose, re.I)
                if m_bb:
                    try:
                        buyback_price = float(m_bb.group(1).replace(",", ""))
                    except:
                        pass
                        
            if etype == "RESULTS":
                badge_str = f"⚠️ Results in {days_left}d" if days_left > 1 else ("⚠️ Results Today" if days_left == 0 else "⚠️ Results Tomorrow")
                alert_str = "⚠️ High Volatility Expected (Earnings)"
            elif etype == "DIVIDEND":
                d_str = f" ₹{div_amount:.2f}" if div_amount > 0 else ""
                badge_str = f"💰 Div{d_str} ({ev_date_obj.strftime('%d-%b')})"
                alert_str = f"💰 Cash Dividend{d_str} (Record Date)"
            elif etype == "BUYBACK":
                bb_str = f" @ ₹{buyback_price:,.2f}" if buyback_price > 0 else ""
                badge_str = f"🎯 Buyback{bb_str} ({ev_date_obj.strftime('%d-%b')})"
                alert_str = f"🎯 Buyback Offer{bb_str}"
            elif etype in ("SPLIT", "BONUS"):
                badge_str = f"🔄 {etype.title()} ({ev_date_obj.strftime('%d-%b')})"
                alert_str = f"🔄 {etype.title()} (Recalibration)"
            else:
                badge_str = f"📢 {etype.title()} ({ev_date_obj.strftime('%d-%b')})"
                alert_str = f"📢 Corporate Event ({etype.title()})"
                
            ev_item = {
                "symbol": sym,
                "company_name": c_name,
                "event_type": etype,
                "purpose": purpose,
                "description": desc,
                "event_date": ev_date_str,
                "days_left": days_left,
                "badge": badge_str,
                "alert": alert_str,
                "dividend_amount": div_amount,
                "buyback_price": buyback_price
            }
            if sym not in events_map:
                events_map[sym] = []
            events_map[sym].append(ev_item)
            
        return events_map
    except Exception as e:
        logger.error(f"[get_upcoming_events_map_for_symbols] error: {e}")
        return {}
    finally:
        db.close()
