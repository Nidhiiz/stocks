"""
Multi-Broker P&L Report Parser
==============================
Parses Broker P&L Reports (5paisa, Zerodha, IIFL, Generic) from Excel (.xls, .xlsx), HTML tables, or CSV files.

Supports:
  - Combined (Equity + F&O) reports with multiple sheets (e.g. 'Equity', 'FNO', 'F&O', 'PnlRealizedNew', 'PnlFoRealizedNew', etc.)
  - Single-segment reports (Equity Only or F&O Only) without crashing if sheets are absent
  - Engine fallbacks (openpyxl, xlrd, lxml HTML, CSV)
  - Segment filtering ('ALL', 'EQ', 'FNO')
"""

import io
import re
import logging
import pandas as pd
from backend.parsers.date_utils import to_iso_date

logger = logging.getLogger(__name__)


def _sf(val, default=0.0) -> float:
    """Safely converts string or numeric values to float."""
    try:
        s = str(val).replace(",", "").strip()
        if s.startswith("₹") or s.startswith("Rs"):
            s = re.sub(r"[^\d\.\-]", "", s)
        return float(s) if s not in ("", "nan", "None", "-", "null", "NoneType") else default
    except Exception:
        return default


def _parse_date_range(df_raw: pd.DataFrame) -> str:
    """Extract report date range from header rows (supports 5paisa, Zerodha, IIFL, Generic)."""
    if df_raw is None or df_raw.empty:
        return ""
    date_tok = r"(?:\d{1,2}[-/]\d{1,2}[-/]\d{2,4}|\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-\s]+[A-Za-z]{3,9}[-\s]+\d{2,4}|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})"
    for i in range(min(20, len(df_raw))):
        cells = [str(v).strip() for v in df_raw.iloc[i] if str(v).strip() not in ("", "nan", "None", "null")]
        if not cells:
            continue
        row_str = " ".join(cells)
        # 1. "From [:] <date1> To [:] <date2>"
        m = re.search(rf"\bfrom\s*:?\s*({date_tok})\s*(?:to|-|–)\s*:?\s*({date_tok})", row_str, re.I)
        if m:
            return f"{m.group(1).strip()} to {m.group(2).strip()}"
        # 2. "Period / Date [:] <date1> to/- <date2>"
        m2 = re.search(rf"(?:period|date(?:\s+range)?)\s*:?\s*({date_tok})\s*(?:to|-|–)\s*({date_tok})", row_str, re.I)
        if m2:
            return f"{m2.group(1).strip()} to {m2.group(2).strip()}"
        # 3. Standalone "<date1> to/- <date2>" anywhere in header
        m3 = re.search(rf"({date_tok})\s+(?:to|–)\s+({date_tok})", row_str, re.I)
        if m3:
            return f"{m3.group(1).strip()} to {m3.group(2).strip()}"
        # 4. Financial year header like "FY 2025-26" or "F.Y. 2025-2026"
        m4 = re.search(r"\bF\.?Y\.?\s*[:\-]?\s*(\d{4})\s*[-/]\s*(\d{2,4})\b", row_str, re.I)
        if m4:
            y1 = int(m4.group(1))
            y2_raw = m4.group(2)
            y2 = int(y2_raw) if len(y2_raw) == 4 else (y1 // 100) * 100 + int(y2_raw)
            if y2 < y1:
                y2 += 100
            return f"01/04/{y1} to 31/03/{y2}"
        # 5. Legacy single-token fallback
        m5 = re.search(r"from\s+(\S+)\s+[Tt]o\s+(\S+)", row_str)
        if m5 and m5.group(1) not in (":", "-") and m5.group(2) not in (":", "-"):
            return f"{m5.group(1)} to {m5.group(2)}"
    return ""


def _load_workbook_sheets(file_bytes: bytes) -> dict[str, pd.DataFrame]:
    """
    Loads all sheets from an Excel file, HTML table, or CSV into a dictionary of DataFrames.
    Tries openpyxl, xlrd, lxml HTML, and CSV.
    """
    sheets: dict[str, pd.DataFrame] = {}

    # Try Excel engines
    for engine in ("openpyxl", "xlrd"):
        try:
            xl = pd.ExcelFile(io.BytesIO(file_bytes), engine=engine)
            for name in xl.sheet_names:
                df = xl.parse(name, header=None)
                if not df.empty:
                    sheets[name] = df
            if sheets:
                return sheets
        except Exception:
            continue

    # Try HTML tables (common for broker .xls downloads)
    try:
        dfs = pd.read_html(io.BytesIO(file_bytes), flavor="lxml")
        for i, df in enumerate(dfs):
            if not df.empty:
                sheets[f"Sheet{i+1}"] = df
        if sheets:
            return sheets
    except Exception:
        pass

    # Try CSV
    try:
        df_csv = pd.read_csv(io.BytesIO(file_bytes), header=None)
        if not df_csv.empty:
            sheets["Sheet1"] = df_csv
    except Exception:
        pass

    return sheets


def _sheet_matches_patterns(name_lower: str, patterns: list[str]) -> bool:
    """Match sheet names while requiring token boundaries for short abbreviations like 'eq' and 'fo'."""
    for p in patterns:
        if len(p) <= 3 and p.replace("&", "").isalnum():
            if re.search(rf"(?:^|[^a-z0-9]){re.escape(p)}(?:[^a-z0-9]|$)", name_lower):
                return True
        elif p in name_lower:
            return True
    return False


def _has_upcoming_section(df_raw: pd.DataFrame, cur_pos: int, is_fno: bool = False) -> bool:
    """Return True if another P&L section banner or table header appears below cur_pos."""
    remaining = df_raw.iloc[cur_pos + 1 :]
    for _, r in remaining.iterrows():
        rs = " ".join(str(v).strip().lower() for v in r if str(v).strip().lower() not in ("", "nan", "none", "null"))
        if not rs:
            continue
        if is_fno:
            if any(k in rs for k in ("contract", "scrip name", "symbol")) and any(k in rs for k in ("qty", "quantity", "buy", "sell")):
                return True
        else:
            if _detect_section_term_hint(rs) and not any(k in rs for k in ("total", "sub total", "subtotal")):
                return True
            if any(k in rs for k in ("scrip name", "company name", "security name", "stock name")) and any(k in rs for k in ("qty", "quantity", "buy", "sell", "isin")):
                return True
    return False


def _find_matching_sheets(sheets: dict[str, pd.DataFrame], mode: str) -> list[tuple[str, pd.DataFrame, str]]:
    """
    Finds matching sheet(s) for Equity ('EQ') or F&O ('FNO').
    Returns list of (sheet_name, df, term_hint).
    Preserves single primary-sheet selection for 5paisa/Zerodha while also
    combining explicitly split STCG/LTCG/Intraday sheets (common in IIFL Capital Gain reports).
    """
    if not sheets:
        return []

    eq_patterns = [
        "equity", "eq", "cash", "tax pnl", "tax_pnl", "stocks", "tradebook",
        "pnlrealizednew", "capital gain", "realised", "realized", "stcg", "ltcg",
    ]
    fno_patterns = [
        "fno", "f&o", "fo", "futures", "options", "derivatives", "pnlforealizednew",
    ]
    patterns = eq_patterns if mode == "EQ" else fno_patterns
    other_patterns = fno_patterns if mode == "EQ" else eq_patterns

    # If workbook has explicitly split STCG / LTCG / Intraday Equity sheets (without a combined Equity sheet), collect them all
    if mode == "EQ":
        split_hits = []
        has_combined_eq = any(
            any(k in n.strip().lower() for k in ("equity", "pnlrealizednew", "tax pnl", "tax_pnl"))
            for n in sheets
        )
        if not has_combined_eq:
            for name, df in sheets.items():
                nl = name.strip().lower()
                if _sheet_matches_patterns(nl, fno_patterns) or "summary" in nl:
                    continue
                if "stcg" in nl or "short term" in nl:
                    split_hits.append((name, df, "STCG"))
                elif "ltcg" in nl or "long term" in nl:
                    split_hits.append((name, df, "LTCG"))
                elif "intraday" in nl or "speculative" in nl:
                    split_hits.append((name, df, "Intraday"))
            if len(split_hits) >= 2:
                return split_hits

    # 1. Sheet name keyword match (prefer detailed sheets over generic summary sheets)
    non_summary_hits = []
    summary_hits = []
    for name, df in sheets.items():
        name_lower = name.strip().lower()
        if mode == "EQ" and _sheet_matches_patterns(name_lower, fno_patterns) and not _sheet_matches_patterns(name_lower, ["equity", "eq", "cash"]):
            continue
        if _sheet_matches_patterns(name_lower, patterns):
            if "summary" in name_lower:
                summary_hits.append((name, df, "Combined"))
            else:
                non_summary_hits.append((name, df, "Combined"))
    if non_summary_hits:
        return [non_summary_hits[0]]
    if summary_hits:
        return [summary_hits[0]]

    # 2. Content inspection match
    for name, df in sheets.items():
        try:
            sample = " ".join([str(v) for v in df.values.flatten()[:300]]).lower()
            if mode == "EQ" and (
                "short term" in sample or "long term" in sample or "company name" in sample
                or "scrip name" in sample or "isin" in sample or "capital gain" in sample
            ):
                return [(name, df, "Combined")]
            if mode == "FNO" and (
                "brought forward" in sample or "contract name" in sample or "strike" in sample
                or "expiry" in sample or ":ce:" in sample or ":pe:" in sample or "pnlforealized" in sample
            ):
                return [(name, df, "Combined")]
        except Exception:
            continue

    # 3. Fallback for single-sheet workbook (only if sheet does not explicitly match the other segment)
    if len(sheets) == 1:
        k = list(sheets.keys())[0]
        name_lower = k.strip().lower()
        if _sheet_matches_patterns(name_lower, other_patterns):
            return []
        return [(k, sheets[k], "Combined")]

    return []


def _find_sheet(sheets: dict[str, pd.DataFrame], mode: str) -> tuple[str, pd.DataFrame]:
    """Finds the best matching sheet for Equity ('EQ') or F&O ('FNO')."""
    hits = _find_matching_sheets(sheets, mode)
    if hits:
        return hits[0][0], hits[0][1]
    return "", None


_PNL_HEADER_KEYWORDS = (
    "realized p", "realised p", "net p", "total p", "p&l", "p & l", "pnl",
    "total pl", "taxable pl", "taxable profit", "profit/loss", "profit / loss", "profit & loss",
    "profit and loss", "gain/loss", "gain / loss", "booked p", "booked pl",
    "capital gain", "net gain", "realized gain", "realised gain", "net profit",
    "total profit", "profit",
)


def _map_pl_columns(vals: list[str], is_fno: bool = False) -> dict:
    """Map header row strings to semantic column indices for Equity or F&O P&L sheets."""
    col_map: dict = {}
    sym_keys = (
        ("contract", "scrip name", "symbol", "underlying", "instrument")
        if is_fno
        else ("scrip name", "company name", "security name", "stock name", "symbol", "scrip", "particulars", "stock")
    )
    for c_idx, v in enumerate(vals):
        if not v or v in ("nan", "none", "null"):
            continue
        if any(k in v for k in sym_keys):
            if "sym" not in col_map or "contract" in v or "symbol" in v or "scrip name" in v or "company name" in v:
                col_map["sym"] = c_idx
        elif "charge" in v and "buy" in v:
            col_map["buy_chg"] = c_idx
        elif "charge" in v and "sell" in v:
            col_map["sell_chg"] = c_idx
        elif any(k in v for k in ("qty", "quantity")) and "open" not in v and "net qty" not in v:
            if "qty" not in col_map or v in ("qty", "quantity", "buy qty", "sell qty", "sold qty", "traded qty"):
                col_map["qty"] = c_idx
        elif any(k in v for k in ("buy val", "buy amt", "buy amount", "buy cost", "buy value", "purchase val", "purchase amt", "purchase value", "buy consideration")) and "open" not in v:
            if "buy_val" not in col_map or "buy val" in v or "buy value" in v or "buy amt" in v or "buy amount" in v:
                col_map["buy_val"] = c_idx
        elif any(k in v for k in ("buy rate", "buy price", "buy avg", "avg buy")) and "open" not in v:
            if "buy_rate" not in col_map:
                col_map["buy_rate"] = c_idx
        elif any(k in v for k in ("sell val", "sell amt", "sell amount", "sell value", "sale val", "sale amt", "sale value", "sell consideration")):
            if "sell_val" not in col_map or "sell val" in v or "sell value" in v or "sell amt" in v or "sell amount" in v:
                col_map["sell_val"] = c_idx
        elif any(k in v for k in ("sell rate", "sell price", "sell avg", "avg sell")):
            if "sell_rate" not in col_map:
                col_map["sell_rate"] = c_idx
        elif ("short term" in v or "stcg" in v) and "tax" not in v:
            if "st" not in col_map or "gain" in v or "p&l" in v or "pnl" in v or "pl" in v:
                col_map["st"] = c_idx
        elif ("long term" in v or "ltcg" in v) and "tax" not in v:
            if "lt" not in col_map or "gain" in v or "p&l" in v or "pnl" in v or "pl" in v:
                col_map["lt"] = c_idx
        elif "brought fwd" in v or "brought forward" in v:
            col_map["bf"] = c_idx
        elif "intraday" in v or "speculative" in v:
            col_map["intra"] = c_idx
        elif "buyback" in v or "buy back" in v:
            col_map["buyback"] = c_idx
        elif "isin" in v:
            col_map["isin"] = c_idx
        elif "segment" in v or "exchange" in v:
            if "seg" not in col_map:
                col_map["seg"] = c_idx
        elif (
            v == "total"
            or (
                "unrealized" not in v
                and "unrealised" not in v
                and "pct" not in v
                and "%" not in v
                and any(k in v for k in _PNL_HEADER_KEYWORDS)
            )
        ):
            if "total" not in col_map or v == "total" or "realized p" in v or "realised p" in v or "net p" in v or "booked" in v:
                col_map["total"] = c_idx
    if "buy_val" in col_map:
        col_map["buy"] = col_map["buy_val"]
    elif "buy_rate" in col_map:
        col_map["buy"] = col_map["buy_rate"]
    if "sell_val" in col_map:
        col_map["sell"] = col_map["sell_val"]
    elif "sell_rate" in col_map:
        col_map["sell"] = col_map["sell_rate"]
    return col_map


_SUBHEADER_TOKENS = ("short term", "long term", "intraday", "buyback", "buy back", "brought forward", "brought fwd", "stcg", "ltcg")


def _find_pl_header(df_raw: pd.DataFrame, is_fno: bool = False) -> tuple[int | None, dict, str, int]:
    """
    Locate header row(s) and column map. Handles 2-row merged headers
    (e.g. 5paisa .xls 'Realized Gain/Loss' over 'Short Term | Long Term | Intraday | BuyBack').
    Returns (header_idx, col_map, initial_section_term, start_row).
    """
    section_term = "Combined"
    sym_banners = ("contract", "scrip name", "symbol", "underlying", "instrument") if is_fno else ("scrip name", "company", "symbol", "scrip", "particulars", "stock")
    num_keys = ("qty", "buy", "sell", "total", "bf", "intra") if is_fno else ("qty", "buy", "sell", "total", "st", "lt", "intra")

    def _merge_if_two_row(idx: int, vals: list[str], base_map: dict) -> tuple[dict, int]:
        sym_col = base_map.get("sym", 0)
        if idx + 1 < len(df_raw):
            next_vals = [str(v).strip().lower() for v in df_raw.iloc[idx + 1]]
            next_sym = next_vals[sym_col] if sym_col < len(next_vals) else ""
            next_str = " ".join(v for v in next_vals if v not in ("", "nan", "none", "null"))
            if next_sym in ("", "nan", "none", "null") and any(tok in next_str for tok in _SUBHEADER_TOKENS):
                merged = list(vals)
                for c_idx in range(min(len(merged), len(next_vals))):
                    nv = next_vals[c_idx]
                    if nv not in ("", "nan", "none", "null"):
                        merged[c_idx] = nv
                if len(next_vals) > len(merged):
                    merged.extend(next_vals[len(merged):])
                return _map_pl_columns(merged, is_fno=is_fno), idx + 2
        return base_map, idx + 1

    for i, row in df_raw.iterrows():
        vals = [str(v).strip().lower() for v in row]
        row_str = " ".join(vals)
        if not is_fno:
            sec_hint = _detect_section_term_hint(row_str)
            if sec_hint and not any(k in row_str for k in ("qty", "quantity", "buy", "sell")):
                section_term = sec_hint
        if any(k in row_str for k in sym_banners):
            cand_map = _map_pl_columns(vals, is_fno=is_fno)
            if "sym" in cand_map and any(k in cand_map for k in num_keys):
                merged_map, start_row = _merge_if_two_row(i, vals, cand_map)
                return i, merged_map, section_term, start_row

    for i, row in df_raw.iterrows():
        vals = [str(v).strip().lower() for v in row]
        row_str = " ".join(vals)
        if any(k in row_str for k in sym_banners):
            cand_map = _map_pl_columns(vals, is_fno=is_fno)
            merged_map, start_row = _merge_if_two_row(i, vals, cand_map)
            return i, merged_map, section_term, start_row

    return None, {}, section_term, 10


def _detect_section_term_hint(row_str: str) -> str | None:
    """Detect section banner rows like 'Short Term Capital Gain' or 'Long Term'."""
    s = row_str.lower()
    if "short term" in s or "stcg" in s:
        if "long term" not in s and "ltcg" not in s:
            return "STCG"
    if "long term" in s or "ltcg" in s:
        if "short term" not in s and "stcg" not in s:
            return "LTCG"
    if "intraday" in s or "speculative" in s:
        if "non-speculative" not in s and "non speculative" not in s:
            return "Intraday"
    return None


def parse_equity(df_raw: pd.DataFrame, default_term: str = "Combined") -> tuple[list[dict], dict]:
    """Parses Equity P&L table rows across 5paisa, Zerodha, IIFL, and Generic formats."""
    if df_raw is None or df_raw.empty:
        return [], {}

    _, col_map, sec_found, start_row = _find_pl_header(df_raw, is_fno=False)
    section_term = sec_found if sec_found != "Combined" else default_term
    rows = []
    totals = {"qty": 0.0, "buy_value": 0.0, "sell_value": 0.0, "short_term": 0.0, "long_term": 0.0, "intraday": 0.0, "total": 0.0}
    grand_total_seen = False

    for rel_idx, (_, row) in enumerate(df_raw.iloc[start_row:].iterrows()):
        cur_pos = start_row + rel_idx
        vals_lower = [str(v).strip().lower() for v in row]
        row_str = " ".join(v for v in vals_lower if v not in ("", "nan", "none", "null"))
        if not row_str:
            continue

        # Check if a new section title or repeated header starts below (common in IIFL multi-section sheets)
        sec_hint = _detect_section_term_hint(row_str)
        if sec_hint and not any(k in row_str for k in ("qty", "quantity", "buy val", "sell val", "total")):
            section_term = sec_hint
            continue

        if any(k in row_str for k in ("scrip name", "company name", "security name", "stock name")) and any(k in row_str for k in ("qty", "quantity", "buy", "sell", "isin")):
            new_map = _map_pl_columns(vals_lower, is_fno=False)
            if "sym" in new_map:
                col_map = new_map
                continue

        sym_col = col_map.get("sym", 0)
        qty_col = col_map.get("qty", 1)
        buy_col = col_map.get("buy", 2)
        sell_col = col_map.get("sell", 3)
        use_buy_rate = ("buy_val" not in col_map and "buy_rate" in col_map)
        use_sell_rate = ("sell_val" not in col_map and "sell_rate" in col_map)
        st_col = col_map.get("st")
        lt_col = col_map.get("lt")
        intra_col = col_map.get("intra")
        tot_col = col_map.get("total")
        seg_col = col_map.get("seg")

        if len(row) <= sym_col:
            continue
        name = str(row.iloc[sym_col]).strip()
        if not name or name.lower() in ("nan", "none", "", "null", "scrip name", "symbol", "company name"):
            continue

        # Skip sub-rows where scrip is numeric (e.g. 300) or date (e.g. 08/08/2025)
        if re.match(r"^\d+(\.\d+)?$", name) or re.match(r"^\d{1,2}/\d{1,2}/\d{2,4}$", name):
            continue

        name_lower = name.lower()
        if any(name_lower.startswith(x) for x in ["sebi", "copyright", "disclaimer", "regd", "report data", "client", "dear customer"]):
            break

        if name_lower.startswith("grand total") or name_lower in ("total", "total:") or any(name_lower.startswith(x) for x in ("sub total", "subtotal", "short term total", "long term total", "intraday total", "total equity", "total ")):
            is_sub = any(name_lower.startswith(x) for x in ("sub total", "subtotal", "short term total", "long term total", "intraday total"))
            should_break = name_lower.startswith("grand total") or (not is_sub and not _has_upcoming_section(df_raw, cur_pos, is_fno=False))
            if should_break:
                if len(rows) > 0:
                    totals["qty"] = _sf(row.iloc[qty_col]) if len(row) > qty_col else totals["qty"]
                    totals["buy_value"] = _sf(row.iloc[buy_col]) if len(row) > buy_col else totals["buy_value"]
                    totals["sell_value"] = _sf(row.iloc[sell_col]) if len(row) > sell_col else totals["sell_value"]
                    if tot_col is not None and len(row) > tot_col:
                        totals["total"] = _sf(row.iloc[tot_col])
                    grand_total_seen = True
                break
            continue

        # If sheet has a Segment/Exchange column and row is explicitly F&O, skip it here
        if seg_col is not None and len(row) > seg_col:
            seg_val = str(row.iloc[seg_col]).strip().upper()
            if any(x in seg_val for x in ("FNO", "NSEFNO", "BSEFNO", "NFO", "DERIVATIVE")):
                continue

        # Never treat F&O contract rows (e.g. 'TRENT 28 Apr 2026', 'IDEA 27 Oct 2026 PE 14.00', 'NIFTY:...:CE:...') as Equity
        if re.search(
            r":(?:CE|PE|FUT)\b|\b\d{1,2}[-\s]+[A-Za-z]{3}[-\s]+\d{4}\b|\b\d{1,2}[A-Za-z]{3}\d{2,4}\b.*\b(?:CE|PE|FUT)\b|\b(?:CE|PE)\s+\d+(?:\.\d+)?$",
            name,
            re.IGNORECASE,
        ):
            continue

        qty_val = _sf(row.iloc[qty_col]) if len(row) > qty_col else 0.0
        b_raw = _sf(row.iloc[buy_col]) if len(row) > buy_col else 0.0
        s_raw = _sf(row.iloc[sell_col]) if len(row) > sell_col else 0.0
        b_val = round(b_raw * qty_val, 2) if (use_buy_rate and qty_val > 0) else b_raw
        s_val = round(s_raw * qty_val, 2) if (use_sell_rate and qty_val > 0) else s_raw

        st_val = _sf(row.iloc[st_col]) if st_col is not None and len(row) > st_col else 0.0
        lt_val = _sf(row.iloc[lt_col]) if lt_col is not None and len(row) > lt_col else 0.0
        intra_val = _sf(row.iloc[intra_col]) if intra_col is not None and len(row) > intra_col else 0.0
        bb_col = col_map.get("buyback")
        bb_val = _sf(row.iloc[bb_col]) if bb_col is not None and len(row) > bb_col else 0.0
        bch_col = col_map.get("buy_chg")
        sch_col = col_map.get("sell_chg")
        buy_chg = _sf(row.iloc[bch_col]) if bch_col is not None and len(row) > bch_col else 0.0
        sell_chg = _sf(row.iloc[sch_col]) if sch_col is not None and len(row) > sch_col else 0.0

        if tot_col is not None and len(row) > tot_col:
            tot_pnl = _sf(row.iloc[tot_col])
            if bb_col is not None and bb_val != 0:
                # 5paisa row Total omits BuyBack even though Grand Total and (Sell - Buy) include it
                if abs(tot_pnl - (st_val + lt_val + intra_val)) <= 0.05 and abs((s_val - b_val) - (tot_pnl + bb_val)) <= 5.0:
                    tot_pnl = round(tot_pnl + bb_val, 2)
        elif st_col is not None or lt_col is not None or intra_col is not None or bb_col is not None:
            tot_pnl = st_val + lt_val + intra_val + bb_val
        else:
            tot_pnl = s_val - b_val

        # Skip dummy/open position/header placeholder rows with zero quantity, zero turnover, and zero P&L
        if qty_val <= 0 and b_val == 0 and s_val == 0 and tot_pnl == 0:
            continue

        isin_col = col_map.get("isin")
        isin_val = ""
        if isin_col is not None and len(row) > isin_col:
            raw_isin = str(row.iloc[isin_col]).strip().upper()
            if re.match(r"^IN[A-Z0-9]{10}$", raw_isin):
                isin_val = raw_isin
        if not isin_val:
            m_isin = re.search(r"\b(IN[A-Z0-9]{10})\b", name.upper())
            if m_isin:
                isin_val = m_isin.group(1)

        term_type = section_term if section_term != "Combined" else "Combined"
        if st_val != 0 and lt_val == 0 and intra_val == 0:
            term_type = "STCG"
        elif lt_val != 0 and st_val == 0 and intra_val == 0:
            term_type = "LTCG"
        elif intra_val != 0 and st_val == 0 and lt_val == 0:
            term_type = "Intraday"

        rows.append({
            "company":        name,
            "isin":           isin_val,
            "qty":            qty_val,
            "buy_value":      b_val,
            "sell_value":     s_val,
            "short_term_pnl": st_val,
            "long_term_pnl":  lt_val,
            "intraday_pnl":   intra_val,
            "total_pnl":      tot_pnl,
            "buy_charges":    buy_chg,
            "sell_charges":   sell_chg,
            "term":           term_type,
        })

    if (not grand_total_seen or not totals.get("total")) and rows:
        totals["qty"] = sum(r["qty"] for r in rows)
        totals["buy_value"] = sum(r["buy_value"] for r in rows)
        totals["sell_value"] = sum(r["sell_value"] for r in rows)
        totals["total"] = sum(r["total_pnl"] for r in rows)

    return rows, totals


def _parse_contract(name: str) -> dict:
    """
    Parses contract string across 5paisa (SYMBOL:EXPIRY:TYPE:STRIKE) and Zerodha/IIFL formats.
    """
    name = str(name).strip()
    if not name:
        return {"symbol": "", "expiry": "", "option_type": "", "instrument_type": "", "strike": 0.0}

    # 5paisa format: SYMBOL:EXPIRY:TYPE:STRIKE
    parts = name.split(":")
    if len(parts) == 4:
        sym, expiry, otype, strike = parts
        otype = otype.strip().upper()
        if otype == "XX":
            itype = "FUT"
            otype_label = "Futures"
        elif otype == "CE":
            itype = "CE"
            otype_label = "Call"
        elif otype == "PE":
            itype = "PE"
            otype_label = "Put"
        else:
            itype = otype
            otype_label = otype
        return {
            "symbol": sym.strip().upper(),
            "expiry": expiry.strip(),
            "option_type": otype_label,
            "instrument_type": itype,
            "strike": _sf(strike),
        }

    # Zerodha / NSE Compact format without spaces: BSE26APR3000CE, WIPRO26JULFUT, NIFTY2650724500CE
    _months = r'(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)'
    m_compact = re.search(
        rf'^([A-Z0-9&-]+?)(\d{{2}}(?:{_months}|\d[0-3]\d|[OND][0-3]\d))(?:(FUT|FUTURES)|(\d+(?:\.\d+)?)(CE|PE))$',
        name,
        re.I
    )
    if m_compact:
        sym_root = m_compact.group(1).upper()
        exp = m_compact.group(2).upper()
        if m_compact.group(3):
            itype = "FUT"
            otype_label = "Futures"
            strike = 0.0
        else:
            strike = _sf(m_compact.group(4))
            itype = m_compact.group(5).upper()
            otype_label = "Call" if itype == "CE" else "Put"
        return {
            "symbol": sym_root,
            "expiry": exp,
            "option_type": otype_label,
            "instrument_type": itype,
            "strike": strike,
        }

    # Strip optional NSE/IIFL instrument prefixes like OPTIDX, OPTSTK, FUTIDX, FUTSTK
    clean_name = re.sub(r"^(?:OPTIDX|OPTSTK|FUTIDX|FUTSTK)\s+", "", name, flags=re.I).strip()

    # IIFL spaced/hyphenated/slash date format:
    # IDEA 26 May 2026 CE 11.00, IDEA 26-May-2026 CE 11.00, ASTRAL 28 Jul 2026, NIFTY 26/05/2026 CE 24500
    _iifl_date = r"(\d{1,2}[-\s/]+(?:[A-Za-z]{3,9}|\d{1,2})[-\s/]+\d{2,4})"
    m_iifl_opt = re.search(
        rf"^(.*?)\s+{_iifl_date}\s+(CE|PE)\s+(\d+(?:\.\d+)?)$",
        clean_name,
        re.I,
    )
    if m_iifl_opt:
        itype = m_iifl_opt.group(3).upper()
        return {
            "symbol": m_iifl_opt.group(1).strip().upper(),
            "expiry": m_iifl_opt.group(2).strip(),
            "option_type": "Call" if itype == "CE" else "Put",
            "instrument_type": itype,
            "strike": _sf(m_iifl_opt.group(4)),
        }

    m_iifl_opt2 = re.search(
        rf"^(.*?)\s+{_iifl_date}\s+(\d+(?:\.\d+)?)\s+(CE|PE)$",
        clean_name,
        re.I,
    )
    if m_iifl_opt2:
        itype = m_iifl_opt2.group(4).upper()
        return {
            "symbol": m_iifl_opt2.group(1).strip().upper(),
            "expiry": m_iifl_opt2.group(2).strip(),
            "option_type": "Call" if itype == "CE" else "Put",
            "instrument_type": itype,
            "strike": _sf(m_iifl_opt2.group(3)),
        }

    m_iifl_fut = re.search(
        rf"^(.*?)\s+{_iifl_date}(?:\s+(?:FUT|FUTURES))?$",
        clean_name,
        re.I,
    )
    if m_iifl_fut:
        return {
            "symbol": m_iifl_fut.group(1).strip().upper(),
            "expiry": m_iifl_fut.group(2).strip(),
            "option_type": "Futures",
            "instrument_type": "FUT",
            "strike": 0.0,
        }

    # Zerodha / IIFL format: BANKNIFTY 25JAN 48000 PE, NIFTY 27JAN2025 22000 CE, or NIFTY 27JAN2025 CE 22000
    m = re.search(r"^(.*?)\s+(\d{2}[A-Z]{3}(?:\d{2,4})?)\s+(\d+(?:\.\d+)?)\s+(CE|PE)$", clean_name, re.I)
    if m:
        itype = m.group(4).upper()
        return {
            "symbol": m.group(1).strip().upper(),
            "expiry": m.group(2).upper(),
            "option_type": "Call" if itype == "CE" else "Put",
            "instrument_type": itype,
            "strike": _sf(m.group(3)),
        }

    m_ce_first = re.search(r"^(.*?)\s+(\d{2}[A-Z]{3}(?:\d{2,4})?)\s+(CE|PE)\s+(\d+(?:\.\d+)?)$", clean_name, re.I)
    if m_ce_first:
        itype = m_ce_first.group(3).upper()
        return {
            "symbol": m_ce_first.group(1).strip().upper(),
            "expiry": m_ce_first.group(2).upper(),
            "option_type": "Call" if itype == "CE" else "Put",
            "instrument_type": itype,
            "strike": _sf(m_ce_first.group(4)),
        }

    m_fut = re.search(r"^(.*?)\s+(\d{2}[A-Z]{3}(?:\d{2,4})?)\s+(FUT|FUTURES)$", clean_name, re.I)
    if m_fut:
        return {
            "symbol": m_fut.group(1).strip().upper(),
            "expiry": m_fut.group(2).upper(),
            "option_type": "Futures",
            "instrument_type": "FUT",
            "strike": 0.0,
        }

    # Fallback parsing
    sym_root = re.split(r"\s+", clean_name)[0].upper()
    itype = "CE" if re.search(r"\bCE\b", clean_name, re.I) else ("PE" if re.search(r"\bPE\b", clean_name, re.I) else ("FUT" if re.search(r"\bFUT\b", clean_name, re.I) else ""))
    return {
        "symbol": sym_root,
        "expiry": "",
        "option_type": "Call" if itype == "CE" else ("Put" if itype == "PE" else ("Futures" if itype == "FUT" else "")),
        "instrument_type": itype,
        "strike": 0.0,
    }


def parse_fno(df_raw: pd.DataFrame, is_shared_sheet: bool = False) -> tuple[list[dict], dict]:
    """Parses F&O P&L table rows across 5paisa, Zerodha, IIFL, and Generic formats."""
    if df_raw is None or df_raw.empty:
        return [], {}

    _, col_map, _, start_row = _find_pl_header(df_raw, is_fno=True)
    rows = []
    totals = {"qty": 0.0, "buy_value": 0.0, "sell_value": 0.0, "brought_fwd": 0.0, "intraday": 0.0, "total": 0.0}
    grand_total_seen = False

    for rel_idx, (_, row) in enumerate(df_raw.iloc[start_row:].iterrows()):
        cur_pos = start_row + rel_idx
        vals_lower = [str(v).strip().lower() for v in row]
        row_str = " ".join(v for v in vals_lower if v not in ("", "nan", "none", "null"))
        if not row_str:
            continue

        if any(k in row_str for k in ("contract", "scrip name", "symbol")) and any(k in row_str for k in ("qty", "quantity", "buy", "sell")):
            new_map = _map_pl_columns(vals_lower, is_fno=True)
            if "sym" in new_map:
                col_map = new_map
                continue

        sym_col = col_map.get("sym", 0)
        qty_col = col_map.get("qty", 1)
        buy_col = col_map.get("buy", 2)
        sell_col = col_map.get("sell", 3)
        use_buy_rate = ("buy_val" not in col_map and "buy_rate" in col_map)
        use_sell_rate = ("sell_val" not in col_map and "sell_rate" in col_map)
        st_col = col_map.get("st")
        lt_col = col_map.get("lt")
        bf_col = col_map.get("bf")
        intra_col = col_map.get("intra")
        tot_col = col_map.get("total")
        seg_col = col_map.get("seg")

        if len(row) <= sym_col:
            continue
        name = str(row.iloc[sym_col]).strip()
        if not name or name.lower() in ("nan", "none", "", "null", "scrip name", "symbol", "contract"):
            continue

        # Skip sub-rows where contract name is numeric or date
        if re.match(r"^\d+(\.\d+)?$", name) or re.match(r"^\d{1,2}/\d{1,2}/\d{2,4}$", name):
            continue

        name_lower = name.lower()
        if any(name_lower.startswith(x) for x in ["sebi", "copyright", "disclaimer", "regd", "report data", "client", "dear customer"]):
            break

        if name_lower.startswith("grand total") or name_lower in ("total", "total:") or any(name_lower.startswith(x) for x in ("sub total", "subtotal", "total f", "total ")):
            is_sub = any(name_lower.startswith(x) for x in ("sub total", "subtotal"))
            should_break = name_lower.startswith("grand total") or (not is_sub and not _has_upcoming_section(df_raw, cur_pos, is_fno=True))
            if should_break:
                if len(rows) > 0:
                    totals["qty"] = _sf(row.iloc[qty_col]) if len(row) > qty_col else totals["qty"]
                    totals["buy_value"] = _sf(row.iloc[buy_col]) if len(row) > buy_col else totals["buy_value"]
                    totals["sell_value"] = _sf(row.iloc[sell_col]) if len(row) > sell_col else totals["sell_value"]
                    if tot_col is not None and len(row) > tot_col:
                        totals["total"] = _sf(row.iloc[tot_col])
                    grand_total_seen = True
                break
            continue

        if seg_col is not None and len(row) > seg_col:
            seg_val = str(row.iloc[seg_col]).strip().upper()
            if any(x in seg_val for x in ("EQ", "CASH", "NSECASH", "BSECASH")) and "FNO" not in seg_val and "NFO" not in seg_val:
                continue

        contract = _parse_contract(name)
        if is_shared_sheet and not contract.get("instrument_type"):
            continue

        qty_val = _sf(row.iloc[qty_col]) if len(row) > qty_col else 0.0
        b_raw = _sf(row.iloc[buy_col]) if len(row) > buy_col else 0.0
        s_raw = _sf(row.iloc[sell_col]) if len(row) > sell_col else 0.0
        b_val = round(b_raw * qty_val, 2) if (use_buy_rate and qty_val > 0) else b_raw
        s_val = round(s_raw * qty_val, 2) if (use_sell_rate and qty_val > 0) else s_raw

        st_val = _sf(row.iloc[st_col]) if st_col is not None and len(row) > st_col else 0.0
        lt_val = _sf(row.iloc[lt_col]) if lt_col is not None and len(row) > lt_col else 0.0
        bf_val = _sf(row.iloc[bf_col]) if bf_col is not None and len(row) > bf_col else 0.0
        intra_val = _sf(row.iloc[intra_col]) if intra_col is not None and len(row) > intra_col else 0.0
        bch_col = col_map.get("buy_chg")
        sch_col = col_map.get("sell_chg")
        buy_chg = _sf(row.iloc[bch_col]) if bch_col is not None and len(row) > bch_col else 0.0
        sell_chg = _sf(row.iloc[sch_col]) if sch_col is not None and len(row) > sch_col else 0.0

        if tot_col is not None and len(row) > tot_col:
            tot_pnl = _sf(row.iloc[tot_col])
        elif st_col is not None or lt_col is not None or bf_col is not None or intra_col is not None:
            tot_pnl = st_val + lt_val + bf_val + intra_val
        else:
            tot_pnl = s_val - b_val

        # Skip dummy/placeholder rows with zero quantity, zero turnover, and zero P&L
        if qty_val <= 0 and b_val == 0 and s_val == 0 and tot_pnl == 0:
            continue

        rows.append({
            **contract,
            "contract_name":   name,
            "qty":             qty_val,
            "buy_value":       b_val,
            "sell_value":      s_val,
            "buy_charges":     buy_chg,
            "sell_charges":    sell_chg,
            "brought_fwd_pnl": bf_val,
            "intraday_pnl":    intra_val,
            "total_pnl":       tot_pnl,
        })

    if (not grand_total_seen or not totals.get("total")) and rows:
        totals["qty"] = sum(r["qty"] for r in rows)
        totals["buy_value"] = sum(r["buy_value"] for r in rows)
        totals["sell_value"] = sum(r["sell_value"] for r in rows)
        totals["total"] = sum(r["total_pnl"] for r in rows)

    return rows, totals


# ─────────────────────────────────────────────────────────────────────────────
# Lot-level evidence (IIFL PnlRealizedNew / PnlFoRealizedNew and any report
# that prints Buy Date / Sell Date per lot, plus the 'Opening Position' block)
# ─────────────────────────────────────────────────────────────────────────────
_LOT_HEADER_MAP = {
    "scrip name": "sym",
    "isin": "isin",
    "qty": "qty",
    "buy qty": "buy_qty",
    "sell qty": "sell_qty",
    "buy date": "buy_date",
    "buy avg rate": "buy_rate",
    "buy charges": "buy_chg",
    "buy value": "buy_val",
    "sell date": "sell_date",
    "sell avg rate": "sell_rate",
    "sell charges": "sell_chg",
    "sell value": "sell_val",
    "long term pl": "lt",
    "short term pl": "st",
    "intraday pl": "intra",
    "total pl": "total",
}
_OPENING_HEADER_MAP = {
    "scrip name": "sym",
    "date": "buy_date",
    "qty": "qty",
    "buy avg rate": "buy_rate",
    "buy value": "buy_val",
}
_FNO_SHEET_PATTERNS = ["fno", "f&o", "fo", "futures", "options", "derivatives", "pnlforealizednew"]


def _norm_hdr(v) -> str:
    return re.sub(r"\s+", " ", str(v if v is not None else "").strip().lower())


def _date_and_flag(v) -> tuple[str | None, str]:
    """'12/06/2026 *' -> ('2026-06-12', '*'); datetime cells handled too."""
    if v is None:
        return None, ""
    if not isinstance(v, str):
        return to_iso_date(v), ""
    s = v.strip()
    if not s or s.lower() in ("nan", "none"):
        return None, ""
    flag = "*" if "*" in s else ""
    return to_iso_date(s.replace("*", "").strip(), dayfirst=True), flag


def _expiry_iso(raw) -> str | None:
    s = str(raw or "").strip()
    return to_iso_date(s) if re.search(r"\d{4}", s) else None  # '26APR' (no year) is not a date


def extract_lot_evidence(sheets: dict[str, pd.DataFrame]) -> list[dict]:
    out: list[dict] = []
    for sheet_idx, (sheet_name, df) in enumerate(sheets.items()):
        is_fno = _sheet_matches_patterns(sheet_name.strip().lower(), _FNO_SHEET_PATTERNS)
        mode, cmap = None, {}
        cur_scrip, cur_isin = "", ""

        for pos in range(len(df)):
            row = df.iloc[pos]
            vals = [_norm_hdr(v) for v in row]
            joined = " ".join(v for v in vals if v and v != "nan")
            if not joined:
                continue

            if "opening position" in joined and len(joined) <= 40:
                mode, cmap, cur_scrip, cur_isin = "OPENING_WAIT", {}, "", ""
                continue

            if "scrip name" in vals:
                if "buy date" in vals and "sell date" in vals:
                    cmap = {_LOT_HEADER_MAP[v]: i for i, v in enumerate(vals) if v in _LOT_HEADER_MAP}
                    mode, cur_scrip, cur_isin = "MAIN", "", ""
                    continue
                if mode in ("OPENING_WAIT", "OPENING") and "date" in vals and "buy avg rate" in vals:
                    cmap = {_OPENING_HEADER_MAP[v]: i for i, v in enumerate(vals) if v in _OPENING_HEADER_MAP}
                    mode, cur_scrip, cur_isin = "OPENING", "", ""
                    continue

            if mode not in ("MAIN", "OPENING") or "sym" not in cmap:
                continue

            def cell(key):
                i = cmap.get(key)
                return row.iloc[i] if i is not None and i < len(row) else None

            sym_raw = str(cell("sym") if cell("sym") is not None else "").strip()
            if sym_raw.lower() in ("nan", "none"):
                sym_raw = ""

            if sym_raw:
                low = sym_raw.lower()
                if low.startswith("grand total") or low.startswith("regards"):
                    mode = None
                    continue
                cur_scrip = sym_raw  # scrip / contract summary row
                isin_v = str(cell("isin") or "").strip().upper()
                cur_isin = isin_v if re.match(r"^IN[A-Z0-9]{10}$", isin_v) else ""
                continue

            if not cur_scrip:
                continue

            bdate, bflag = _date_and_flag(cell("buy_date"))
            sdate, sflag = _date_and_flag(cell("sell_date")) if mode == "MAIN" else (None, "")
            if not bdate and not sdate:
                continue  # charges lines, blanks

            qty = _sf(cell("qty")) or _sf(cell("buy_qty")) or _sf(cell("sell_qty"))
            rec = {
                "record_type": "OPENING" if mode == "OPENING" else "LOT",
                "segment": "FNO" if is_fno else "EQ",
                "scrip": cur_scrip,
                "isin": cur_isin,
                "quantity": qty,
                "buy_date": bdate,
                "buy_flag": bflag,
                "buy_rate": _sf(cell("buy_rate")) if "buy_rate" in cmap else None,
                "buy_charges": _sf(cell("buy_chg")),
                "buy_value": _sf(cell("buy_val")) if "buy_val" in cmap else None,
                "sell_date": sdate,
                "sell_flag": sflag,
                "sell_rate": _sf(cell("sell_rate")) if "sell_rate" in cmap else None,
                "sell_charges": _sf(cell("sell_chg")),
                "sell_value": _sf(cell("sell_val")) if "sell_val" in cmap else None,
                "st_pnl": _sf(cell("st")),
                "lt_pnl": _sf(cell("lt")),
                "intraday_pnl": _sf(cell("intra")),
                "total_pnl": _sf(cell("total")),
                "row_no": sheet_idx * 1_000_000 + pos,
            }
            if rec["total_pnl"] == 0 and (rec["st_pnl"] or rec["lt_pnl"] or rec["intraday_pnl"]):
                rec["total_pnl"] = rec["st_pnl"] + rec["lt_pnl"] + rec["intraday_pnl"]

            if is_fno:
                c = _parse_contract(cur_scrip)
                rec.update({
                    "underlying": c.get("symbol", ""),
                    "instrument_type": c.get("instrument_type", ""),
                    "expiry_date": _expiry_iso(c.get("expiry")),
                    "strike_price": c.get("strike", 0.0),
                })

            out.append(rec)

    return out


def parse(file, broker: str = "5paisa", segment: str = "ALL") -> dict:
    """
    Main entry point. Accepts file object or bytes.
    Parses Equity and F&O reports according to specified broker and segment.
    """
    file_bytes = file.read() if hasattr(file, "read") else file
    sheets = _load_workbook_sheets(file_bytes)

    if not sheets:
        raise ValueError("Could not read any valid tables or sheets from the uploaded broker P&L report.")

    seg_clean = (segment or "ALL").strip().upper()
    want_eq = seg_clean in ("ALL", "COMBINED", "EQ", "EQUITY")
    want_fno = seg_clean in ("ALL", "COMBINED", "FNO", "F&O", "FO")

    eq_rows, eq_totals = [], {}
    fno_rows, fno_totals = [], {}
    date_range = ""

    eq_hits = _find_matching_sheets(sheets, "EQ")
    fno_hits = _find_matching_sheets(sheets, "FNO")

    if want_eq and eq_hits:
        for _, df_eq, term_hint in eq_hits:
            if not date_range:
                date_range = _parse_date_range(df_eq)
            s_rows, _ = parse_equity(df_eq, default_term=term_hint)
            eq_rows.extend(s_rows)
        if eq_rows:
            eq_totals = {
                "qty": sum(r["qty"] for r in eq_rows),
                "buy_value": sum(r["buy_value"] for r in eq_rows),
                "sell_value": sum(r["sell_value"] for r in eq_rows),
                "short_term": sum(r.get("short_term_pnl", 0.0) for r in eq_rows),
                "long_term": sum(r.get("long_term_pnl", 0.0) for r in eq_rows),
                "intraday": sum(r.get("intraday_pnl", 0.0) for r in eq_rows),
                "total": sum(r["total_pnl"] for r in eq_rows),
            }

    if want_fno and fno_hits:
        eq_sheet_names = {h[0] for h in eq_hits}
        for s_name, df_fno, _ in fno_hits:
            if not date_range:
                date_range = _parse_date_range(df_fno)
            is_shared = (s_name in eq_sheet_names and len(eq_rows) > 0)
            s_rows, _ = parse_fno(df_fno, is_shared_sheet=is_shared)
            fno_rows.extend(s_rows)
        if fno_rows:
            fno_totals = {
                "qty": sum(r["qty"] for r in fno_rows),
                "buy_value": sum(r["buy_value"] for r in fno_rows),
                "sell_value": sum(r["sell_value"] for r in fno_rows),
                "brought_fwd": sum(r.get("brought_fwd_pnl", 0.0) for r in fno_rows),
                "intraday": sum(r.get("intraday_pnl", 0.0) for r in fno_rows),
                "total": sum(r["total_pnl"] for r in fno_rows),
            }

    # Check if user selected wrong segment (e.g. selected F&O but uploaded Equity file or vice-versa)
    detected_other_eq = []
    detected_other_fno = []
    if not want_eq and eq_hits:
        for _, df_eq_oth, term_hint in eq_hits:
            s_oth, _ = parse_equity(df_eq_oth, default_term=term_hint)
            detected_other_eq.extend(s_oth)
    if not want_fno and fno_hits:
        for _, df_fno_oth, _ in fno_hits:
            s_oth, _ = parse_fno(df_fno_oth)
            detected_other_fno.extend(s_oth)

    try:
        lots = extract_lot_evidence(sheets)
    except Exception as e:
        logger.warning(f"[PL Report] lot evidence extraction failed: {e}")
        lots = []

    return {
        "report_date_range": date_range,
        "broker": broker,
        "segment": segment,
        "equity": eq_rows,
        "fno": fno_rows,
        "eq_totals": eq_totals,
        "fno_totals": fno_totals,
        "lots": lots,
        "detected_other_eq_count": len(detected_other_eq),
        "detected_other_fno_count": len(detected_other_fno),
    }
