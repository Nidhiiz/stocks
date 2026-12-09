"""
wishlist_service.py
===================
Manages the Wishlist Bucket — a per-user / per-group list of symbols
the trader wants to monitor and run option strategies on.

Steps covered (per the module spec):
  Step 1  · Load base data:  auto-populate from holdings + open F&O positions
  Step 2  · User modifies:   ADD / REMOVE symbols manually
            is_auto_added = 1  →  synced from holdings / F&O
            is_auto_added = 0  →  manually added by user

Table created automatically on first import.
"""

from __future__ import annotations

from sqlalchemy import text, bindparam
from backend.database import SessionLocal
import logging

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Table bootstrap (idempotent)
# ─────────────────────────────────────────────────────────────────────────────


def _ensure_wishlist_table() -> None:
    db = SessionLocal()
    try:
        # Main table
        db.execute(text("""
            CREATE TABLE IF NOT EXISTS wishlists (
                id               INT          NOT NULL AUTO_INCREMENT,
                user_id          INT          NULL,
                group_id         INT          NULL,
                symbol           VARCHAR(100) NOT NULL,
                canonical_symbol VARCHAR(100) DEFAULT '',
                isin             VARCHAR(20)  DEFAULT '',
                is_auto_added    TINYINT      NOT NULL DEFAULT 1
                    COMMENT '1=synced from holdings, 0=manually added',
                notes            TEXT,
                added_at         DATETIME     DEFAULT NOW(),
                updated_at       DATETIME     DEFAULT NOW() ON UPDATE NOW(),
                PRIMARY KEY (id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """))
        db.commit()

        # Non-destructive column migration for existing tables
        try:
            db.execute(
                text(
                    "ALTER TABLE wishlists "
                    "ADD COLUMN isin VARCHAR(20) DEFAULT '' AFTER canonical_symbol"
                )
            )
            db.commit()
        except Exception:
            db.rollback()

        # Unique index: one row per (user, symbol)
        try:
            db.execute(
                text(
                    "ALTER TABLE wishlists "
                    "ADD UNIQUE KEY uq_wl_user_sym (user_id, symbol)"
                )
            )
            db.commit()
        except Exception:
            db.rollback()

        # Unique index: one row per (group, symbol)
        try:
            db.execute(
                text(
                    "ALTER TABLE wishlists "
                    "ADD UNIQUE KEY uq_wl_grp_sym (group_id, symbol)"
                )
            )
            db.commit()
        except Exception:
            db.rollback()

        # Non-unique lookup indexes on ISIN (do NOT enforce unique so existing rows aren't disturbed)
        for idx_sql in (
            "CREATE INDEX idx_wl_user_isin ON wishlists (user_id, isin)",
            "CREATE INDEX idx_wl_grp_isin ON wishlists (group_id, isin)",
        ):
            try:
                db.execute(text(idx_sql))
                db.commit()
            except Exception:
                db.rollback()

        logger.info("[Wishlist] Table ready")
    except Exception as e:
        logger.error(f"[Wishlist] Table init error: {e}", exc_info=True)
        db.rollback()
    finally:
        db.close()


_ensure_wishlist_table()


# ─────────────────────────────────────────────────────────────────────────────
# Single-user CRUD
# ─────────────────────────────────────────────────────────────────────────────


def get_wishlist(user_id: int) -> list[dict]:
    db = SessionLocal()
    try:
        rows = db.execute(
            text("""
                SELECT id, symbol, canonical_symbol, COALESCE(isin, '') AS isin,
                       is_auto_added, notes, added_at, updated_at
                FROM wishlists
                WHERE user_id = :uid
                ORDER BY is_auto_added DESC, symbol ASC
            """),
            {"uid": user_id},
        ).fetchall()
        return [dict(r._mapping) for r in rows]
    finally:
        db.close()

