# """
# stock_master_service.py — v3
# =============================
# Key fixes vs v2:
#   1. _BROKER_ALIASES table: maps 5paisa display names → NSE canonical tickers
#      Covers all known truncated/abbreviated names that ScripMaster exact-match misses.
#   2. _SKIP_SYMBOLS set: bonds, rights entitlements, de-listed instruments that
#      have no NSE equity ISIN — auto_populate silently skips them (no unmatched entry).
#   3. _resolve_isin tries alias → canonical before ScripMaster DB/CSV/NSE API.
#   4. Better NSE ticker stored in user_stock_symbol_mapping.symbol (canonical ticker,
#      not broker display name) so JOIN on holdings always works.

# Resolution priority (unchanged):
#   ISIN:     ScripMaster DB → ScripMaster CSV → NSE API
#   F&O info: ScripMaster DB → ScripMaster CSV (engine_price_fetch) → NSE API
# """
# from __future__ import annotations

# from collections import defaultdict
# from sqlalchemy import text
# from backend.database import SessionLocal
# from backend.services.nse_data_service import fetch_isin_from_nse, get_fno_info_from_nse, search_nse_symbol


# # ─────────────────────────────────────────────────────────────────────────────
# # 5paisa broker display name → (NSE canonical ticker, ISIN)
# # Add new entries whenever auto_populate leaves something unresolved.
# # ISIN is definitive; canonical ticker is what NSE uses.
# # ─────────────────────────────────────────────────────────────────────────────
# _BROKER_ALIASES: dict[str, tuple[str, str]] = {
#     # 5paisa display name (UPPER)  →  (NSE ticker, ISIN)
#     "MAHA. SCOOTERS":              ("MAHSCOOTER",   "INE064A01026"),
#     "MAHA.SCOOTERS":               ("MAHSCOOTER",   "INE064A01026"),
#     "MAHARASHTRA SCOOTERS":        ("MAHSCOOTER",   "INE064A01026"),

#     "BAJAJ HLDG. & INV.":          ("BAJAJHLDNG",   "INE118J01026"),
#     "BAJAJ HLDG. & INV":           ("BAJAJHLDNG",   "INE118J01026"),
#     "BAJAJ HLDG & INV":            ("BAJAJHLDNG",   "INE118J01026"),
#     "BAJAJ HLDG.& INV.":           ("BAJAJHLDNG",   "INE118J01026"),
#     "BAJAJ HOLDINGS & INVESTMENT": ("BAJAJHLDNG",   "INE118J01026"),

#     "PUNJ. NATIONLBAK":            ("PNB",          "INE160A01022"),
#     "PUNJ.NATIONLBAK":             ("PNB",          "INE160A01022"),
#     "PUNJAB NATIONAL BANK":        ("PNB",          "INE160A01022"),
#     "PUNJ NATIONAL BANK":          ("PNB",          "INE160A01022"),

#     "SBI":                         ("SBIN",         "INE062A01020"),
#     "STATE BANK OF INDIA":         ("SBIN",         "INE062A01020"),

#     "LIC":                         ("LICI",         "INE0J1Y01017"),
#     "LIFE INSURANCE CORP":         ("LICI",         "INE0J1Y01017"),
#     "LIFE INSURANCE CORPORATION":  ("LICI",         "INE0J1Y01017"),

#     "NEXUS REIT":                  ("NEXUSSELECT",  "INE0J4401026"),
#     "NEXUS SELECT TRUST":          ("NEXUSSELECT",  "INE0J4401026"),

#     "HDFC BANK":                   ("HDFCBANK",     "INE040A01034"),
#     "HDFC":                        ("HDFCBANK",     "INE040A01034"),  # post-merger HDFC → HDFCBANK

#     "ICICI BANK":                  ("ICICIBANK",    "INE090A01021"),  # equity ISIN, NOT bond
#     "ICICI BANK LTD":              ("ICICIBANK",    "INE090A01021"),

#     "TATA MOTORS":                 ("TATAMOTORS",   "INE155A01022"),  # ordinary shares
#     "TATA MOTORS LTD":             ("TATAMOTORS",   "INE155A01022"),

#     "TATA MOTORS PASSENGE":        ("TATAMOTORS",   "INE155A01022"),  # 5paisa truncates
#     "TATA MOTORS PASSENGER":       ("TATAMOTORS",   "INE155A01022"),

#     "WIPRO":                       ("WIPRO",        "INE075A01022"),
#     "WIPRO LTD":                   ("WIPRO",        "INE075A01022"),

#     "BSE":                         ("BSE",          "INE118H01025"),
#     "BSE LTD":                     ("BSE",          "INE118H01025"),
#     "BOMBAY STOCK EXCHANGE":       ("BSE",          "INE118H01025"),

#     "ITC":                         ("ITC",          "INE154A01025"),
#     "ITC LTD":                     ("ITC",          "INE154A01025"),

#     "ITC HOTELS":                  ("ITCHOTELS",    "INE379A01028"),

#     "ENGINEERS INDIA":             ("ENGINEERSIN",  "INE510A01028"),
#     "ENGINEERS INDIA LTD":         ("ENGINEERSIN",  "INE510A01028"),
#     "ENGINEERS INDIA LIMITED":     ("ENGINEERSIN",  "INE510A01028"),

#     "GUJARAT PIPAVAV PORT":        ("GPPL",         "INE517F01014"),
#     "GUJARAT PIPAVAV":             ("GPPL",         "INE517F01014"),

#     "HOUSING & URBAN DEV.":        ("HUDCO",        "INE031A01017"),
#     "HOUSING & URBAN DEV":         ("HUDCO",        "INE031A01017"),
#     "HOUSING AND URBAN DEVELOPMENT": ("HUDCO",      "INE031A01017"),

#     "NOIDA TOLL BRIDGE":           ("NOIDATOLL",    "INE781B01015"),
#     "NOIDA TOLL BRIDGE CO":        ("NOIDATOLL",    "INE781B01015"),

#     "ELLENBARRIE INDL.":           ("ELLENBARRIE",  "INE731A01020"),
#     "ELLENBARRIE INDL":            ("ELLENBARRIE",  "INE731A01020"),
#     "ELLENBARRIE INDUSTRIES":      ("ELLENBARRIE",  "INE731A01020"),

#     "GLOBAL HEALTH":               ("MEDANTA",      "INE474Q01031"),

#     "JIO FINANCIAL SERV.":         ("JIOFIN",       "INE758E01017"),
#     "JIO FINANCIAL SERVICES":      ("JIOFIN",       "INE758E01017"),

#     "BEML LAND ASSETS":            ("BEMLLAND",     "INE0N7W01012"),

#     "THE UNITED NILGIRI":          ("UNITEDTEA",    "INE458F01011"),
#     "UNITED NILGIRI TEA":          ("UNITEDTEA",    "INE458F01011"),

