"""
date_utils.py — one date parser for every broker file.

Handles Excel serial numbers (5paisa and IIFL/CDSL files store dates as
46346 etc.), real datetime cells, DD/MM/YYYY and ISO strings. Returns
'YYYY-MM-DD' or None. Anything before 01.01.2000 is rejected, so a
mis-parsed date such as 01.01.1970 can never reach the database.
"""

from __future__ import annotations

import numbers
import re
from datetime import date, datetime

import pandas as pd

_EXCEL_EPOCH = pd.Timestamp("1899-12-30")
_MIN_YEAR = 2000
_ISO_RE = re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}")


def _valid(ts) -> str | None:
    if ts is None or pd.isna(ts):
        return None
    ts = pd.Timestamp(ts)
    if ts.year < _MIN_YEAR or ts.year > 2100:
        return None
    return ts.strftime("%Y-%m-%d")


def to_iso_date(value, dayfirst: bool = True) -> str | None:
    if value is None:
        return None
    if isinstance(value, (pd.Timestamp, datetime, date)):
        return _valid(value)
    if isinstance(value, numbers.Number) and not isinstance(value, bool):
        try:
            f = float(value)
        except (TypeError, ValueError):
            return None
        if f != f:  # NaN
            return None
        if 20000 < f < 80000:  # Excel serial day number
            return _valid(_EXCEL_EPOCH + pd.Timedelta(days=int(f)))
        return None

    s = str(value).strip()
    if not s or s.lower() in ("nan", "nat", "none", "null"):
        return None
    if re.fullmatch(r"\d{5}(\.\d+)?", s):  # serial stored as text
        return to_iso_date(float(s), dayfirst)
    if _ISO_RE.match(s):
        return _valid(pd.to_datetime(s, dayfirst=False, errors="coerce"))
    return _valid(pd.to_datetime(s, dayfirst=dayfirst, errors="coerce"))