def get_wishlist_analysis(user_id: int, weights: dict = None, lookbacks: dict = None) -> list[dict]:
    weights = weights or {}
    lookbacks = lookbacks or {}

    w_trend = float(weights.get("trend_weight", 20))
    w_mom = float(weights.get("momentum_weight", 30))
    w_val = float(weights.get("valuation_weight", 20))
    w_sea = float(weights.get("seasonality_weight", 15))
    w_risk = float(weights.get("risk_weight", 15))
    w_sum = w_trend + w_mom + w_val + w_sea + w_risk
    if w_sum <= 0:
        w_trend, w_mom, w_val, w_sea, w_risk, w_sum = 20.0, 30.0, 20.0, 15.0, 15.0, 100.0

    from backend.services.engine_price_fetch import fetch_current_prices
    from backend.services.analysis_service import (
        get_momentum_score,
        get_trend_analysis,
        get_mmm_stats,
        get_seasonality_rank,
    )
    from backend.services.holdings_service import get_holding_intel
    import concurrent.futures

    wishlist = get_wishlist(user_id)
    if not wishlist:
        return []

    symbols = [w["symbol"] for w in wishlist]
    current_prices = fetch_current_prices(symbols)

    def _analyze_wl(item):
        sym = item["symbol"]
        ltp = float(current_prices.get(sym, 0.0) or 0.0)

        try:
            intel = get_holding_intel(sym, user_id) or {}
        except Exception:
            intel = {"held": False}

        try:
            momentum = get_momentum_score(sym, lookbacks.get("rsi_period", 14)) or {}
        except Exception:
            momentum = {}

        try:
            trend = get_trend_analysis(sym) or {}
        except Exception:
            trend = {}

        try:
            mmm = get_mmm_stats(sym) or {}
        except Exception:
            mmm = {}

        try:
            seasonal = get_seasonality_rank(sym) or {}
        except Exception:
            seasonal = {}

        impact = {
            "price_levels": {"ltp": ltp},
            "momentum": momentum,
            "trend": trend,
            "mmm": mmm,
            "seasonal": seasonal,
        }

        # 1. Trend Factor
        direction = trend.get("direction", "FLAT")
        streak = int(trend.get("streak", 0) or 0)
        if direction == "UP" and streak >= 3:
            f_trend = 1.0
        elif direction == "DOWN":
            f_trend = 0.0
        else:
            f_trend = 0.5

        # 2. Momentum Factor
        m_signal = momentum.get("signal", "HOLD")
        rsi = float(momentum.get("rsi", 50) or 50)
        if m_signal in ("BUY", "STRONG BUY") and rsi < 70:
            f_mom = 1.0
        elif m_signal in ("SELL", "STRONG SELL") or rsi > 75:
            f_mom = 0.0
        else:
            f_mom = 0.5

        # 3. Valuation Factor
        mean = float(mmm.get("mean", 0) or 0)
        std_dev = float(mmm.get("std_dev", 0) or 0)
        if mean > 0 and ltp > 0:
            dev = (ltp - mean) / std_dev if std_dev > 0 else 0
            if dev < -0.5:
                f_val = 1.0
            elif dev > 1.5:
                f_val = 0.0
            else:
                f_val = 0.5
        else:
            f_val = 0.5

        # 4. Seasonality Factor
        cur_rank = seasonal.get("current_month_rank", "neutral")
        if cur_rank == "best":
            f_sea = 1.0
        elif cur_rank == "worst":
            f_sea = 0.0
        else:
            f_sea = 0.5

        # 5. Risk Factor
        held = intel.get("held", False)
        avg_cost = float(intel.get("avg_buy_price", 0) or 0)
        if held and avg_cost > 0 and ltp > 0:
            sl = avg_cost * 0.90
            gap = (ltp - sl) / ltp * 100 if ltp > 0 else 99
            if gap > 5:
                f_risk = 1.0
            elif 0 < gap <= 5:
                f_risk = 0.0
            else:
                f_risk = 0.5
        else:
            f_risk = 0.5

        raw_weighted = (
            (w_trend * f_trend)
            + (w_mom * f_mom)
            + (w_val * f_val)
            + (w_sea * f_sea)
            + (w_risk * f_risk)
        )
        score_pct = round((raw_weighted / w_sum) * 100.0, 1)

        if score_pct >= 60:
            verdict = "🟢 STRONG BUY" if f_mom == 1.0 else "🟢 BUY"
            action = "High Conviction Setup"
        elif score_pct >= 40:
            verdict = "🟡 NEUTRAL"
            action = "Monitor Setup"
        else:
            verdict = "🔴 AVOID"
            action = "Weak Conviction"

        res = dict(item)
        res["ltp"] = ltp
        res["confidence_score"] = score_pct
        res["confidence"] = score_pct
        res["score"] = score_pct
        res["verdict"] = verdict
        res["actionable_output"] = action
        res["votes"] = score_pct
        res["impact"] = impact
        res["intel"] = intel
        return res

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as executor:
        futures = {executor.submit(_analyze_wl, w): w for w in wishlist}
        for future in concurrent.futures.as_completed(futures):
            try:
                r = future.result()
                if r:
                    results.append(r)
            except Exception as e:
                logger.error(f"[WishlistAnalysis] Exception for item: {e}")

    return sorted(results, key=lambda x: x.get("confidence_score", 0), reverse=True)



def _is_isin_format(val: str) -> bool:
    v = (val or "").strip().upper()
    return len(v) == 12 and v.startswith("IN") and v[2:].isalnum()