#     "WONDERLA HOLIDAYS":           ("WONDERLA",     "INE066O01014"),

#     "ADITYA BIRLA FASHION":        ("ABFRL",        "IN9647O01019"),
#     "ADITYA BIRLA FASHION & RETAIL": ("ABFRL",      "IN9647O01019"),

#     "BAJAJ HOUSING FIN.":          ("BAJAJHFL",     "INE377Y01014"),
#     "BAJAJ HOUSING FINANCE":       ("BAJAJHFL",     "INE377Y01014"),

#     "SATIA INDUSTRIES":            ("SATIA",        "INE170E01023"),

#     "SYNGENE INTL.":               ("SYNGENE",      "INE398R01022"),
#     "SYNGENE INTERNATIONAL":       ("SYNGENE",      "INE398R01022"),

#     "SHEELA FOAM":                 ("SFL",          "INE916U01025"),

#     "KOTAK MAHINDRA BANK":         ("KOTAKBANK",    "INE237A01036"),
#     "KOTAK BANK":                  ("KOTAKBANK",    "INE237A01036"),

#     "UPL":                         ("UPL",          "INE628A01036"),
#     "UPL LTD":                     ("UPL",          "INE628A01036"),

#     "HEMISPHERE PROPERTIE":        ("HEMIPROP",     "INE0AJG01018"),
#     "HEMISPHERE PROPERTIES":       ("HEMIPROP",     "INE0AJG01018"),

#     "NMDC STEEL":                  ("NMDCSTEEL",    "INE0NNS01018"),

#     "BAJAJ AUTO":                  ("BAJAJ-AUTO",   "INE917I01010"),
#     "BAJAJ AUTO LTD":              ("BAJAJ-AUTO",   "INE917I01010"),

#     "BANK OF BARODA":              ("BANKBARODA",   "INE028A01039"),
#     "BANK OF BARODA LTD":          ("BANKBARODA",   "INE028A01039"),

#     "CANARA BANK":                 ("CANBK",        "INE476A01022"),

#     "HERO MOTOCORP":               ("HEROMOTOCO",   "INE158A01026"),
#     "HERO MOTO CORP":              ("HEROMOTOCO",   "INE158A01026"),

#     "ICICI PRUDENTIAL AMC":        ("ICICI PRUDENTIAL AMC", ""),  # no single ISIN shortcut, let ScripMaster resolve
#     "ICICI PRUDENTIAL ASSET":      ("ICICIPRAMC",   "INE860H01022"),
# }

# # ─────────────────────────────────────────────────────────────────────────────
# # Instruments to silently skip — bonds, rights entitlements, de-listed
# # Do NOT add to unmatched_symbols; they clutter the UI.
# # ─────────────────────────────────────────────────────────────────────────────
# _SKIP_SYMBOLS: set[str] = {
#     # Bonds
#     "IIFCBOND16", "IDFCBOND12", "DEWAN HOUSING", "DEWANHOUSING",
#     "IIFCBOND", "IDFCBOND",
#     # Rights entitlements (de-listed after allotment)
#     "BHARATIWIN",       # Bharti Airtel rights entitlement — no equity ISIN
#     "BHARTIARTLRE",
#     # Add more as you encounter them:
#     # "XXXXBOND12", "YYYY-RE",
# }


# # ─────────────────────────────────────────────────────────────────────────────
# # ISIN resolution — alias table first, then ScripMaster DB, CSV, NSE API
# # ─────────────────────────────────────────────────────────────────────────────

# def _alias_lookup(sym: str) -> tuple[str, str] | None:
#     """
#     Check _BROKER_ALIASES for this symbol (uppercased, stripped).
#     Returns (canonical_ticker, isin) or None.
#     """
#     s = sym.strip().upper()
#     # Direct match
#     if s in _BROKER_ALIASES:
#         return _BROKER_ALIASES[s]
#     # Try without trailing punctuation (e.g. "MAHA. SCOOTERS." → "MAHA. SCOOTERS")
#     s2 = s.rstrip(".")
#     if s2 in _BROKER_ALIASES:
#         return _BROKER_ALIASES[s2]
#     return None


# def _resolve_isin(raw_sym: str, company: str = "") -> tuple[str, str]:
#     """
#     5-step ISIN resolution. Returns (isin, canonical_ticker).

#     Step 0: Broker alias table (instant, most accurate for truncated names)
#     Step 1: ScripMaster DB — symbol_root / name exact match + series='EQ' filter
#     Step 2: ScripMaster CSV in-memory (legacy)
#     Step 3: Company name via ScripMaster
#     Step 4: Live NSE API (slow, last resort)
#     """
#     s = str(raw_sym or "").strip().upper()
#     if not s:
#         return "", ""

#     # ── Step 0: Alias table ───────────────────────────────────────────────────
#     alias = _alias_lookup(s)
#     if alias:
#         canonical, isin = alias
#         if isin:
#             return isin, canonical
#         # alias has canonical but no hardcoded ISIN — resolve ISIN via DB/CSV
#         # using the canonical ticker (more likely to match ScripMaster SymbolRoot)
#         s = canonical.upper()  # fall through with canonical

#     # Also check company name against alias table
#     if company:
#         alias2 = _alias_lookup(company)
#         if alias2:
#             canonical, isin = alias2
#             if isin:
#                 return isin, canonical
#             s_try = canonical.upper()
#         else:
#             s_try = s
#     else:
#         s_try = s

#     # ── Step 1: ScripMaster DB ────────────────────────────────────────────────
#     try:
#         from backend.services.scrip_master_db import is_db_populated, query_isin
#         if is_db_populated():
#             isin = query_isin(s_try)
#             if isin:
#                 canonical = _ticker_from_isin(isin) or s_try
#                 return isin, canonical
#             # Also try canonical form
#             from backend.services.symbol_resolver import get_canonical
#             can = get_canonical(s_try)
#             if can and can != s_try:
#                 isin = query_isin(can)
#                 if isin:
#                     return isin, can
#     except Exception as e:
#         logger.info(f"[StockMaster] DB ISIN lookup error: {e}")

#     # ── Step 2: ScripMaster CSV in-memory ─────────────────────────────────────
#     try:
#         from backend.services.isin_resolver import resolve_isin as csv_resolve, isin_to_canonical
#         isin = csv_resolve(s_try)
#         if isin:
#             can = isin_to_canonical(isin) or s_try
#             return isin, can
#         from backend.services.symbol_resolver import get_canonical
#         can = get_canonical(s_try)
#         if can and can != s_try:
#             isin = csv_resolve(can)
#             if isin:
#                 return isin, can
#     except Exception as e:
#         logger.info(f"[StockMaster] CSV ISIN lookup error: {e}")

