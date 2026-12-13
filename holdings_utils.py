"""
Holdings Parser Utilities
==========================
Common helpers for holding statement parsers (5paisa, IIFL, Zerodha).
"""
import re
from datetime import datetime, date
import pandas as pd
from backend.parsers.date_utils import to_iso_date


def extract_statement_date(df_raw: pd.DataFrame | None = None, filename: str = "") -> str:
    """
    Extracts statement date in YYYY-MM-DD format from raw header rows of DataFrame,
    free text, or filename.
    """
    # 1. Scan df_raw
    if df_raw is not None and not df_raw.empty:
        max_rows = min(30, len(df_raw))
        for i in range(max_rows):
            row = df_raw.iloc[i]
            row_str = " ".join(str(v).lower() for v in row.dropna())
            has_kw = any(k in row_str for k in ("as on", "date", "statement", "holding", "report"))
            # Check cell by cell for datetime / date / Timestamp (or Excel serial on 'as on' row)
            for cell in row:
                if has_kw and isinstance(cell, (datetime, date, pd.Timestamp)):
                    return cell.strftime("%Y-%m-%d")
                if "as on" in row_str and isinstance(cell, (int, float)) and not isinstance(cell, bool):
                    iso = to_iso_date(cell)
                    if iso:
                        return iso

            line = " ".join(str(v) for v in row.dropna())
            # Match YYYY-MM-DD
            m = re.search(
                r'(?:as\s*on(?:\s*date)?|statement\s*as\s*on|holding\s*statement\s*as\s*on|report\s*(?:name\s*:\s*)?holding\s*statement\s*as\s*on)\s*[:\-]?\s*(\d{4}[-/]\d{1,2}[-/]\d{1,2})',
                line,
                re.IGNORECASE,
            )
            if m:
                p = m.group(1).replace("/", "-").split("-")
                return f"{int(p[0]):04d}-{int(p[1]):02d}-{int(p[2]):02d}"

            # Match DD-MM-YYYY or DD/MM/YYYY
            m2 = re.search(
                r'(?:as\s*on(?:\s*date)?|statement\s*as\s*on|holding\s*statement\s*as\s*on)\s*[:\-]?\s*(\d{1,2}[-/]\d{1,2}[-/]\d{2,4})',
                line,
                re.IGNORECASE,
            )
            if m2:
                p = m2.group(1).replace("/", "-").split("-")
                yr = int(p[2])
                if yr < 100:
                    yr += 2000
                return f"{yr:04d}-{int(p[1]):02d}-{int(p[0]):02d}"

    # 2. Check filename
    if filename:
        fn = filename.lower()
        # Pattern like 31-3-2025 or 31-03-2025
        m = re.search(r'(\d{1,2})[-_](\d{1,2})[-_](\d{4})', fn)
        if m:
            d, mo, yr = int(m.group(1)), int(m.group(2)), int(m.group(3))
            return f"{yr:04d}-{mo:02d}-{d:02d}"
        # Pattern like 25-3-31 or 2025-03-31
        m2 = re.search(r'(\d{2,4})[-_](\d{1,2})[-_](\d{1,2})', fn)
        if m2:
            yr, mo, d = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
            if yr < 100:
                yr += 2000
            return f"{yr:04d}-{mo:02d}-{d:02d}"

    return ""