def _lookup_canonical_and_isin_from_db(
    db,
    *,
    symbol: str = "",
    isin: str = "",
    user_ids: list[int] | None = None,
) -> tuple[str, str]:
    """
    Resolve (canonical_symbol, isin) from DB mapping / scrip_master_cache tables.
    Returns uppercase strings (may be empty if unknown).
    """
    sym = (symbol or "").strip().upper()
    resolved_isin = (isin or "").strip().upper()
    resolved_can = ""

    # 1. If symbol itself is an ISIN, treat it as resolved_isin
    if not resolved_isin and _is_isin_format(sym):
        resolved_isin = sym

    # 2. If ISIN is still missing and symbol is provided, check user mappings & stock_master_mapping
    if not resolved_isin and sym:
        if user_ids:
            row = db.execute(
                text("""
                    SELECT usm.isin, sm.canonical_symbol
                    FROM user_stock_symbol_mapping usm
                    LEFT JOIN stock_master_mapping sm ON sm.isin = usm.isin
                    WHERE usm.user_id IN :uids
                      AND UPPER(usm.symbol) = :sym
                      AND usm.isin IS NOT NULL AND usm.isin != ''
                    LIMIT 1
                """).bindparams(bindparam("uids", expanding=True)),
                {"uids": list(user_ids), "sym": sym},
            ).first()
            if row:
                resolved_isin = (row.isin or "").strip().upper()
                resolved_can = (row.canonical_symbol or "").strip().upper()

        if not resolved_isin:
            row = db.execute(
                text("""
                    SELECT isin, canonical_symbol
                    FROM stock_master_mapping
                    WHERE UPPER(canonical_symbol) = :sym
                       OR UPPER(standard_name) = :sym
                    LIMIT 1
                """),
                {"sym": sym},
            ).first()
            if row:
                resolved_isin = (row.isin or "").strip().upper()
                resolved_can = (row.canonical_symbol or "").strip().upper()

        if not resolved_isin:
            row = db.execute(
                text("""
                    SELECT isin, symbol_root
                    FROM scrip_master_cache
                    WHERE exch_type = 'C'
                      AND isin IS NOT NULL AND isin != ''
                      AND (UPPER(symbol_root) = :sym OR UPPER(name) = :sym)
                    ORDER BY
                        CASE WHEN exch = 'N' THEN 0 ELSE 1 END,
                        CASE WHEN series = 'EQ' THEN 0 ELSE 1 END
                    LIMIT 1
                """),
                {"sym": sym},
            ).first()
            if row:
                resolved_isin = (row.isin or "").strip().upper()
                if row.symbol_root:
                    resolved_can = row.symbol_root.strip().upper()

    # 3. If ISIN is known but canonical_symbol is missing, look up canonical_symbol by ISIN
    if resolved_isin and not resolved_can:
        row = db.execute(
            text("SELECT canonical_symbol FROM stock_master_mapping WHERE isin = :isin LIMIT 1"),
            {"isin": resolved_isin},
        ).first()
        if row and row.canonical_symbol:
            resolved_can = row.canonical_symbol.strip().upper()

    if resolved_isin and not resolved_can:
        row = db.execute(
            text("""
                SELECT symbol_root, name
                FROM scrip_master_cache
                WHERE isin = :isin AND exch_type = 'C'
                ORDER BY
                    CASE WHEN exch = 'N' THEN 0 ELSE 1 END,
                    CASE WHEN series = 'EQ' THEN 0 ELSE 1 END
                LIMIT 1
            """),
            {"isin": resolved_isin},
        ).first()
        if row:
            resolved_can = (row.symbol_root or (row.name.split()[0] if row.name else "") or "").strip().upper()

    return resolved_can, resolved_isin


def _resolve_symbol_isin(
    db,
    symbol: str,
    canonical: str = "",
    isin: str = "",
    user_ids: list[int] | None = None,
) -> tuple[str, str, str]:
    """
    Normalize (symbol, canonical_symbol, isin) for wishlist storage.
    If symbol was supplied as an ISIN (e.g. INE002A01018), converts symbol to the
    resolved canonical ticker when available.
    """
    raw_sym = (symbol or "").strip().upper()
    raw_can = (canonical or "").strip().upper()
    raw_isin = (isin or "").strip().upper()

    db_can, db_isin = _lookup_canonical_and_isin_from_db(
        db, symbol=raw_sym, isin=raw_isin, user_ids=user_ids
    )
    resolved_isin = raw_isin or db_isin
    resolved_can = db_can or ("" if _is_isin_format(raw_can) else raw_can)

    if _is_isin_format(raw_sym) and resolved_can:
        resolved_sym = resolved_can
    else:
        resolved_sym = raw_sym

    if not resolved_can:
        resolved_can = resolved_sym

    return resolved_sym, resolved_can, resolved_isin


def _upsert_wishlist_item(
    db,
    *,
    scope_col: str,
    scope_id: int,
    symbol: str,
    canonical: str = "",
    isin: str = "",
    is_auto: bool = False,
    notes: str = "",
    user_ids: list[int] | None = None,
) -> dict:
    """
    Shared non-destructive ISIN-aware insert/dedup for both user and group wishlists.
    """
    sym, can, resolved_isin = _resolve_symbol_isin(
        db, symbol, canonical=canonical, isin=isin, user_ids=user_ids
    )
    if not sym:
        return {"status": "error", "message": "Symbol is empty"}

    # Check if this ISIN already exists under any symbol in this scope (no cleanup/delete)
    if resolved_isin:
        existing_rows = db.execute(
            text(f"""
                SELECT id, symbol, canonical_symbol, COALESCE(isin, '') AS isin
                FROM wishlists
                WHERE {scope_col} = :sid
            """),
            {"sid": scope_id},
        ).fetchall()
        for er in existing_rows:
            er_isin = (er.isin or "").strip().upper()
            er_sym = (er.symbol or "").strip().upper()
            er_can = (er.canonical_symbol or "").strip().upper()
            if not er_isin:
                _, er_isin = _lookup_canonical_and_isin_from_db(
                    db, symbol=er_sym, user_ids=user_ids
                )
            if er_isin == resolved_isin or (can and (er_sym == can or er_can == can)):
                if not (er.isin or "").strip() and resolved_isin:
                    db.execute(
                        text("UPDATE wishlists SET isin = :isin, updated_at = NOW() WHERE id = :id"),
                        {"isin": resolved_isin, "id": er.id},
                    )
                    db.commit()
                if er_sym == sym:
                    break
                return {
                    "status": "exists",
                    "symbol": er.symbol,
                    "isin": resolved_isin,
                    "message": f"Already in wishlist as {er.symbol} ({resolved_isin})",
                }

    db.execute(
        text(f"""
            INSERT INTO wishlists
                ({scope_col}, symbol, canonical_symbol, isin, is_auto_added, notes)
            VALUES
                (:sid, :sym, :can, :isin, :auto, :notes)
            ON DUPLICATE KEY UPDATE
                canonical_symbol = IF(
                    canonical_symbol = '' OR canonical_symbol IS NULL,
                    VALUES(canonical_symbol),
                    canonical_symbol
                ),
                isin = IF(
                    isin = '' OR isin IS NULL,
                    VALUES(isin),
                    isin
                ),
                updated_at = NOW()
        """),
        {
            "sid": scope_id,
            "sym": sym,
            "can": can,
            "isin": resolved_isin,
            "auto": 1 if is_auto else 0,
            "notes": notes,
        },
    )
    db.commit()
    return {"status": "added", "symbol": sym, "canonical_symbol": can, "isin": resolved_isin}