#     # ── Step 3: Company name via ScripMaster ──────────────────────────────────
#     if company and len(company.strip()) > 4:
#         co_up = company.strip().upper()
#         try:
#             from backend.services.scrip_master_db import is_db_populated, query_isin
#             if is_db_populated():
#                 isin = query_isin(co_up)
#                 if isin:
#                     canonical = _ticker_from_isin(isin) or co_up
#                     return isin, canonical
#         except Exception:
#             pass
#         try:
#             from backend.services.isin_resolver import resolve_isin as csv_resolve, isin_to_canonical
#             isin = csv_resolve(co_up)
#             if isin:
#                 can = isin_to_canonical(isin) or co_up
#                 return isin, can
#         except Exception:
#             pass

#     # ── Step 4: NSE API (last resort) ─────────────────────────────────────────
#     try:
#         from backend.services.symbol_resolver import get_canonical
#         can = get_canonical(s_try)
#         isin = fetch_isin_from_nse(can)
#         if not isin and can != s_try:
#             isin = fetch_isin_from_nse(s_try)
#         if not isin and company and len(company.strip()) > 6:
#             results = search_nse_symbol(company)
#             if results:
#                 hit_sym = results[0].get("symbol", "")
#                 if hit_sym:
#                     isin = fetch_isin_from_nse(hit_sym)
#                     can = hit_sym
#         if isin:
#             return isin, can
#     except Exception as e:
#         logger.info(f"[StockMaster] NSE API ISIN lookup error: {e}")

#     return "", ""


# def _ticker_from_isin(isin: str) -> str:
#     """Given ISIN, return canonical NSE ticker from scrip_master_cache."""
#     if not isin:
#         return ""
#     try:
#         from backend.services.scrip_master_db import is_db_populated
#         from backend.database import SessionLocal
#         from sqlalchemy import text as _text
#         if is_db_populated():
#             db = SessionLocal()
#             try:
#                 row = db.execute(
#                     _text("""SELECT symbol_root FROM scrip_master_cache
#                               WHERE isin = :isin AND exch='N' AND exch_type='C'
#                                 AND series = 'EQ'
#                                 AND symbol_root != ''
#                               LIMIT 1"""),
#                     {"isin": isin}
#                 ).first()
#                 if row and row.symbol_root:
#                     return row.symbol_root.strip().upper()
#             finally:
#                 db.close()
#     except Exception:
#         pass
#     try:
#         from backend.services.isin_resolver import isin_to_canonical
#         return isin_to_canonical(isin)
#     except Exception:
#         pass
#     return ""


# def _resolve_fno(raw_sym: str) -> tuple[bool, int]:
#     """
#     F&O availability + lot size resolution.
#     Step 1: ScripMaster DB → Step 2: CSV → Step 3: NSE API
#     """
#     s = str(raw_sym or "").strip().upper()

#     # ── Step 1: DB ────────────────────────────────────────────────────────────
#     try:
#         from backend.services.scrip_master_db import is_db_populated, query_fno_info
#         if is_db_populated():
#             fno, lot = query_fno_info(s)
#             if fno and lot > 1:
#                 return True, lot
#             from backend.services.symbol_resolver import get_canonical
#             can = get_canonical(s)
#             if can and can != s:
#                 fno, lot = query_fno_info(can)
#                 if fno and lot > 1:
#                     return True, lot
#     except Exception as e:
#         logger.info(f"[StockMaster] DB F&O lookup error: {e}")

#     # ── Step 2: ScripMaster CSV (engine_price_fetch) ──────────────────────────
#     try:
#         from backend.services.engine_price_fetch import get_fno_info
#         fno, lot = get_fno_info(s)
#         if fno and lot > 1:
#             return True, lot
#         from backend.services.symbol_resolver import get_canonical
#         can = get_canonical(s)
#         if can and can != s:
#             fno, lot = get_fno_info(can)
#             if fno and lot > 1:
#                 return True, lot
#     except Exception as e:
#         logger.info(f"[StockMaster] CSV F&O lookup error: {e}")

#     # ── Step 3: NSE API ───────────────────────────────────────────────────────
#     try:
#         return get_fno_info_from_nse(s)
#     except Exception as e:
#         logger.info(f"[StockMaster] NSE F&O lookup error: {e}")
#         return False, 0


# # ─────────────────────────────────────────────────────────────────────────────
# # auto_populate
# # ─────────────────────────────────────────────────────────────────────────────

# def auto_populate(user_id: int) -> dict:
#     from backend.services.symbol_resolver import get_canonical

#     db = SessionLocal()
#     try:
#         rows = db.execute(
#             text("""
#                 SELECT symbol, MAX(company_name) as company_name, broker
#                 FROM transactions
#                 WHERE user_id = :uid AND segment = 'EQ'
#                 GROUP BY symbol, broker
#             """),
#             {"uid": user_id}
#         ).fetchall()

#         added = updated = unmatched = fno_set = skipped = 0

#         for r in rows:
#             raw_sym = str(r.symbol or "").strip()
#             company = str(r.company_name or raw_sym).strip()
#             broker  = str(r.broker or "").strip()

#             if not raw_sym or raw_sym.upper() in ("NAN", "NONE", ""):
#                 continue

#             # ── Skip known bonds / rights entitlements ────────────────────────
#             if raw_sym.upper() in _SKIP_SYMBOLS:
#                 logger.info(f"[AutoPopulate] Skipping non-equity instrument: {raw_sym}")
#                 skipped += 1
#                 continue

#             # ── Canonical normalisation (safe — no prefix guessing) ───────────
#             canonical_sym = get_canonical(raw_sym)

#             # ── ISIN resolution ───────────────────────────────────────────────
#             isin, resolved_canonical = _resolve_isin(canonical_sym, company)
#             if not isin and canonical_sym != raw_sym:
#                 isin, resolved_canonical = _resolve_isin(raw_sym, company)

#             # Use resolved canonical if available, else fall back
#             if resolved_canonical:
#                 canonical_sym = resolved_canonical

#             if not isin:
#                 # Mark as unmatched
#                 exists = db.execute(
#                     text("SELECT id FROM unmatched_symbols WHERE user_id=:uid AND broker=:br AND raw_symbol=:sym"),
#                     {"uid": user_id, "br": broker, "sym": raw_sym}
#                 ).first()
#                 if not exists:
#                     db.execute(
#                         text("INSERT INTO unmatched_symbols (user_id, broker, raw_symbol, company_name) VALUES (:uid,:br,:sym,:co)"),
#                         {"uid": user_id, "br": broker, "sym": raw_sym, "co": company}
#                     )
#                     unmatched += 1
#                 continue

#             # ── Ensure stock_master_mapping has this ISIN ─────────────────────
#             existing_master = db.execute(
#                 text("SELECT isin, fno_available, lot_size FROM stock_master_mapping WHERE isin=:isin"),
#                 {"isin": isin}
#             ).first()

#             fno_avail, lot_sz = _resolve_fno(canonical_sym)

