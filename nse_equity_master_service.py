"""
nse_equity_master_service.py
==============================
Downloads and maintains the NSE "Securities Available for Trading" list —
the authoritative SYMBOL / NAME OF COMPANY / ISIN / SERIES master for all
NSE-listed equities. Used as a resolution layer that sits between the
5paisa ScripMaster cache and the live NSE API fallback.

Source: NSE's public equity list CSV (EQUITY_L.csv), served from the
NSE archives domain (does not require the session-cookie dance that the
main nseindia.com API needs).
"""

from __future__ import annotations

import csv
import io
import logging
import re

import requests
from sqlalchemy import text

from backend.database import SessionLocal

logger = logging.getLogger(__name__)

# Primary + fallback URLs (NSE has moved this file around over the years)
_NSE_EQUITY_LIST_URLS = [
    "https://archives.nseindia.com/content/equities/EQUITY_L.csv",
    "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv",
]

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/csv,*/*",
}

_populated_cache: bool | None = None


def _invalidate_cache():
    global _populated_cache
    _populated_cache = None


# ─────────────────────────────────────────────────────────────────────────────
# Table bootstrap (safe if models.py already created it via create_all)
# ─────────────────────────────────────────────────────────────────────────────


def _ensure_table():
    db = SessionLocal()
    try:
        db.execute(text("""
            CREATE TABLE IF NOT EXISTS nse_equity_master (
                isin         VARCHAR(20)  NOT NULL PRIMARY KEY,
                symbol       VARCHAR(50)  NOT NULL,
                company_name VARCHAR(200) NOT NULL,
                series       VARCHAR(10)  NOT NULL DEFAULT 'EQ',
                created_at   DATETIME     DEFAULT NOW(),
                updated_at   DATETIME     DEFAULT NOW() ON UPDATE NOW(),
                INDEX idx_nem_symbol (symbol),
                INDEX idx_nem_company (company_name)
            )
        """))
        db.commit()
    except Exception as e:
        logger.error(f"[NseEquityMaster] table ensure failed: {e}", exc_info=True)
        db.rollback()
    finally:
        db.close()


# ─────────────────────────────────────────────────────────────────────────────
# Download + parse
# ─────────────────────────────────────────────────────────────────────────────


def _download_csv() -> bytes:
    last_err = None
    for url in _NSE_EQUITY_LIST_URLS:
        try:
            resp = requests.get(url, headers=_HEADERS, timeout=30)
            resp.raise_for_status()
            content = resp.content
            if content and len(content) > 1000:  # sanity check — not an error page
                logger.info(f"[NseEquityMaster] Downloaded {len(content)} bytes from {url}")
                return content
        except Exception as e:
            last_err = e
            logger.warning(f"[NseEquityMaster] Download failed from {url}: {e}")
            continue
    raise RuntimeError(f"Could not download NSE equity list from any URL: {last_err}")


def _parse_csv(content: bytes) -> list[dict]:
    text_stream = io.StringIO(content.decode("utf-8-sig", errors="replace"))
    reader = csv.DictReader(text_stream)
    if reader.fieldnames:
        reader.fieldnames = [f.strip().upper() for f in reader.fieldnames]

    rows = []
    for r in reader:
        r = {k.strip().upper(): (v or "").strip() for k, v in r.items()}
        symbol = r.get("SYMBOL", "")
        name = r.get("NAME OF COMPANY", "")
        isin = r.get("ISIN NUMBER", "") or r.get("ISIN", "")
        series = r.get(" SERIES", "") or r.get("SERIES", "")  # NSE CSV has a leading space quirk
        if not symbol or not isin:
            continue
        isin = isin.strip().upper()
        if not isin.startswith("IN"):
            continue
        rows.append({
            "isin": isin[:20],
            "symbol": symbol.strip().upper()[:50],
            "company_name": name.strip()[:200],
            "series": (series.strip().upper() or "EQ")[:10],
        })
    return rows


# ─────────────────────────────────────────────────────────────────────────────
# Upsert
# ─────────────────────────────────────────────────────────────────────────────


def download_and_upsert_nse_equity_master() -> dict:
    """
    Full refresh: download CSV, parse, upsert into nse_equity_master.
    Returns {"inserted": int, "total": int, "errors": int, "download_size": int}.
    """
    _ensure_table()

    content = _download_csv()
    rows = _parse_csv(content)
    if not rows:
        return {"inserted": 0, "total": 0, "errors": 0, "download_size": len(content),
                "error": "No rows parsed — CSV format may have changed"}

    db = SessionLocal()
    upserted = 0
    errors = 0
    CHUNK = 500
    try:
        upsert_sql = text("""
            INSERT INTO nse_equity_master (isin, symbol, company_name, series)
            VALUES (:isin, :symbol, :company_name, :series)
            ON DUPLICATE KEY UPDATE
                symbol       = VALUES(symbol),
                company_name = VALUES(company_name),
                series       = VALUES(series),
                updated_at   = NOW()
        """)
        for i in range(0, len(rows), CHUNK):
            chunk = rows[i:i + CHUNK]
            try:
                result = db.execute(upsert_sql, chunk)
                upserted += result.rowcount
                db.commit()
            except Exception as e:
                db.rollback()
                errors += len(chunk)
                logger.error(f"[NseEquityMaster] Chunk {i // CHUNK} error: {e}")
    finally:
        db.close()

    _invalidate_cache()
    logger.info(f"[NseEquityMaster] Upsert done: total={len(rows)} upserted={upserted} errors={errors}")
    return {
        "inserted": upserted,
        "total": len(rows),
        "errors": errors,
        "download_size": len(content),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Query helpers
# ─────────────────────────────────────────────────────────────────────────────


def is_populated() -> bool:
    global _populated_cache
    if _populated_cache is not None:
        return _populated_cache
    db = SessionLocal()
    try:
        result = db.execute(text("SELECT COUNT(*) FROM nse_equity_master")).scalar()
        _populated_cache = (result or 0) >= 1000
        return _populated_cache
    except Exception:
        return False
    finally:
        db.close()


def get_stats() -> dict:
    db = SessionLocal()
    try:
        total = db.execute(text("SELECT COUNT(*) FROM nse_equity_master")).scalar() or 0
        eq = db.execute(
            text("SELECT COUNT(*) FROM nse_equity_master WHERE series='EQ'")
        ).scalar() or 0
        last_updated = db.execute(
            text("SELECT MAX(updated_at) FROM nse_equity_master")
        ).scalar()
        return {"total_rows": total, "eq_rows": eq, "last_updated": str(last_updated or "")}
    finally:
        db.close()


_STOP_WORDS = {"OF", "AND", "THE", "IN", "AT", "A", "AN", "FOR", "&", "LTD", "LIMITED"}
_ABBR_MAP = {
    "INTL": "INTERNATIONAL",
    "FIN": "FINANCE",
    "HLDG": "HOLDING",
    "HLDGS": "HOLDINGS",
    "IND": "INDUSTRIES",
    "ENGG": "ENGINEERING",
}


def _normalize_for_match(s: str) -> str:
    s = s.strip().upper()
    s = re.sub(r'\.(?=\s|$)', '', s)     # trailing periods
    s = s.replace("&", " ")
    s = re.sub(r"\s+(LTD\.?|LIMITED|PVT\.?|PRIVATE|CORP\.?)$", "", s)
    words = [_ABBR_MAP.get(w, w) for w in s.split()]
    return re.sub(r"\s+", " ", " ".join(words)).strip()


def _strip_symbol_noise(s: str) -> str:
    """
    Generic symbol cleanup — no stock-specific logic.
    NSE symbols never contain spaces, dots, or hyphens (e.g. BAJAJ-AUTO is
    the rare hyphenated exception, handled by trying both variants).
    'ICICI Bank' -> 'ICICIBANK', 'M&M' -> 'M&M' (hyphen/space only).
    """
    return re.sub(r"[.\s]+", "", s.strip().upper())


def query_isin_by_symbol(symbol: str) -> tuple[str, str]:
    """
    Exact symbol match, tried against progressively cleaned variants.
    Returns (isin, canonical_symbol) or ("", "").
    """
    if not symbol:
        return "", ""
    s = str(symbol).strip().upper()
    stripped = _strip_symbol_noise(s)

    variants = [s]
    if stripped and stripped != s:
        variants.append(stripped)

    db = SessionLocal()
    try:
        for variant in variants:
            row = db.execute(
                text("""
                    SELECT isin, symbol FROM nse_equity_master
                    WHERE symbol = :sym AND series = 'EQ'
                    LIMIT 1
                """),
                {"sym": variant},
            ).first()
            if row:
                return row.isin.strip().upper(), row.symbol.strip().upper()

        # Also try matching the cleaned symbol against a cleaned NSE symbol
        # column (handles NSE's own occasional hyphens, e.g. BAJAJ-AUTO vs
        # a broker sending BAJAJAUTO). Pure DB-side normalization, no map.
        if stripped:
            row = db.execute(
                text("""
                    SELECT isin, symbol FROM nse_equity_master
                    WHERE REPLACE(REPLACE(symbol,'-',''),'.','') = :sym
                      AND series = 'EQ'
                    LIMIT 1
                """),
                {"sym": stripped},
            ).first()
            if row:
                return row.isin.strip().upper(), row.symbol.strip().upper()

        # Fallback: any series (BE etc.) if no EQ match
        for variant in variants:
            row = db.execute(
                text("SELECT isin, symbol FROM nse_equity_master WHERE symbol = :sym LIMIT 1"),
                {"sym": variant},
            ).first()
            if row:
                return row.isin.strip().upper(), row.symbol.strip().upper()

        return "", ""
    except Exception as e:
        logger.error(f"[NseEquityMaster] query_isin_by_symbol error for '{symbol}': {e}", exc_info=True)
        return "", ""
    finally:
        db.close()

def query_isin_by_company(company: str) -> tuple[str, str]:
    """
    Fuzzy company-name match: exact normalized match, then AND-LIKE on all
    significant words, then a relaxed OR-LIKE ranked by word-overlap count.
    Returns (isin, canonical_symbol) or ("", "").
    """
    if not company or len(company.strip()) < 4:
        return "", ""

    norm = _normalize_for_match(company)
    sig_words = [w for w in norm.split() if len(w) >= 3 and w not in _STOP_WORDS]
    if not sig_words:
        return "", ""

    db = SessionLocal()
    try:
        # 1. Exact normalized match
        row = db.execute(
            text("""
                SELECT isin, symbol FROM nse_equity_master
                WHERE UPPER(company_name) = :name AND series='EQ'
                LIMIT 1
            """),
            {"name": norm},
        ).first()
        if row:
            return row.isin.strip().upper(), row.symbol.strip().upper()

        # 2. Strict AND-LIKE — all significant words must appear
        cond_clauses = []
        params = {}
        for i, w in enumerate(sig_words):
            param_name = f"w{i}"
            cond_clauses.append(f"UPPER(company_name) LIKE :{param_name}")
            params[param_name] = f"%{w}%"
        conds = " AND ".join(cond_clauses)

        rows = db.execute(
            text(f"""
                SELECT isin, symbol, company_name FROM nse_equity_master
                WHERE ({conds}) AND series='EQ'
                ORDER BY LENGTH(company_name) ASC
                LIMIT 5
            """),
            params
        ).fetchall()
        if rows:
            best = rows[0]
            logger.info(
                f"[NseEquityMaster] fuzzy company match (strict): '{company}' → "
                f"'{best.company_name}' ({best.symbol}, {best.isin})"
            )
            return best.isin.strip().upper(), best.symbol.strip().upper()

        # 3. Relaxed OR-LIKE — rank candidates by how many significant words
        # actually overlap, purely generic (no stock-specific rules).
        or_conds = " OR ".join([f"UPPER(company_name) LIKE '%{w}%'" for w in sig_words[:4]])
        candidates = db.execute(
            text(f"""
                SELECT isin, symbol, company_name FROM nse_equity_master
                WHERE ({or_conds}) AND series='EQ'
                LIMIT 50
            """)
        ).fetchall()
        if candidates:
            sig_set = set(sig_words)

            def _cand_sig(cand_name: str) -> set[str]:
                return {w for w in _normalize_for_match(cand_name).split() if len(w) >= 3 and w not in _STOP_WORDS}

            def _overlap_metrics(cand_name: str) -> tuple[int, float]:
                csig = _cand_sig(cand_name)
                hit = len(sig_set & csig)
                ratio = (hit / len(csig)) if csig else 0.0
                return hit, ratio

            ranked = sorted(candidates, key=lambda c: _overlap_metrics(c.company_name), reverse=True)
            best = ranked[0]
            score, cand_ratio = _overlap_metrics(best.company_name)
            # Require at least 75% of query words (min 2, or 1 if 1 sig word) AND >=60% of candidate's significant words
            # so generic overlaps like "ICICI PRUDENTIAL" -> "ICICI PRUDENTIAL AMC" or "INDIA FINANCE" -> "LAXMI INDIA FINANCE" are rejected.
            min_required = 1 if len(sig_set) == 1 else max(2, (len(sig_set) * 3 + 3) // 4)
            if score >= min_required and cand_ratio >= 0.60:
                logger.info(
                    f"[NseEquityMaster] fuzzy company match (ranked, score={score}/{len(sig_set)}, ratio={cand_ratio:.2f}): "
                    f"'{company}' → '{best.company_name}' ({best.symbol}, {best.isin})"
                )
                return best.isin.strip().upper(), best.symbol.strip().upper()

        return "", ""
    except Exception as e:
        logger.error(f"[NseEquityMaster] query_isin_by_company error for '{company}': {e}", exc_info=True)
        return "", ""
    finally:
        db.close()

def resolve(symbol: str, company: str = "") -> tuple[str, str]:
    """
    Combined lookup: try symbol first, then company name.
    Returns (isin, canonical_symbol) or ("", "").
    """
    if not is_populated():
        return "", ""
    isin, can = query_isin_by_symbol(symbol)
    if isin:
        return isin, can
    if company:
        isin, can = query_isin_by_company(company)
        if isin:
            return isin, can
    return "", ""