def _sync_wishlist_scope(
    db,
    *,
    scope_col: str,
    scope_id: int,
    user_ids: list[int],
) -> dict:
    """
    Non-destructive ISIN-aware sync from EQ holdings/transactions + F&O positions/transactions.
    - Never deletes existing wishlist rows.
    - Deduplicates incoming and existing entries by ISIN (falling back to canonical symbol).
    - Backfills missing `isin` (and refreshes `canonical_symbol` on auto-added rows) safely.
    """
    if not user_ids:
        return {"status": "synced", "total": 0, "added": 0, "eq": 0, "fno": 0}

    eq_rows = db.execute(
        text("""
            SELECT
                UPPER(sym_source.symbol) AS symbol,
                UPPER(COALESCE(
                    NULLIF(TRIM(sm.canonical_symbol), ''),
                    NULLIF(TRIM(sym_source.symbol), ''),
                    ''
                )) AS canonical,
                UPPER(COALESCE(
                    NULLIF(TRIM(usm.isin), ''),
                    NULLIF(TRIM(sym_source.file_isin), ''),
                    ''
                )) AS isin
            FROM (
                SELECT UPPER(symbol) AS symbol, user_id, segment,
                       MAX(COALESCE(NULLIF(TRIM(isin), ''), '')) AS file_isin
                FROM (
                    SELECT symbol, user_id, segment, isin FROM holdings WHERE quantity > 0
                    UNION ALL
                    SELECT symbol, user_id, segment, isin FROM transactions
                ) raw_eq
                GROUP BY UPPER(symbol), user_id, segment
            ) sym_source
            LEFT JOIN user_stock_symbol_mapping usm
                ON  usm.user_id       = sym_source.user_id
                AND UPPER(usm.symbol) = UPPER(sym_source.symbol)
            LEFT JOIN stock_master_mapping sm
                ON sm.isin = COALESCE(NULLIF(TRIM(usm.isin), ''), NULLIF(TRIM(sym_source.file_isin), ''))
            WHERE sym_source.user_id IN :uids
              AND sym_source.segment  = 'EQ'
        """).bindparams(bindparam("uids", expanding=True)),
        {"uids": list(user_ids)},
    ).fetchall()

    fno_rows = db.execute(
        text("""
            SELECT DISTINCT
                UPPER(fno_source.underlying) AS symbol,
                UPPER(fno_source.underlying) AS canonical,
                '' AS isin
            FROM (
                SELECT underlying, user_id FROM fno_open_positions WHERE ABS(open_qty) > 0.001
                UNION
                SELECT underlying, user_id FROM fno_transactions
            ) fno_source
            WHERE fno_source.user_id IN :uids
        """).bindparams(bindparam("uids", expanding=True)),
        {"uids": list(user_ids)},
    ).fetchall()

    # Build deduplicated candidates keyed by ISIN when available, else by canonical/symbol
    candidates: dict[str, dict] = {}
    for r in list(eq_rows) + list(fno_rows):
        raw_sym = (r.symbol or "").strip().upper()
        if not raw_sym:
            continue
        raw_can = (r.canonical or "").strip().upper()
        raw_isin = (r.isin or "").strip().upper()

        db_can, db_isin = _lookup_canonical_and_isin_from_db(
            db, symbol=raw_sym, isin=raw_isin, user_ids=user_ids
        )
        isin = raw_isin or db_isin
        can = db_can or raw_can or raw_sym
        # When ISIN is resolved, store canonical NSE ticker for newly synced entries
        store_sym = can if (isin and can and not _is_isin_format(can)) else raw_sym

        dedup_key = f"ISIN:{isin}" if isin else f"SYM:{can or store_sym}"
        existing_cand = candidates.get(dedup_key)
        if not existing_cand:
            candidates[dedup_key] = {
                "symbol": store_sym,
                "canonical": can,
                "isin": isin,
                "aliases": {raw_sym, store_sym, can},
            }
        else:
            existing_cand["aliases"].update({raw_sym, store_sym, can})
            if not existing_cand["isin"] and isin:
                existing_cand["isin"] = isin
            if can and existing_cand["canonical"] == existing_cand["symbol"] and can != store_sym:
                existing_cand["canonical"] = can

    # Index existing wishlist rows WITHOUT deleting or altering manual entries
    existing_rows = db.execute(
        text(f"""
            SELECT id, symbol, canonical_symbol, COALESCE(isin, '') AS isin, is_auto_added
            FROM wishlists
            WHERE {scope_col} = :sid
        """),
        {"sid": scope_id},
    ).fetchall()

    existing_by_isin: dict[str, object] = {}
    existing_by_sym: dict[str, object] = {}
    existing_by_can: dict[str, object] = {}
    for er in existing_rows:
        er_sym = (er.symbol or "").strip().upper()
        er_can = (er.canonical_symbol or "").strip().upper()
        er_isin = (er.isin or "").strip().upper()
        if not er_isin and er_sym:
            _, er_isin = _lookup_canonical_and_isin_from_db(
                db, symbol=er_sym, user_ids=user_ids
            )
        if er_isin:
            existing_by_isin.setdefault(er_isin, er)
        if er_sym:
            existing_by_sym.setdefault(er_sym, er)
        if er_can:
            existing_by_can.setdefault(er_can, er)

    added = 0
    for cand in candidates.values():
        sym = cand["symbol"]
        can = cand["canonical"]
        isin = cand["isin"]

        matched = None
        if isin and isin in existing_by_isin:
            matched = existing_by_isin[isin]
        if not matched:
            for alias in cand["aliases"]:
                if alias in existing_by_sym:
                    matched = existing_by_sym[alias]
                    break
        if not matched and can and can in existing_by_can:
            matched = existing_by_can[can]

        if matched:
            # Non-destructive backfill of ISIN / canonical on auto-added rows
            m_isin = (matched.isin or "").strip().upper()
            m_can = (matched.canonical_symbol or "").strip().upper()
            updates = []
            params = {"id": matched.id}
            if isin and not m_isin:
                updates.append("isin = :isin")
                params["isin"] = isin
            if matched.is_auto_added == 1 and can and can != m_can:
                updates.append("canonical_symbol = :can")
                params["can"] = can
            if updates:
                db.execute(
                    text(f"UPDATE wishlists SET {', '.join(updates)}, updated_at = NOW() WHERE id = :id"),
                    params,
                )
            continue

        db.execute(
            text(f"""
                INSERT IGNORE INTO wishlists
                    ({scope_col}, symbol, canonical_symbol, isin, is_auto_added)
                VALUES
                    (:sid, :sym, :can, :isin, 1)
            """),
            {"sid": scope_id, "sym": sym, "can": can, "isin": isin},
        )
        added += 1

    db.commit()
    return {
        "status": "synced",
        "total": len(candidates),
        "added": added,
        "eq": len(eq_rows),
        "fno": len(fno_rows),
    }