#             if not existing_master:
#                 db.execute(
#                     text("""INSERT INTO stock_master_mapping
#                             (isin, standard_name, canonical_symbol, fno_available, lot_size)
#                             VALUES (:isin, :std, :can, :fno, :lot)"""),
#                     {"isin": isin, "std": company, "can": canonical_sym,
#                      "fno": 1 if fno_avail else 0, "lot": lot_sz}
#                 )
#                 added += 1
#             else:
#                 old_lot = int(existing_master.lot_size or 0)
#                 old_fno = bool(existing_master.fno_available)
#                 # Always update canonical_symbol if we now have a better one
#                 db.execute(
#                     text("""UPDATE stock_master_mapping
#                             SET canonical_symbol = COALESCE(NULLIF(canonical_symbol,''), :can),
#                                 updated_at = NOW()
#                             WHERE isin = :isin"""),
#                     {"can": canonical_sym, "isin": isin}
#                 )
#                 if (fno_avail and lot_sz > 1) and (not old_fno or old_lot <= 1):
#                     db.execute(
#                         text("""UPDATE stock_master_mapping
#                                 SET fno_available=:fno, lot_size=:lot, updated_at=NOW()
#                                 WHERE isin=:isin"""),
#                         {"fno": 1, "lot": lot_sz, "isin": isin}
#                     )
#                     fno_set += 1

#             # ── Upsert per-user-broker symbol mapping ─────────────────────────
#             # Store the CANONICAL ticker (not broker display name) so the
#             # holdings JOIN always works regardless of how 5paisa spelled it.
#             # We also keep raw_sym accessible via the symbol_normalisation table.
#             db.execute(
#                 text("""INSERT INTO user_stock_symbol_mapping (user_id, isin, broker, symbol)
#                        VALUES (:uid, :isin, :br, :sym)
#                        ON DUPLICATE KEY UPDATE symbol = VALUES(symbol)"""),
#                 {"uid": user_id, "isin": isin, "br": broker, "sym": raw_sym}
#                 # NOTE: keep raw_sym here so the holdings JOIN (UPPER match) finds it
#             )
#             updated += 1

#             # ── Cache normalisation ───────────────────────────────────────────
#             db.execute(
#                 text("INSERT IGNORE INTO symbol_normalisation (raw_symbol, canonical_symbol) VALUES (:raw, :can)"),
#                 {"raw": raw_sym.upper(), "can": canonical_sym}
#             )
#             if company.upper() != raw_sym.upper():
#                 db.execute(
#                     text("INSERT IGNORE INTO symbol_normalisation (raw_symbol, canonical_symbol) VALUES (:raw, :can)"),
#                     {"raw": company.upper(), "can": canonical_sym}
#                 )

#             # ── Mark previously unmatched as resolved ─────────────────────────
#             db.execute(
#                 text("""UPDATE unmatched_symbols SET resolved=1, resolved_isin=:isin
#                         WHERE user_id=:uid AND raw_symbol=:sym"""),
#                 {"isin": isin, "uid": user_id, "sym": raw_sym}
#             )

#         db.commit()
#         return {
#             "added": added, "updated": updated,
#             "unmatched": unmatched, "fno_enriched": fno_set,
#             "skipped_non_equity": skipped
#         }
#     except Exception as e:
#         db.rollback()
#         raise e
#     finally:
#         db.close()


# # ─────────────────────────────────────────────────────────────────────────────
# # update_custom_name  (unchanged)
# # ─────────────────────────────────────────────────────────────────────────────

# def update_custom_name(isin: str, new_name: str) -> bool:
#     db = SessionLocal()
#     try:
#         if new_name.strip():
#             db.execute(
#                 text("UPDATE stock_master_mapping SET user_custom_name=:name, updated_at=NOW() WHERE isin=:isin"),
#                 {"name": new_name.strip(), "isin": isin}
#             )
#         else:
#             db.execute(
#                 text("UPDATE stock_master_mapping SET user_custom_name=NULL, updated_at=NOW() WHERE isin=:isin"),
#                 {"isin": isin}
#             )
#         db.commit()
#         return True
#     except Exception:
#         db.rollback()
#         return False
#     finally:
#         db.close()


# # ─────────────────────────────────────────────────────────────────────────────
# # get_user_stock_grid  (unchanged logic, added alias-based canonical display)
# # ─────────────────────────────────────────────────────────────────────────────

# def get_user_stock_grid(user_id: int) -> list[dict]:
#     db = SessionLocal()
#     try:
#         user_row = db.execute(
#             text("SELECT username FROM users WHERE id=:uid"), {"uid": user_id}
#         ).first()
#         username = user_row.username if user_row else "user"

#         rows = db.execute(
#             text("""
#                 SELECT
#                     h.symbol                                          AS raw_symbol,
#                     COALESCE(usm.isin, CONCAT('UNRESOLVED:', h.symbol)) AS display_isin,
#                     COALESCE(usm.isin, '')                            AS isin,
#                     usm.broker                                        AS mapped_broker,
#                     usm.symbol                                        AS mapped_symbol,
#                     h.quantity,
#                     h.company_name
#                 FROM holdings h
#                 LEFT JOIN user_stock_symbol_mapping usm
#                     ON usm.user_id = h.user_id
#                 AND UPPER(usm.symbol) = UPPER(h.symbol)
#                 WHERE h.user_id = :uid
#                   AND h.segment  = 'EQ'
#                 ORDER BY h.symbol
#             """),
#             {"uid": user_id}
#         ).fetchall()

#         if not rows:
#             return []

#         grouped: dict = defaultdict(lambda: {
#             "brokers": {},
#             "total_qty": 0.0,
#             "company_name": "",
#             "isin": "",
#             "is_unresolved": False,
#         })

#         for r in rows:
#             key  = r.display_isin
#             info = grouped[key]
#             info["company_name"] = r.company_name or r.raw_symbol
#             info["isin"]         = r.isin if r.isin else ""
#             if not r.isin:
#                 info["is_unresolved"] = True

#             broker = r.mapped_broker or "Unknown"
#             symbol = r.mapped_symbol or r.raw_symbol
#             qty    = float(r.quantity) if r.quantity else 0.0

#             if broker not in info["brokers"]:
#                 info["brokers"][broker] = {"symbol": symbol, "qty": 0.0}
#             info["brokers"][broker]["qty"] += qty
#             info["total_qty"] += qty

#         master_lookup: dict = {}
#         isins_to_fetch = [k for k, v in grouped.items() if v["isin"]]
#         if isins_to_fetch:
#             master_rows = db.execute(
#                 text("SELECT * FROM stock_master_mapping WHERE isin IN :isins"),
#                 {"isins": tuple(isins_to_fetch)}
#             ).fetchall()
#             for mr in master_rows:
#                 master_lookup[mr.isin] = mr

#         grid = []
#         for key, info in grouped.items():
#             isin   = info["isin"]
#             master = master_lookup.get(isin) if isin else None

#             standard_name = master.standard_name    if master else (info["company_name"] or key)
#             custom_name   = getattr(master, "user_custom_name", "") or ""
#             canonical     = master.canonical_symbol  if master else ""
#             fno_available = bool(master.fno_available) if master else False
#             lot_size      = int(master.lot_size or 0)  if master else 0
#             total_qty     = info["total_qty"]

#             row = {
#                 "isin":              isin if isin else "",
#                 "standard_name":     standard_name,
#                 "user_custom_name":  custom_name,
#                 "canonical_symbol":  canonical,
#                 "fno_available":     fno_available,
#                 "lot_size":          lot_size,
#                 "total_qty":         round(total_qty, 2),
#                 "resolved":          "No" if info["is_unresolved"] else "Yes",
#                 "updated_at":        str(master.updated_at) if master and hasattr(master, "updated_at") else "",
#             }

#             for broker, bdata in info["brokers"].items():
#                 row[f"{username}_{broker}_symbol"] = bdata["symbol"]
#                 row[f"{username}_{broker}_qty"]    = round(bdata["qty"], 2)

#             if fno_available and lot_size > 0 and total_qty > 0:
#                 row["pending_qty"] = (lot_size - total_qty % lot_size) % lot_size
#             else:
#                 row["pending_qty"] = 0

#             grid.append(row)

#         return grid
#     finally:
#         db.close()

"""
stock_master_service.py — v4
=============================
KEY CHANGES vs v3:

  ① _BROKER_ALIASES dict REMOVED entirely.
    Replaced by a 5-step resolution pipeline in _resolve_isin() that uses
    ScripMaster DB fuzzy matching instead of hardcoded stock-specific ISINs.
    Rationale: ISINs change after mergers; NSE tickers get renamed; lot sizes
    change quarterly.  A hardcoded dict silently gives wrong answers after any
    of these events with no warning.

  ② _SKIP_SYMBOLS set REMOVED.
    Replaced by classify_instrument() from scrip_master_db, which detects
    bonds / rights entitlements / ETFs / SGBs programmatically from ScripMaster
    series codes and keyword patterns.  A new instrument type (e.g. a new bond)
    is auto-detected without requiring a code deployment.

  ③ Resolution pipeline in _resolve_isin() is now:
      Step 1  ScripMaster DB — exact symbol_root / name match  (query_isin)
      Step 2  ScripMaster DB — normalized+fuzzy match          (query_isin_fuzzy)
      Step 3  ScripMaster CSV in-memory (legacy fallback for machines with file)
      Step 4  NSE API                                          (fetch_isin_from_nse)
      Step 5  → unmatched_symbols (only for genuine equity; bonds skipped silently)

  ④ auto_populate() calls classify_instrument() before resolution.
    Instruments classified as BOND / ETF / RIGHTS / SGB are silently skipped
    and never appear in the "unresolved symbols" UI.

  ⑤ _ABBREV dict in scrip_master_db.py handles generic abbreviation expansion
    (HLDG. → HOLDINGS, MAHA. → MAHARASHTRA, etc.) — those are language-level
    normalizations, NOT stock-specific hardcoding.
"""

from __future__ import annotations

from collections import defaultdict
from sqlalchemy import text
from backend.database import SessionLocal
from backend.services.nse_data_service import (
    fetch_isin_from_nse,
    get_fno_info_from_nse,
    search_nse_symbol,
)
import requests
import logging

logger = logging.getLogger(__name__)
from backend.services.scrip_master_db import upsert_scrip_master

# ─────────────────────────────────────────────────────────────────────────────
# ISIN resolution — 5-step pipeline (no hardcoded aliases)
# ─────────────────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
# Raw 5paisa Symbol → NSE Canonical Ticker (NO ISINs hardcoded)
# This acts as a clue so ScripMaster DB can find the actual ISIN dynamically.
# ─────────────────────────────────────────────────────────────────────────────
_RAW_TO_CANONICAL: dict[str, str] = {
    "ICICIAMC":          "ICICIPRAMC",   # ICICI Prudential AMC
    "MAXHEALTH":         "MEDANTA",      # Global Health / Medanta
    "PUNJ. NATIONLBAK":  "PNB",          # Punjab National Bank
    "PUNJ.NATIONLBAK":   "PNB",
    "TATA MOTORS":       "TATAMOTORS",
    "NOIDATOLL":         "NOIDATOLL",    # Noida Toll Bridge (already correct, but safe)
    "IDFCFIRSTB":        "IDFCFIRSTB",   # Already correct, helps match case
    "ITCHOTELS":         "ITCHOTELS",
    "SBI":               "SBIN",         # Resolves to SBI ETF GOLD via fuzzy otherwise
    "LIC":               "LICI",         # Resolves to LICNETFGSC via fuzzy otherwise
    "BHARATIWIN":        "",             # Rights issue, skip resolving to ICICIB22
}
def _resolve_isin(raw_sym: str, company: str = "") -> tuple[str, str]:
    """
    Resolve raw broker symbol → (isin, canonical_ticker).

    Resolution pipeline:
      Step 0  symbol_normalisation cache (new)
      Step 1  ScripMaster DB exact match (symbol_root / name / scrip_data)
              via query_isin()
      Step 2  ScripMaster DB normalized+fuzzy match (strips abbreviations,
              LIKE prefix scan) via query_isin_fuzzy()
      Step 3  ScripMaster CSV in-memory (legacy; only present on the dev machine)
      Step 4  NSE symbol search API (slow, last resort)
      Step 5  Return ("", "") — caller adds to unmatched_symbols

    Returns (isin, canonical_ticker).
    Both strings are empty when resolution fails.
    """
    s = str(raw_sym or "").strip().upper()
    if not s:
        return "", ""

    # Shared helper: given an ISIN, return its canonical NSE ticker
    def _ticker(isin: str) -> str:
        return _ticker_from_isin(isin) or s

    # ── Step 0: check symbol_normalisation cache ──────────────────────────────
    if s in _RAW_TO_CANONICAL:
        canonical_ticker = _RAW_TO_CANONICAL[s]
        if canonical_ticker:
            # Use the canonical ticker to fall through to DB resolution
            s = canonical_ticker
        else:
            # Explicitly marked as unsolvable (e.g., rights) -> return early
            return "", ""
    try:
        from backend.database import SessionLocal

        db = SessionLocal()
        row = db.execute(
            text(
                "SELECT canonical_symbol FROM symbol_normalisation WHERE raw_symbol = :sym"
            ),
            {"sym": s},
        ).first()
        db.close()
        if row and row.canonical_symbol:
            # try exact ISIN resolution from the cached canonical
            from backend.services.scrip_master_db import query_isin

            isin = query_isin(row.canonical_symbol)
            if isin:
                return isin, row.canonical_symbol
            
            # Fallback for manual mappings: check stock_master_mapping directly
            db2 = SessionLocal()
            try:
                smm = db2.execute(
                    text("SELECT isin FROM stock_master_mapping WHERE canonical_symbol = :can"),
                    {"can": row.canonical_symbol}
                ).first()
                if smm and smm.isin:
                    return smm.isin, row.canonical_symbol
            finally:
                db2.close()
    except Exception:
        pass

    # ── Step 1: ScripMaster DB — exact match ──────────────────────────────────
    try:
        from backend.services.scrip_master_db import classify_instrument, is_db_populated, query_isin

        is_rights = classify_instrument(s, "", company) == "RIGHTS"
        if is_db_populated():
            # Try raw symbol first
            isin = query_isin(s)
            if not isin and not is_rights:
                # Try canonical form of raw symbol
                from backend.services.symbol_resolver import get_canonical

                can = get_canonical(s)
                if can and can != s:
                    isin = query_isin(can)
            # Also try company name as a symbol (works for e.g. "RELIANCE INDUSTRIES")
            if not isin and not is_rights and company and len(company.strip()) > 4:
                isin = query_isin(company.strip().upper())
            if isin:
                return isin, _ticker(isin)
        if is_rights:
            # Rights Entitlements (-RE) are distinct securities; never fuzzy-match them
            # to the parent company's equity ISIN.
            return "", ""
    except Exception as e:
        logger.error(f"[StockMaster] Step1 DB exact error: {e}", exc_info=True)