def add_to_wishlist(
    user_id: int,
    symbol: str,
    canonical: str = "",
    is_auto: bool = False,
    notes: str = "",
    isin: str = "",
) -> dict:
    """
    Insert or update a symbol/ISIN in the user's wishlist.
    Deduplicates by ISIN so future adds won't create duplicate alias rows.
    """
    db = SessionLocal()
    try:
        return _upsert_wishlist_item(
            db,
            scope_col="user_id",
            scope_id=user_id,
            symbol=symbol,
            canonical=canonical,
            isin=isin,
            is_auto=is_auto,
            notes=notes,
            user_ids=[user_id],
        )
    except Exception as e:
        db.rollback()
        return {"status": "error", "message": str(e)}
    finally:
        db.close()


def remove_from_wishlist(user_id: int, symbol: str) -> dict:
    sym = symbol.strip().upper()
    db = SessionLocal()
    try:
        result = db.execute(
            text("DELETE FROM wishlists WHERE user_id = :uid AND symbol = :sym"),
            {"uid": user_id, "sym": sym},
        )
        db.commit()
        if result.rowcount:
            return {"status": "removed", "symbol": sym}
        return {"status": "not_found", "symbol": sym}
    except Exception as e:
        db.rollback()
        return {"status": "error", "message": str(e)}
    finally:
        db.close()


def sync_from_holdings(user_id: int) -> dict:
    """
    Auto-populate the wishlist by ISIN from equity holdings/transactions
    plus F&O underlyings.

    Sets is_auto_added = 1 for inserted rows.
    Does NOT remove existing symbols (no cleanup).
    """
    db = SessionLocal()
    try:
        return _sync_wishlist_scope(
            db,
            scope_col="user_id",
            scope_id=user_id,
            user_ids=[user_id],
        )
    except Exception as e:
        db.rollback()
        return {"status": "error", "message": str(e)}
    finally:
        db.close()


def clear_auto_added(user_id: int) -> dict:
    """Remove all auto-synced symbols; keep manually added ones."""
    db = SessionLocal()
    try:
        result = db.execute(
            text("DELETE FROM wishlists WHERE user_id=:uid AND is_auto_added=1"),
            {"uid": user_id},
        )
        db.commit()
        return {"status": "cleared", "removed": result.rowcount}
    finally:
        db.close()