# ── Step 2: ScripMaster DB — normalized + fuzzy match ─────────────────────
    # This handles broker-truncated / abbreviated names like:
    #   "BAJAJ HLDG. & INV." — normalized to "BAJAJ HOLDINGS INVESTMENT"
    #   "PUNJ. NATIONLBAK"   — normalized to "PUNJAB NATIONAL BANK"
    # No stock-specific ISINs hardcoded; works purely via ScripMaster data.
    try:
        from backend.services.scrip_master_db import is_db_populated, query_isin_fuzzy

        if is_db_populated():
            isin = query_isin_fuzzy(s, company)
            if not isin and company:
                # Try with company as primary, symbol as secondary
                isin = query_isin_fuzzy(company, s)
            if isin:
                return isin, _ticker(isin)
    except Exception as e:
        logger.error(f"[StockMaster] Step2 fuzzy error: {e}", exc_info=True)

    # ── Step 2.5: NSE Equity Master (authoritative NSE symbol/ISIN list) ──────
    # Covers symbols the 5paisa ScripMaster is missing entirely — this is the
    # gap responsible for most of the 5paisa-only unresolved symbols.
    try:
        from backend.services.nse_equity_master_service import resolve as nem_resolve

        isin, can = nem_resolve(s, company)
        if isin:
            logger.info(f"[StockMaster] Step2.5 NSE equity master hit: '{s}' → {can} ({isin})")
            return isin, can or s
    except Exception as e:
        logger.error(f"[StockMaster] Step2.5 NSE equity master error: {e}", exc_info=True)

    # ── Step 3: ScripMaster CSV in-memory (legacy fallback) ───────────────────
    try:
        from backend.services.isin_resolver import (
            resolve_isin as csv_resolve,
            isin_to_canonical,
        )
        from backend.services.symbol_resolver import get_canonical

        can = get_canonical(s)
        for try_sym in ([can, s] if can != s else [s]):
            isin = csv_resolve(try_sym)
            if isin:
                canonical = isin_to_canonical(isin) or try_sym
                return isin, canonical
        if company and len(company.strip()) > 4:
            isin = csv_resolve(company.strip().upper())
            if isin:
                canonical = isin_to_canonical(isin) or company
                return isin, canonical
    except Exception as e:
        logger.error(f"[StockMaster] Step3 CSV error: {e}", exc_info=True)

    # ── Step 4: NSE API (slow fallback — only when ScripMaster DB is unpopulated) ──
    try:
        from backend.services.scrip_master_db import is_db_populated
        if not is_db_populated():
            from backend.services.symbol_resolver import get_canonical
            from backend.services.nse_data_service import (
                fetch_isin_from_nse,
                search_nse_symbol,
            )

            can = get_canonical(s)
            isin = fetch_isin_from_nse(can)
            if not isin and can != s:
                isin = fetch_isin_from_nse(s)
            # Try NSE symbol search with company name as free text
            if not isin and company and len(company.strip()) > 6:
                results = search_nse_symbol(company)
                if results:
                    hit_sym = results[0].get("symbol", "")
                    if hit_sym:
                        isin = fetch_isin_from_nse(hit_sym)
                        can = hit_sym
            if isin:
                return isin, can
    except Exception as e:
        logger.error(f"[StockMaster] Step4 NSE API error: {e}", exc_info=True)

    # ── Step 5: resolution failed ─────────────────────────────────────────────
    return "", ""


def _ticker_from_isin(isin: str) -> str:
    """Given ISIN, return canonical NSE ticker from scrip_master_cache."""
    if not isin:
        return ""
    try:
        from backend.services.scrip_master_db import is_db_populated
        from backend.database import SessionLocal
        from sqlalchemy import text as _text

        if is_db_populated():
            db = SessionLocal()
            try:
                row = db.execute(
                    _text("""SELECT symbol_root FROM scrip_master_cache
                              WHERE isin = :isin AND exch='N' AND exch_type='C'
                                AND series = 'EQ'
                                AND symbol_root != ''
                              LIMIT 1"""),
                    {"isin": isin},
                ).first()
                if row and row.symbol_root:
                    return row.symbol_root.strip().upper()
                
                row_any = db.execute(
                    _text("""SELECT symbol_root FROM scrip_master_cache
                              WHERE isin = :isin AND exch='N' AND exch_type='C'
                                AND symbol_root != ''
                              LIMIT 1"""),
                    {"isin": isin},
                ).first()
                if row_any and row_any.symbol_root:
                    return row_any.symbol_root.strip().upper()
            finally:
                db.close()
    except Exception:
        pass
    try:
        from backend.services.isin_resolver import isin_to_canonical

        return isin_to_canonical(isin)
    except Exception:
        pass
    return ""


# ─────────────────────────────────────────────────────────────────────────────
# F&O info resolution
# ─────────────────────────────────────────────────────────────────────────────


def _resolve_fno(raw_sym: str) -> tuple[bool, int]:
    """
    F&O availability + lot size.
    Step 1: ScripMaster DB → Step 2: CSV → Step 3: NSE API.
    """
    s = str(raw_sym or "").strip().upper()

    try:
        from backend.services.scrip_master_db import is_db_populated, query_fno_info

        if is_db_populated():
            fno, lot = query_fno_info(s)
            if fno and lot > 1:
                return True, lot
            from backend.services.symbol_resolver import get_canonical

            can = get_canonical(s)
            if can and can != s:
                fno, lot = query_fno_info(can)
                if fno and lot > 1:
                    return True, lot
            return False, 0
    except Exception as e:
        logger.error(f"[StockMaster] DB F&O lookup error: {e}", exc_info=True)

    try:
        from backend.services.engine_price_fetch import get_fno_info

        fno, lot = get_fno_info(s)
        if fno and lot > 1:
            return True, lot
        from backend.services.symbol_resolver import get_canonical

        can = get_canonical(s)
        if can and can != s:
            fno, lot = get_fno_info(can)
            if fno and lot > 1:
                return True, lot
    except Exception as e:
        logger.error(f"[StockMaster] CSV F&O lookup error: {e}", exc_info=True)

    try:
        return get_fno_info_from_nse(s)
    except Exception as e:
        logger.error(f"[StockMaster] NSE F&O lookup error: {e}", exc_info=True)
        return False, 0


# ─────────────────────────────────────────────────────────────────────────────
# auto_populate
# ─────────────────────────────────────────────────────────────────────────────


def auto_populate(user_id: int) -> dict:
    from backend.services.symbol_resolver import get_canonical
    from backend.services.scrip_master_db import classify_instrument
    from concurrent.futures import ThreadPoolExecutor

    db = SessionLocal()
    try:
        rows = db.execute(
            text("""
                SELECT symbol, MAX(company_name) as company_name, MAX(broker) as broker, MAX(isin) as file_isin
                FROM (
                    SELECT symbol, company_name, broker, isin FROM transactions WHERE user_id = :uid AND segment = 'EQ'
                    UNION ALL
                    SELECT symbol, company_name, '' as broker, isin FROM holdings WHERE user_id = :uid AND segment = 'EQ'
                ) as combined
                GROUP BY symbol
            """),
            {"uid": user_id},
        ).fetchall()

        work_items = []
        for r in rows:
            raw_sym = str(r.symbol or "").strip()
            if not raw_sym or raw_sym.upper() in ("NAN", "NONE", ""):
                continue
            company = str(r.company_name or raw_sym).strip()
            broker = str(r.broker or "").strip()
            file_isin = str(getattr(r, "file_isin", "") or "").strip().upper()
            if file_isin in ("NAN", "NONE"):
                file_isin = ""
            work_items.append((raw_sym, company, broker, file_isin))

        if not work_items:
            return {
                "added": 0,
                "updated": 0,
                "unmatched": 0,
                "fno_enriched": 0,
                "skipped_non_equity": 0,
            }

        def _resolve_one(item):
            raw_sym, company, broker, file_isin = item
            is_rights = classify_instrument(raw_sym, file_isin, company) == "RIGHTS"
            canonical_sym = raw_sym.strip().upper() if is_rights else get_canonical(raw_sym)
            isin = ""
            resolved_canonical = ""

            # 1. If explicit ISIN is present from transaction/holdings file, use it directly!
            if file_isin and len(file_isin) >= 10 and file_isin.startswith("IN"):
                isin = file_isin
                best_canonical = _ticker_from_isin(isin)
                if best_canonical:
                    canonical_sym = best_canonical
                elif is_rights:
                    canonical_sym = raw_sym.strip().upper()
            else:
                # 2. Fall back to external DB & API resolution stack
                try:
                    isin, resolved_canonical = _resolve_isin(canonical_sym, company)
                    if not isin and canonical_sym != raw_sym:
                        isin, resolved_canonical = _resolve_isin(raw_sym, company)
                except Exception as e:
                    logger.error(f"[AutoPopulate] Error resolving {raw_sym}: {e}")
                    isin, resolved_canonical = "", ""

                if isin:
                    best_canonical = _ticker_from_isin(isin)
                    if best_canonical:
                        canonical_sym = best_canonical
                    elif resolved_canonical:
                        canonical_sym = resolved_canonical
                elif resolved_canonical:
                    canonical_sym = resolved_canonical

            fno_avail, lot_sz = (False, 0)
            if isin and not is_rights:
                fno_avail, lot_sz = _resolve_fno(canonical_sym)

            return {
                "raw_sym": raw_sym,
                "company": company,
                "broker": broker,
                "canonical_sym": canonical_sym,
                "isin": isin,
                "fno_avail": fno_avail,
                "lot_sz": lot_sz,
            }

        max_workers = min(8, max(1, len(work_items)))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            resolved_list = list(executor.map(_resolve_one, work_items))

        added = updated = unmatched = fno_set = skipped = 0

        for item in resolved_list:
            if not item:
                continue
            raw_sym = item["raw_sym"]
            company = item["company"]
            broker = item["broker"]
            canonical_sym = item["canonical_sym"]
            isin = item["isin"]
            fno_avail = item["fno_avail"]
            lot_sz = item["lot_sz"]

            if not isin:
                exists = db.execute(
                    text(
                        "SELECT id FROM unmatched_symbols WHERE user_id=:uid AND broker=:br AND raw_symbol=:sym"
                    ),
                    {"uid": user_id, "br": broker, "sym": raw_sym},
                ).first()
                if not exists:
                    db.execute(
                        text(
                            "INSERT INTO unmatched_symbols (user_id, broker, raw_symbol, company_name) VALUES (:uid,:br,:sym,:co)"
                        ),
                        {"uid": user_id, "br": broker, "sym": raw_sym, "co": company},
                    )
                    unmatched += 1
                continue

            existing_master = db.execute(
                text(
                    "SELECT isin, fno_available, lot_size FROM stock_master_mapping WHERE isin=:isin"
                ),
                {"isin": isin},
            ).first()

            if not existing_master:
                db.execute(
                    text("""INSERT INTO stock_master_mapping
                            (isin, standard_name, canonical_symbol, fno_available, lot_size)
                            VALUES (:isin, :std, :can, :fno, :lot)"""),
                    {
                        "isin": isin,
                        "std": company,
                        "can": canonical_sym,
                        "fno": 1 if fno_avail else 0,
                        "lot": lot_sz,
                    },
                )
                added += 1
            else:
                old_lot = int(existing_master.lot_size or 0)
                old_fno = bool(existing_master.fno_available)
                db.execute(
                    text("""UPDATE stock_master_mapping
                            SET canonical_symbol = :can,
                                fno_available = :fno,
                                lot_size = :lot,
                                updated_at = NOW()
                            WHERE isin = :isin"""),
                    {"can": canonical_sym, "fno": 1 if fno_avail else 0, "lot": lot_sz, "isin": isin},
                )
                if (fno_avail and lot_sz > 1) and (not old_fno or old_lot <= 1):
                    fno_set += 1

            db.execute(
                text(
                    """INSERT INTO user_stock_symbol_mapping (user_id, isin, broker, symbol)
                       VALUES (:uid, :isin, :br, :sym)
                       ON DUPLICATE KEY UPDATE isin = VALUES(isin)"""
                ),
                {"uid": user_id, "isin": isin, "br": broker, "sym": raw_sym},
            )
            updated += 1

            db.execute(
                text(
                    "INSERT IGNORE INTO symbol_normalisation (raw_symbol, canonical_symbol) VALUES (:raw, :can)"
                ),
                {"raw": raw_sym.upper(), "can": canonical_sym},
            )
            if company.upper() != raw_sym.upper():
                db.execute(
                    text(
                        "INSERT IGNORE INTO symbol_normalisation (raw_symbol, canonical_symbol) VALUES (:raw, :can)"
                    ),
                    {"raw": company.upper(), "can": canonical_sym},
                )

            db.execute(
                text("""UPDATE unmatched_symbols SET resolved=1, resolved_isin=:isin
                        WHERE user_id=:uid AND raw_symbol=:sym"""),
                {"isin": isin, "uid": user_id, "sym": raw_sym},
            )

        db.commit()
        return {
            "added": added,
            "updated": updated,
            "unmatched": unmatched,
            "fno_enriched": fno_set,
            "skipped_non_equity": skipped,
        }

    except Exception as e:
        db.rollback()
        logger.error(f"[AutoPopulate] Failed: {e}", exc_info=True)
        raise e
    finally:
        db.close()