def clear_all(user_id: int) -> dict:
    """Remove ALL symbols from this user's wishlist."""
    db = SessionLocal()
    try:
        result = db.execute(
            text("DELETE FROM wishlists WHERE user_id=:uid"), {"uid": user_id}
        )
        db.commit()
        return {"status": "cleared", "removed": result.rowcount}
    finally:
        db.close()


# ─────────────────────────────────────────────────────────────────────────────
# Group CRUD
# ─────────────────────────────────────────────────────────────────────────────


def get_group_wishlist(group_id: int) -> list[dict]:
    db = SessionLocal()
    try:
        rows = db.execute(
            text("""
                SELECT id, symbol, canonical_symbol, COALESCE(isin, '') AS isin,
                       is_auto_added, notes, added_at, updated_at
                FROM wishlists
                WHERE group_id = :gid
                ORDER BY is_auto_added DESC, symbol ASC
            """),
            {"gid": group_id},
        ).fetchall()
        return [dict(r._mapping) for r in rows]
    finally:
        db.close()

def get_group_wishlist_analysis(group_id: int, weights: dict = None, lookbacks: dict = None) -> list[dict]:
    weights = weights or {}
    lookbacks = lookbacks or {}
    # Reuse same logic as single user, just different fetch
    from backend.services.engine_price_fetch import fetch_current_prices
    from backend.services.analysis_service import get_momentum_score
    import concurrent.futures
    
    wishlist = get_group_wishlist(group_id)
    if not wishlist:
        return []
        
    symbols = [w["symbol"] for w in wishlist]
    current_prices = fetch_current_prices(symbols)
    
    def _analyze_wl(item):
        sym = item["symbol"]
        ltp = current_prices.get(sym, 0)
        if ltp == 0:
            return None
            
        momentum = get_momentum_score(sym, lookbacks.get("rsi_period", 14))
        rsi = momentum.get("rsi", 50)
        macd = momentum.get("macd_signal", "Neutral")
        
        score = 0
        details = []
        if rsi < 40: score += 1; details.append("RSI Oversold")
        elif rsi > 70: score -= 1; details.append("RSI Overbought")
        if "Bullish" in macd: score += 1; details.append("MACD Bullish")
        elif "Bearish" in macd: score -= 1; details.append("MACD Bearish")
            
        verdict = "NEUTRAL"
        action = "Wait"
        if score >= 1: verdict = "BULLISH"; action = "Consider Buying"
        elif score <= -1: verdict = "BEARISH"; action = "Consider Selling"
            
        res = dict(item)
        res["ltp"] = ltp
        res["verdict"] = verdict
        res["actionable_output"] = action
        res["votes"] = score
        res["vote_details"] = " + ".join(details) if details else "No strong trend"
        return res
        
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        futures = {executor.submit(_analyze_wl, w): w for w in wishlist}
        for future in concurrent.futures.as_completed(futures):
            r = future.result()
            if r: results.append(r)
    return sorted(results, key=lambda x: x["votes"], reverse=True)


def add_to_group_wishlist(
    group_id: int,
    symbol: str,
    canonical: str = "",
    is_auto: bool = False,
    notes: str = "",
    isin: str = "",
) -> dict:
    db = SessionLocal()
    try:
        members = db.execute(
            text("SELECT user_id FROM group_members WHERE group_id=:gid"),
            {"gid": group_id},
        ).fetchall()
        member_uids = [int(m.user_id) for m in members]
        return _upsert_wishlist_item(
            db,
            scope_col="group_id",
            scope_id=group_id,
            symbol=symbol,
            canonical=canonical,
            isin=isin,
            is_auto=is_auto,
            notes=notes,
            user_ids=member_uids or None,
        )
    except Exception as e:
        db.rollback()
        return {"status": "error", "message": str(e)}
    finally:
        db.close()


def remove_from_group_wishlist(group_id: int, symbol: str) -> dict:
    sym = symbol.strip().upper()
    db = SessionLocal()
    try:
        result = db.execute(
            text("DELETE FROM wishlists WHERE group_id=:gid AND symbol=:sym"),
            {"gid": group_id, "sym": sym},
        )
        db.commit()
        if result.rowcount:
            return {"status": "removed", "symbol": sym}
        return {"status": "not_found", "symbol": sym}
    except Exception as e:
        db.rollback()
        return {"status": "error", "message": str(e)}
    finally:
        db.close()


def sync_group_from_holdings(group_id: int) -> dict:
    """
    Auto-populate group wishlist by ISIN from every member's holdings + F&O positions.
    Does NOT remove existing rows (no cleanup).
    """
    db = SessionLocal()
    try:
        members = db.execute(
            text("SELECT user_id FROM group_members WHERE group_id=:gid"),
            {"gid": group_id},
        ).fetchall()
        if not members:
            return {"status": "synced", "total": 0, "added": 0}

        member_uids = [int(m.user_id) for m in members]
        return _sync_wishlist_scope(
            db,
            scope_col="group_id",
            scope_id=group_id,
            user_ids=member_uids,
        )
    except Exception as e:
        db.rollback()
        return {"status": "error", "message": str(e)}
    finally:
        db.close()


def clear_group_auto_added(group_id: int) -> dict:
    db = SessionLocal()
    try:
        result = db.execute(
            text("DELETE FROM wishlists WHERE group_id=:gid AND is_auto_added=1"),
            {"gid": group_id},
        )
        db.commit()
        return {"status": "cleared", "removed": result.rowcount}
    finally:
        db.close()


def clear_group_all(group_id: int) -> dict:
    db = SessionLocal()
    try:
        result = db.execute(
            text("DELETE FROM wishlists WHERE group_id=:gid"), {"gid": group_id}
        )
        db.commit()
        return {"status": "cleared", "removed": result.rowcount}
    finally:
        db.close()


# ─────────────────────────────────────────────────────────────────────────────
# NEW: Sell Call Condition Checks (4 conditions for Wishlist recommendations)
# ─────────────────────────────────────────────────────────────────────────────


def _check_profit_condition_wishlist(
    held: bool, avg_buy_price: float, spot: float
) -> dict:
    """
    CONDITION 1: Profit Check (for Wishlist)
    If you DON'T hold the stock, returns NEUTRAL (can't check profit on non-existent position).
    If you DO hold, checks if in profit.

    Returns: {"status": "✅ PASS" | "⚠️ FAIL" | "⏸️ NEUTRAL", "message": str, ...}
    """
    if not held:
        return {
            "status": "⏸️ NEUTRAL",
            "message": "You don't hold this stock (would need to buy first)",
            "profit_pct": 0.0,
        }

    if not (avg_buy_price > 0 and spot > 0):
        return {
            "status": "⚠️ FAIL",
            "message": "Cannot determine profit (missing price data)",
            "profit_pct": 0.0,
        }

    profit_pct = ((spot - avg_buy_price) / avg_buy_price) * 100

    if profit_pct > 0:
        return {
            "status": "✅ PASS",
            "message": f"Your holding is in profit (+{profit_pct:.1f}%)",
            "profit_pct": round(profit_pct, 2),
        }
    else:
        return {
            "status": "⚠️ FAIL",
            "message": f"Your holding is in loss ({profit_pct:.1f}%). Avoid selling CE.",
            "profit_pct": round(profit_pct, 2),
        }


def _check_market_condition_wishlist(spot: float, high_52w: float, high_6m: float, high_3m: float, high_1m: float) -> dict:
    if spot <= 0:
        return {
            "status": "⚠️ FAIL",
            "message": "Cannot determine highs (missing price)",
            "pct_to_52w_high": 0.0,
        }
    highs = [h for h in [high_52w, high_6m, high_3m, high_1m] if h > 0]
    if not highs:
        return {
            "status": "⚠️ FAIL",
            "message": "No historical high data available",
            "pct_to_52w_high": 0.0,
        }
    closest_high = 0
    closest_pct = 999
    for h in highs:
        pct = ((h - spot) / h) * 100
        if pct < closest_pct:
            closest_pct = pct
            closest_high = h
    if closest_pct <= 5:
        return {
            "status": "✅ PASS",
            "message": f"Near recent high ({100-closest_pct:.1f}%). Good for selling CE.",
            "pct_to_52w_high": round(closest_pct, 2),
        }
    return {
        "status": "⚠️ FAIL",
        "message": f"Still {closest_pct:.1f}% below recent highs. More room to rise.",
        "pct_to_52w_high": round(closest_pct, 2),
    }


def _check_seasonal_condition_wishlist(symbol: str) -> dict:
    """
    CONDITION 3: Seasonal Pattern Check (for Wishlist)
    Checks if current month is BEST or WORST seasonally.
    """
    try:
        from backend.services.analysis_service import get_seasonal_pattern

        db = SessionLocal()
        try:
            row = db.execute(
                text("""
                    SELECT scrip_code FROM scrip_master_cache
                    WHERE UPPER(symbol_root) = :sym
                    AND scrip_code IS NOT NULL
                    LIMIT 1
                """),
                {"sym": symbol.upper()},
            ).first()

            if not row or not row.scrip_code:
                return {
                    "status": "✅ READY",
                    "message": "Seasonal data not available. Proceed.",
                    "season_rank": "neutral",
                }

            scrip_code = int(row.scrip_code)
        finally:
            db.close()

        # Get seasonal pattern
        seasonal = get_seasonal_pattern(scrip_code)
        rank = seasonal.get("current_month_rank", "neutral")
        best_month = seasonal.get("best_month", "")
        worst_month = seasonal.get("worst_month", "")

        if rank == "best":
            return {
                "status": "⏸️ WAIT",
                "message": f"Currently in {best_month} (BEST seasonal month). WAIT for rally.",
                "season_rank": "best",
            }
        elif rank == "worst":
            return {
                "status": "✅ READY",
                "message": f"Currently in {worst_month} (WORST seasonal month). IMMEDIATELY sell CE.",
                "season_rank": "worst",
            }
        else:
            return {
                "status": "✅ READY",
                "message": f"Neutral seasonal month. Proceed.",
                "season_rank": "neutral",
            }

    except Exception as e:
        logger.debug(f"[Wishlist Seasonal] Error for {symbol}: {e}")
        return {
            "status": "✅ READY",
            "message": "Seasonal check skipped. Proceed.",
            "season_rank": "neutral",
        }