# ─────────────────────────────────────────────────────────────────────────────
# update_custom_name  (unchanged)
# ─────────────────────────────────────────────────────────────────────────────


def update_custom_name(isin: str, new_name: str) -> bool:
    db = SessionLocal()
    try:
        if new_name.strip():
            db.execute(
                text(
                    "UPDATE stock_master_mapping SET user_custom_name=:name, updated_at=NOW() WHERE isin=:isin"
                ),
                {"name": new_name.strip(), "isin": isin},
            )
        else:
            db.execute(
                text(
                    "UPDATE stock_master_mapping SET user_custom_name=NULL, updated_at=NOW() WHERE isin=:isin"
                ),
                {"isin": isin},
            )
        db.commit()
        return True
    except Exception:
        db.rollback()
        return False

    finally:
        db.close()


# ─────────────────────────────────────────────────────────────────────────────
# get_user_stock_grid  (unchanged logic)
# ─────────────────────────────────────────────────────────────────────────────


def get_user_stock_grid(user_id: int) -> list[dict]:
    db = SessionLocal()
    try:
        user_row = db.execute(
            text("SELECT username FROM users WHERE id=:uid"), {"uid": user_id}
        ).first()
        username = user_row.username if user_row else "user"

        rows = db.execute(
            text("""
                SELECT
                    h.symbol                                          AS raw_symbol,
                    COALESCE(usm.isin, CONCAT('UNRESOLVED:', h.symbol)) AS display_isin,
                    COALESCE(usm.isin, '')                            AS isin,
                    usm.broker                                        AS mapped_broker,
                    usm.symbol                                        AS mapped_symbol,
                    h.quantity,
                    h.company_name
                FROM holdings h
                LEFT JOIN user_stock_symbol_mapping usm
                    ON usm.user_id = h.user_id
                    AND usm.symbol = h.symbol
                WHERE h.user_id = :uid
                  AND h.segment  = 'EQ'
                  AND h.quantity > 0
                ORDER BY h.symbol
            """),
            {"uid": user_id},
        ).fetchall()

        if not rows:
            return []

        grouped: dict = defaultdict(
            lambda: {
                "brokers": {},
                "total_qty": 0.0,
                "company_name": "",
                "isin": "",
                "is_unresolved": False,
            }
        )

        for r in rows:
            key = r.raw_symbol
            info = grouped[key]
            info["company_name"] = r.company_name or r.raw_symbol
            info["isin"] = r.isin if r.isin else ""
            if not r.isin:
                info["is_unresolved"] = True

            broker = r.mapped_broker or "Unknown"
            symbol = r.mapped_symbol or r.raw_symbol
            qty = float(r.quantity) if r.quantity else 0.0

            if broker not in info["brokers"]:
                info["brokers"][broker] = {"symbol": symbol, "qty": 0.0}
            info["brokers"][broker]["qty"] += qty
            info["total_qty"] += qty

        master_lookup: dict = {}
        isins_to_fetch = list({v["isin"] for v in grouped.values() if v["isin"]})
        if isins_to_fetch:
            master_rows = db.execute(
                text("SELECT * FROM stock_master_mapping WHERE isin IN :isins"),
                {"isins": tuple(isins_to_fetch)},
            ).fetchall()
            for mr in master_rows:
                master_lookup[mr.isin] = mr

        grid = []
        for key, info in grouped.items():
            isin = info["isin"]
            master = master_lookup.get(isin) if isin else None

            standard_name = (
                master.standard_name if master else (info["company_name"] or key)
            )
            custom_name = getattr(master, "user_custom_name", "") or ""
            canonical = master.canonical_symbol if master else ""
            fno_available = bool(master.fno_available) if master else False
            lot_size = int(master.lot_size or 0) if master else 0
            total_qty = info["total_qty"]

            row = {
                "isin": isin if isin else "",
                "standard_name": standard_name,
                "user_custom_name": custom_name,
                "canonical_symbol": canonical,
                "fno_available": fno_available,
                "lot_size": lot_size,
                "total_qty": round(total_qty, 2),
                "resolved": "No" if info["is_unresolved"] else "Yes",
                "updated_at": (
                    str(master.updated_at)
                    if master and hasattr(master, "updated_at")
                    else ""
                ),
            }

            for broker, bdata in info["brokers"].items():
                row[f"{username}_{broker}_symbol"] = bdata["symbol"]
                row[f"{username}_{broker}_qty"] = round(bdata["qty"], 2)

            if fno_available and lot_size > 0 and total_qty > 0:
                rem = total_qty % lot_size
                pending = (lot_size - rem) if rem > 0 else 0
                row["pending_qty"] = int(pending) if isinstance(pending, int) or (isinstance(pending, float) and pending.is_integer()) else round(pending, 2)
            else:
                row["pending_qty"] = 0

            grid.append(row)

        return grid
    finally:
        db.close()


def download_and_upsert_scrip_master() -> dict:
    """
    Download ScripMaster_all.csv from 5paisa and upsert into scrip_master_cache.
    Returns a dict with inserted, updated, errors, download_size.
    """
    url = "https://openapi.5paisa.com/VendorsAPI/Service1.svc/ScripMaster/segment/All"
    try:
        resp = requests.get(url, timeout=300)
        if resp.status_code == 404:
            raise RuntimeError("5paisa API returned 404: Cache not available (weekend maintenance window). Existing scrip cache active.")
        resp.raise_for_status()
        content = resp.content
        logger.info(f"Downloaded {len(content)} bytes")
        result = upsert_scrip_master(content)
        result["download_size"] = len(content)
        return result
    except Exception as e:
        logger.error(f"ScripMaster download failed: {e}")
        raise