def _check_lot_size_condition_wishlist(symbol: str, eq_qty: float = 0) -> dict:
    """
    CONDITION 4: Lot Size Check (for Wishlist)
    Verifies F&O lot exists AND user has enough shares.
    """
    try:
        from backend.services.scrip_master_db import get_lot_size_for_expiry
        lot_size, _ = get_lot_size_for_expiry(symbol, min_dte_days=0)

        if lot_size <= 0:
            return {
                "status": "⚠️ FAIL",
                "message": "No F&O contracts available for this stock",
                "lot_exists": False,
                "lot_size": 0,
                "qty_available": int(eq_qty),
            }

        qty_available = int(eq_qty)

        # Check lot completeness
        if qty_available >= lot_size:
            complete_lots = qty_available // lot_size
            return {
                "status": "✅ PASS",
                "message": f"F&O available ({lot_size} lot). You have {complete_lots} complete lot(s).",
                "lot_exists": True,
                "lot_size": lot_size,
                "qty_available": qty_available,
            }
        else:
            return {
                "status": "⚠️ FAIL",
                "message": f"You have {qty_available} shares, need {lot_size} for 1 lot.",
                "lot_exists": True,
                "lot_size": lot_size,
                "qty_available": qty_available,
            }
    except Exception as e:
        logger.debug(f"[Wishlist LotSize] Error for {symbol}: {e}")
        return {
            "status": "⚠️ FAIL",
            "message": "Cannot verify F&O availability",
            "lot_exists": False,
            "lot_size": 0,
            "qty_available": int(eq_qty),
        }


def _evaluate_sell_call_conditions_wishlist(
    symbol: str,
    held: bool,
    avg_buy_price: float,
    spot: float,
    high_52w: float,
    high_6m: float = 0,
    high_3m: float = 0,
    high_1m: float = 0,
    eq_qty: float = 0,
) -> dict:
    """
    MAIN EVALUATION LOGIC (for Wishlist)
    Combines all 4 conditions into a SELL_CE verdict.

    Returns: {
        "can_sell_ce": True/False,
        "verdict": "✅ READY TO SELL CE" | "⚠️ AVOID SELLING CE" | "⏸️ WAIT FOR TRIGGER",
        "confidence_score": 1-5,
        "reason": str,
        "conditions": {...},
    }
    """
    # Evaluate each condition
    profit_check = _check_profit_condition_wishlist(held, avg_buy_price, spot)
    market_check = _check_market_condition_wishlist(spot, high_52w, high_6m, high_3m, high_1m)
    seasonal_check = _check_seasonal_condition_wishlist(symbol)
    lot_check = _check_lot_size_condition_wishlist(symbol, eq_qty)

    # Count passes and fails
    all_checks = [profit_check, market_check, seasonal_check, lot_check]
    pass_count = sum(1 for c in all_checks if c["status"].startswith("✅"))
    fail_count = sum(1 for c in all_checks if c["status"].startswith("⚠️"))
    wait_count = sum(1 for c in all_checks if c["status"].startswith("⏸️"))

    # Decision logic
    if not held:
        # If you don't hold the stock, you can't sell CE
        verdict = "⚠️ AVOID SELLING CE"
        reason = "You don't hold this stock. Buy first, then sell CE."
        confidence = 1
        can_sell_ce = False

    elif lot_check["status"].startswith("⚠️"):
        # If lot doesn't exist or insufficient shares
        verdict = "⚠️ AVOID SELLING CE"
        reason = lot_check["message"]
        confidence = 1
        can_sell_ce = False

    elif profit_check["status"].startswith("⚠️"):
        # If in loss, AVOID
        verdict = "⚠️ AVOID SELLING CE"
        reason = profit_check["message"]
        confidence = 1
        can_sell_ce = False

    elif wait_count > 0:  # seasonal is WAIT
        # If WAIT condition, WAIT overall
        verdict = "⏸️ WAIT FOR TRIGGER"
        reason = seasonal_check["message"] + " Then sell CE."
        confidence = 2
        can_sell_ce = False

    elif pass_count == 4:
        # All 4 conditions pass
        verdict = "✅ READY TO SELL CE"
        reason = "All conditions favorable: profitable, market at ATH, good season, lot available. Sell CE now."
        confidence = 5
        can_sell_ce = True

    elif pass_count >= 2:
        # At least 2 conditions pass
        verdict = "✅ READY TO SELL CE"
        failed_reasons = [
            c["message"] for c in all_checks if c["status"].startswith("⚠️")
        ]
        reason = "Most conditions favorable. " + "; ".join(failed_reasons[:1])
        confidence = 3
        can_sell_ce = True

    else:
        # Multiple unfavorable conditions
        verdict = "⚠️ AVOID SELLING CE"
        failed_reasons = [
            c["message"] for c in all_checks if c["status"].startswith("⚠️")
        ]
        reason = "; ".join(failed_reasons[:2])
        confidence = 1
        can_sell_ce = False

    return {
        "can_sell_ce": can_sell_ce,
        "verdict": verdict,
        "reason": reason,
        "confidence_score": confidence,
        "conditions": {
            "profit": profit_check,
            "market": market_check,
            "seasonal": seasonal_check,
            "lot_size": lot_check,
        },
    }
