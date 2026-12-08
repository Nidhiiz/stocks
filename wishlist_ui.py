"""
wishlist_ui.py  — v4  (Decision Co-Pilot Edition)
====================================================
Key changes vs v3:
  ① Decision Matrix rendered FIRST in Why? dropdown — verdict before data
  ② Confidence Score 2/5 now shows expandable pass/fail breakdown per criterion
  ③ buy_date = 0.0 / None → displayed as "—" not "0.0"
  ④ "Hold" renamed to "Wait for Trigger" with concrete price levels stated
  ⑤ Statistics tab: "Your Position vs History" narrative card
  ⑥ Analyst tab: "Technical Alignment" narrative connecting signals to your cost
  ⑦ Seasonality tab: "Projection Impact on Your Holding" card
  ⑧ Suggestion tab unchanged (already functional)
"""
from __future__ import annotations

import time
import streamlit as st
import pandas as pd
import plotly.graph_objects as go
import api_client
import logging
logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────────────────────

_MONTH_NAMES = ["Jan","Feb","Mar","Apr","May","Jun",
                "Jul","Aug","Sep","Oct","Nov","Dec"]

def _is_current_fy(buy_date) -> bool:
    """Check if buy_date falls in the ongoing Financial Year (Apr 1 - Mar 31)."""
    if not buy_date:
        return False
    try:
        from datetime import datetime
        today = datetime.now()
        # Determine FY start. If today is Apr-Dec, FY started this year. 
        # If today is Jan-Mar, FY started last year.
        fy_start_year = today.year if today.month >= 4 else today.year - 1
        fy_start = datetime(fy_start_year, 4, 1)
        
        buy_dt = datetime.fromisoformat(str(buy_date)[:10])
        return buy_dt >= fy_start
    except Exception:
        return False
    
def _get_fy_label(buy_date) -> str:
    """Convert a buy_date (YYYY-MM-DD or similar) into Indian FY label e.g. '24-25'."""
    if not buy_date:
        return "—"
    s = str(buy_date).strip()
    if s[:10] in ("0", "0.0", "None", "nan", ""):
        return "—"
    try:
        from datetime import datetime as _dt
        dt = _dt.strptime(s[:10], "%Y-%m-%d")
        year, month = dt.year, dt.month
        if month >= 4:
            return f"{str(year)[-2:]}-{str(year + 1)[-2:]}"
        else:
            return f"{str(year - 1)[-2:]}-{str(year)[-2:]}"
    except Exception:
        return "—"

def _get_personalized_verdict(impact, intel, symbol, profit_target_slider: float = 10.0, ca_events: list = None):
    """Extract personalized verdict from impact and intel data. Returns (verdict_str, confidence_score)."""
    price_levels = impact.get("price_levels", {})
    momentum = impact.get("momentum", {})
    trend = impact.get("trend", {})
    analyst = impact.get("analyst", {})
    analysis = analyst.get("analysis", {})
    plan = analysis.get("trading_plan", {})
    mmm_stats = impact.get("mmm", {})
    seasonal_rank = impact.get("seasonal", {}).get("current_month_rank", "neutral")

    ltp = float(price_levels.get("ltp", 0) or 0)
    held = intel.get("held", False)
    avg_cost = float(intel.get("avg_buy_price", 0) or 0)
    qty = float(intel.get("qty", 0) or 0)
    pnl = float(intel.get("pnl", 0) or 0)
    pnl_pct = float(intel.get("pnl_pct", 0) or 0)
    term = intel.get("term", "SHORT")
    buy_date = intel.get("buy_date", "")

    buy_t1 = float(plan.get("buy_target_1", 0) or 0)
    buy_sl = float(plan.get("buy_stop_loss", 0) or 0)
    sell_t1 = float(plan.get("sell_target_1", 0) or 0)

    # Check for imminent earnings risk
    has_earnings_soon = False
    if ca_events:
        for ev in ca_events:
            if str(ev.get("event_type", "")).upper() == "RESULTS" and ev.get("days_left", 999) <= 7:
                has_earnings_soon = True
                break

    # Personalized Targets
    personalized_sell = 0.0
    personalized_sl = 0.0
    if held and avg_cost > 0:
        personalized_sell = avg_cost * (1 + (profit_target_slider / 100.0))
        personalized_sl = avg_cost * 0.90
    sell_t1 = sell_t1 or personalized_sell
    buy_sl = buy_sl or personalized_sl

    # Current FY profit > target (Always allowed to book profit before earnings!)
    if held and _is_current_fy(buy_date) and pnl_pct > float(profit_target_slider):
        return "📈 BOOK PROFIT", 5

    # If results are due within 7 days, urge caution
    if has_earnings_soon:
        return "⚠️ EARNINGS WATCH", 3

    # Underwater (In Loss)
    if held and ltp < avg_cost:
        mean_val = float(mmm_stats.get("mean", 0) or 0)
        std_val = float(mmm_stats.get("std_dev", 0) or 0)
        deviation = (ltp - mean_val) / std_val if std_val > 0 else 0
        
        # ⭐ NEW: Check if this stock even has F&O before suggesting SELL PE
        fno_info = api_client.get_fno_info(symbol)
        fno_available = fno_info.get("fno_available", False)

        if deviation < -1.5:
            return "💰 BUY MORE", 4
        else:
            if not fno_available:
                return "⏳ NO F&O (Can't Sell PE)", 2
            else:
                return "📉 SELL PE", 3
            
    # Not held (align with _render_decision_matrix priorities)
    if not held:
        high_52w = float(price_levels.get("high_52w", 0) or 0)
        mean_val = float(mmm_stats.get("mean", 0) or 0)

        if buy_t1 > 0 and sell_t1 > 0 and sell_t1 > buy_t1:
            return "🟢 BUY TRIGGER", 4
        elif momentum.get("signal") in ("BUY", "STRONG BUY") and trend.get("direction") == "UP":
            return "🟢 STRONG BUY", 3
        elif high_52w > 0 and ltp > 0 and ((high_52w - ltp) / high_52w * 100) >= 10:
            return "💎 ACCUMULATE", 3
        elif mean_val > 0 and ltp > 0 and abs((ltp - mean_val) / mean_val * 100) <= 5:
            return "⚖️ FAIR VALUE", 3
        else:
            return "👀 MONITOR", 2

    # Held & In Profit (under 10%)
    if held and ltp > avg_cost:
        if momentum.get("signal") in ("BUY", "STRONG BUY") and seasonal_rank == "best":
            return "🚀 HOLD", 5
        else:
            return "👀 MONITOR", 3

    return "⏳ WAIT", 2

_SIGNAL_COLOR = {
    "STRONG BUY":  "#00c853",
    "BUY":         "#69f0ae",
    "HOLD":        "#ffd740",
    "SELL":        "#ff6d00",
    "STRONG SELL": "#d50000",
    "MONITOR":     "#78909c",
    "NEUTRAL":     "#78909c",
    "SELL_CE":     "#00b0ff",
    "SELL_PE":     "#ff6d00",
    "SQUARE_OFF":  "#00c853",
    "ROLLOVER":    "#ffd740",
    "EARNINGS":    "#ff9800",
    "WATCH":       "#ff9800",
    "ACCUMULATE":  "#ba68c8",
    "FAIR":        "#64b5f6",
}

_SUGGESTION_LABEL = {
    "SELL_CE":   "📉 Sell CE",
    "SELL_PE":   "📈 Sell PE",
    "SQUARE_OFF":"✅ Square Off",
    "ROLLOVER":  "🔄 Rollover",
    "NEUTRAL":   "⏸ Neutral",
}

_SENTIMENT_EMOJI = {
    "positive": "🟢",
    "negative": "🔴",
    "neutral":  "🟡",
}

# ─────────────────────────────────────────────────────────────────────────────
# Cached loaders
# ─────────────────────────────────────────────────────────────────────────────

@st.cache_data(ttl=300, show_spinner=False)
def cached_impact(symbol: str, user_id: int = 0) -> dict:
    try:
        return api_client.get_impact(symbol, user_id if user_id else None)
    except Exception as e:
        logger.error(f"[WishlistUI] cached_impact error for {symbol}: {e}")
        return {}


@st.cache_data(ttl=300, show_spinner=False)
def cached_impact_quick_batch(symbols_key: str, user_id: int = 0) -> dict:
    syms = [s.strip() for s in symbols_key.split(",") if s.strip()]
    if not syms:
        return {}
    try:
        return api_client.get_impact_quick_batch(syms, user_id if user_id else None)
    except Exception as e:
        logger.error(f"[WishlistUI] cached_impact_quick_batch error: {e}")
        return {}


@st.cache_data(ttl=60, show_spinner=False)
def cached_suggestion(symbol: str, user_id: int = 0) -> dict:
    try:
        return api_client.get_suggestion(symbol, user_id, spot=0.0)
    except Exception as e:
        logger.error(f"[WishlistUI] cached_suggestion error for {symbol}: {e}")
        return {}


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _safe_date(val) -> str:
    """Return date string or '—', never '0.0' or None."""
    if not val:
        return "—"
    s = str(val).strip()
    if s in ("0", "0.0", "None", "nan", ""):
        return "—"
    return s[:10]  # trim to YYYY-MM-DD


def _get_chart_data(symbol: str, days: int) -> pd.DataFrame | None:
    try:
        import yfinance as yf
        period_map = {30: "1mo", 90: "3mo", 180: "6mo", 365: "1y"}
        period = period_map.get(days, "1mo")
        sym = symbol.upper()
        for suffix in [".NS", ".BO"]:
            ticker = yf.Ticker(f"{sym}{suffix}")
            df = ticker.history(period=period)
            if not df.empty:
                df = df.reset_index()
                if "Date" in df.columns:
                    df.rename(columns={"Date": "Datetime"}, inplace=True)
                return df
        return None
    except Exception as e:
        logger.error(f"[WishlistUI] _get_chart_data error: {e}")
        return None


def _trend_arrow(trend: dict) -> str:
    d = trend.get("direction", "FLAT")
    s = trend.get("streak", 0)
    if d == "UP":
        return f"▲ {s}d"
    if d == "DOWN":
        return f"▼ {s}d"
    return "─"


def _confidence_badge(score: float | int) -> str:
    try:
        val = float(score)
    except Exception:
        val = 0.0

    if val <= 5.0 and val > 0:
        val = val * 20.0

    if val >= 60.0:
        color = "#00c853"
        bg = "#00c85322"
        label = "High"
    elif val >= 40.0:
        color = "#ffd740"
        bg = "#ffd74022"
        label = "Fair"
    else:
        color = "#d50000"
        bg = "#d5000022"
        label = "Low"

    return (
        f"<span style='background:{bg};color:{color};border:1px solid {color};"
        f"padding:2px 8px;border-radius:10px;font-size:11px;font-weight:800;'>"
        f"{val:.0f}% {label}</span>"
    )



def _pct_badge(pct: float) -> str:
    color = "#00c853" if pct >= 0 else "#d50000"
    sign  = "+" if pct >= 0 else ""
    return f"<span style='color:{color};font-weight:700;'>{sign}{pct:.2f}%</span>"


def _fmt_inr(v) -> str:
    try:
        n = float(v)
        return f"₹{n:,.2f}"
    except Exception:
        return "—"


def _fmt_num(v, fmt: str = ".1f", suffix: str = "") -> str:
    """Format a numeric value safely, returning '—' when None, NaN, or non-numeric."""
    try:
        if v is None:
            return "—"
        n = float(v)
        if n != n:
            return "—"
        return f"{format(n, fmt)}{suffix}"
    except Exception:
        return "—"


def _get_quick_data(symbol: str, user_id: int = 0) -> dict:
    cache_key = f"_ql_{symbol}"
    cached = st.session_state.get(cache_key)
    if cached:
        return cached
    try:
        data = cached_impact(symbol, user_id)
        st.session_state[cache_key] = {
            "price":    data.get("price_levels", {}),
            "trend":    data.get("trend", {}),
            "momentum": data.get("momentum", {}),
        }
    except Exception:
        st.session_state[cache_key] = {"price": {}, "trend": {}, "momentum": {}}
    return st.session_state[cache_key]


def _load_prices_batch(rows: list, entity_id: int, is_group: bool, wl_cache_key: str) -> int:
    symbols = [r.get("symbol", "") for r in rows if r.get("symbol")]
    if not symbols:
        return 0

    uid = 0 if is_group else entity_id
    symbols_key = ",".join(sorted(set(symbols)))
    loaded = 0

    try:
        batch = cached_impact_quick_batch(symbols_key, uid)
        for sym, data in batch.items():
            if not isinstance(data, dict):
                continue
            price_levels = data.get("price_levels", {}) or {}
            trend        = data.get("trend", {}) or {}
            momentum     = data.get("momentum", {}) or {}
            mmm          = data.get("mmm", {}) or {}
            mmm_1m       = data.get("mmm_1m", {}) or {}
            st.session_state[f"_ql_{sym}"] = {
                "price": price_levels, "trend": trend, "momentum": momentum, "mmm": mmm, "mmm_1m": mmm_1m,
            }
            if float(price_levels.get("ltp", 0) or 0) > 0:
                loaded += 1
    except Exception as e:
        logger.error(f"[WishlistUI] quick-batch error: {e}")

    missing = [
        sym for sym in symbols
        if float((st.session_state.get(f"_ql_{sym}") or {}).get("price", {}).get("ltp", 0) or 0) == 0
    ]
    if missing:
        try:
            prices_wc = api_client.fetch_prices_with_change(missing)
            for sym in missing:
                pd_data  = prices_wc.get(sym) or {}
                ltp      = float(pd_data.get("price", 0) or 0)
                pct      = float(pd_data.get("pct_change", 0) or 0)
                price_levels = {"ltp": ltp, "change_pct": pct} if ltp > 0 else {}
                existing = st.session_state.get(f"_ql_{sym}") or {}
                st.session_state[f"_ql_{sym}"] = {
                    "price":    price_levels if price_levels else existing.get("price", {}),
                    "trend":    existing.get("trend", {}),
                    "momentum": existing.get("momentum", {}),
                    "mmm":      existing.get("mmm", {}),
                }
                if ltp > 0:
                    loaded += 1
        except Exception as e:
            logger.error(f"[WishlistUI] fetch_prices_with_change fallback error: {e}")

    for sym in symbols:
        if f"_ql_{sym}" not in st.session_state:
            st.session_state[f"_ql_{sym}"] = {"price": {}, "trend": {}, "momentum": {}, "mmm": {}}

    st.session_state[f"prices_loaded_{wl_cache_key}"] = True
    return loaded


# ─────────────────────────────────────────────────────────────────────────────
# NEW: Decision Matrix — rendered first in Why? dropdown
# ─────────────────────────────────────────────────────────────────────────────
def _is_short_term(buy_date: str | None) -> bool:
    """
    Check if stock was bought after April 1st of current year.
    Short-term = bought in current FY (after April 1st)
    """
    if not buy_date:
        return False
    
    try:
        from datetime import datetime
        
        buy_dt = datetime.fromisoformat(str(buy_date)[:10])
        current_year = datetime.now().year
        fy_start = datetime(current_year, 4, 1)
        return buy_dt >= fy_start
    except Exception:
        return False
 
 
def _check_short_term_profit_rule(
    held: bool,
    term: str,
    pnl: float,
    buy_date: str | None
) -> tuple[bool, str]:
    """CUSTOM RULE 1: Force SELL if short-term profit >= min_profit"""
    if not held or term != "SHORT":
        return False, ""
    
    MIN_PROFIT = st.session_state.get("_wishlist_min_profit", 10000.0)
    
    if pnl >= MIN_PROFIT and _is_short_term(buy_date):
        reason = (
            f"🔥 CUSTOM RULE TRIGGERED: Short-term profit (₹{pnl:,.0f}) ≥ ₹{MIN_PROFIT:,.0f}. "
            f"Lock profit now before tax year-end to secure gains at 20% STCG."
        )
        return True, reason
    
    return False, ""
 
 
def _check_low_price_buy_more_rule(
    held: bool,
    avg_cost: float,
    ltp: float,
    price_levels: dict
) -> tuple[bool, str]:
    """CUSTOM RULE 2: Suggest BUY MORE if underwater + at 10% lowest"""
    if not held or ltp <= 0 or avg_cost <= 0:
        return False, ""
    
    if ltp >= avg_cost:  # Not underwater
        return False, ""
    
    low_1m = float(price_levels.get("low_1m", 0) or 0)
    low_3m = float(price_levels.get("low_3m", 0) or 0)
    low_6m = float(price_levels.get("low_6m", 0) or 0)
    low_52w = float(price_levels.get("low_52w", 0) or 0)
    
    period_lows = [x for x in [low_1m, low_3m, low_6m, low_52w] if x > 0]
    if not period_lows:
        return False, ""
    
    lowest_price = min(period_lows)
    price_threshold = lowest_price * 1.10
    
    if ltp <= price_threshold:
        discount_pct = round((avg_cost - ltp) / avg_cost * 100, 1)
        reason = (
            f"💰 CUSTOM RULE TRIGGERED: Price ₹{ltp:,.4f} is at 10% LOWEST of recent periods "
            f"(lowest: ₹{lowest_price:,.2f}). Position underwater by {discount_pct}%. "
            f"Strong buying opportunity to average down."
        )
        return True, reason
    
    return False, ""

def _render_decision_matrix(symbol: str, impact: dict, intel: dict, entity_id: int, profit_target_slider: float = 10.0, sug: dict = None):
    """
    Top-level verdict card: tells the user exactly what to do and why.
    Rendered before all other tabs so the action is never buried.
    """
    if sug is None:
        sug = {}
        
    price_levels = impact.get("price_levels", {})
    momentum     = impact.get("momentum", {})
    analyst      = impact.get("analyst", {})
    trend = impact.get("trend", {}) 
    analysis     = analyst.get("analysis", {})
    plan         = analysis.get("trading_plan", {})
    corp_events  = impact.get("corp_events", [])

    ltp       = float(price_levels.get("ltp", 0) or 0)
    held      = intel.get("held", False)
    avg_cost  = float(intel.get("avg_buy_price", 0) or 0)
    qty       = float(intel.get("qty", 0) or 0)
    pnl       = float(intel.get("pnl", 0) or 0)
    pnl_pct   = float(intel.get("pnl_pct", 0) or 0)
    term      = intel.get("term", "SHORT")

    buy_t1    = float(plan.get("buy_target_1", 0) or 0)
    buy_sl    = float(plan.get("buy_stop_loss", 0) or 0)
    sell_t1   = float(plan.get("sell_target_1", 0) or 0)

    # ⭐ NEW: Generate Personal Targets based on YOUR entry price.
    personalized_buy_t1 = 0.0
    personalized_sell_t1 = 0.0
    personalized_sl = 0.0
    
    if held and avg_cost > 0:
        # Personal Rule: Sell if you hit +5% profit (Short Term) or +10% (Long Term)
        personalized_sell_t1 = avg_cost * 1.05 if term == "SHORT" else avg_cost * 1.10
        # Personal Rule: Cut loss if you hit -10%
        personalized_sl = avg_cost * 0.90
        # Personal Rule: Buy more only if price dips 15% below your cost
        personalized_buy_t1 = avg_cost * 0.85

    # Use External API targets if they exist. If not, use our personalized targets.
    buy_t1 = buy_t1 or personalized_buy_t1
    buy_sl = buy_sl or personalized_sl
    sell_t1 = sell_t1 or personalized_sell_t1

    # ⭐ CRITICAL: Define this so Python doesn't crash when you check a stock you don't hold.
    sell_target_valid = (
        sell_t1 > 0
        and (buy_t1 <= 0 or sell_t1 > buy_t1)
        and (ltp <= 0 or sell_t1 > ltp)
    )

    # ── Determine verdict ───────────────────────────────────────────────────
    verdict        = "WAIT FOR TRIGGER"
    verdict_color  = "#ffd740"
    verdict_emoji  = "⏳"
    action_lines   = []
    rule_text      = ""
    
    # Get MMM stats for statistical oversold check
    mmm_stats = impact.get("mmm", {})
    mean_val = float(mmm_stats.get("mean", 0) or 0)
    std_val = float(mmm_stats.get("std_dev", 0) or 0)
    
    # Get 52-week stats for range plays
    high_52w = float(price_levels.get("high_52w", 0) or 0)
    low_52w = float(price_levels.get("low_52w", 0) or 0)
    
    seasonal_rank = impact.get("seasonal", {}).get("current_month_rank", "neutral")

    has_corp_event = bool(corp_events)

    # ⭐ F&O RISK OVERRIDE (HIGHEST PRIORITY)
    if sug.get("signal") == "SQUARE_OFF":
        verdict       = "🚨 SQUARE OFF (Urgent Risk)"
        verdict_color = "#ff4444"
        verdict_emoji = "🚨"
        rule_text     = "⚠️ EXPIRING F&O POSITION IN LOSS"
        action_lines = [sug.get("reason", "Square off immediately to cut losses.")]

    # ⭐ HELD & PROFIT LOGIC
    elif held and avg_cost > 0 and ltp >= avg_cost:
        if _is_current_fy(intel.get("buy_date")):
            if pnl_pct > profit_target_slider:
                verdict       = "📈 BOOK PROFIT (Current FY STCG Lock-in)"
                verdict_color = "#00c853"
                verdict_emoji = "✅"
                rule_text     = "🔥 CURRENT FY PROFIT LOCK RULE TRIGGERED"
                action_lines = [
                    f"You bought this stock in the current FY and it's up +{pnl_pct:.1f}%.",
                    f"Lock in profits now at 20% STCG tax instead of risking a pullback.",
                    f"**Action:** Place a SELL order at market price ₹{ltp:,.4f}."
                ]
            else:
                verdict       = f"⏳ MONITOR (Under {profit_target_slider}% Profit)"
                verdict_color = "#ffd740"
                verdict_emoji = "⏳"
                rule_text     = f"📊 MONITORING FOR +{profit_target_slider}% TARGET"
                action_lines = [
                    f"Profit is under {profit_target_slider}% ({pnl_pct:.1f}%). Wait for the {profit_target_slider}% threshold to be breached."
                ]
                # Safety check: if target is low but trend is strong bullish
                if profit_target_slider < 8 and trend.get("direction") == "UP" and trend.get("streak", 0) >= 3:
                    action_lines.append("⚠️ **Target is low, but Trend is Strong Bullish – Consider raising your target to let winners run.**")
        else:
            xirr = float(intel.get("xirr_approx", 0.0) or 0.0)
            if xirr > profit_target_slider:
                verdict       = f"📈 BOOK PROFIT (XIRR > {profit_target_slider}% Target)"
                verdict_color = "#00c853"
                verdict_emoji = "🎯"
                rule_text     = "🎯 LONG-TERM COMPOUNDER (PROFIT TARGET REACHED)"
                action_lines = [
                    f"You have held this stock for over a year. Annualized returns are {xirr:.1f}%.",
                    f"Since it has beaten your {profit_target_slider}% annualized benchmark, it's a great time to secure long-term gains."
                ]
            else:
                verdict       = "🤝 HOLD (Long-term Compounder)"
                verdict_color = "#69f0ae"
                verdict_emoji = "🤝"
                rule_text     = "🌱 LONG-TERM COMPOUNDER (HOLDING)"
                action_lines = [
                    f"Annualized returns are {xirr:.1f}% (under 12%).",
                    f"It is still compounding effectively. Let the position run for the long-term."
                ]

    # ⭐ UNDERWATER LOGIC
    elif held and avg_cost > 0 and ltp < avg_cost:
        low_52w = float(price_levels.get("low_52w", 0) or 0)
        is_deep_oversold = mean_val > 0 and ((ltp - mean_val) / mean_val * 100) < -15
        is_near_52w_low = low_52w > 0 and ltp <= low_52w * 1.05
        
        if is_deep_oversold or is_near_52w_low:
            if is_near_52w_low:
                verdict       = "💰 BUY MORE (Near 52W Low)"
                verdict_color = "#4caf50"
                verdict_emoji = "💰"
                rule_text     = "📊 PRICE IS NEAR 52W LOW – ACCUMULATE"
            else:
                verdict       = "💰 BUY MORE (Oversold)"
                verdict_color = "#4caf50"
                verdict_emoji = "💰"
                rule_text     = "📊 PRICE IS DEEPLY OVERSOLD – ACCUMULATE"
            
            action_lines = []
            if is_deep_oversold:
                deviation_pct = (ltp - mean_val) / mean_val * 100
                action_lines.append(f"Current ₹{ltp:,.2f} is {abs(deviation_pct):.1f}% below 90-day mean (₹{mean_val:,.2f}).")
            if is_near_52w_low:
                action_lines.append(f"Price (₹{ltp:,.4f}) is within 5% of its 52-week low (₹{low_52w:,.4f}).")
                
            action_lines.append(f"Underwater by ₹{abs(pnl):,.0f} ({pnl_pct:.1f}%). This is a classic 'buy the dip' setup.")
            action_lines.append(f"**Action:** Add to your position now. Scale in: 50% immediately, 50% on further dips.")
        else:
            verdict       = "🧘 SELL PE (Reduce Cost Basis)"
            verdict_color = "#ff6d00"
            verdict_emoji = "🧘"
            rule_text     = "⚡ UNDERWATER – GENERATE INCOME"
            action_lines = [
                f"Underwater by {abs(pnl_pct):.1f}% (₹{abs(pnl):,.0f}). Not deep enough for recovery yet.",
                f"Sell an ATM Put to generate premium income and lower your effective cost.",
                f"**Action:** Consider selling 1 PE contract per 100 shares."
            ]

    # ⭐ NEW RULE 3: Not held (API targets first, then technicals, then statistical)
    elif not held:
        # Priority 1: API targets (if available)
        if buy_t1 > 0 and sell_t1 > 0 and sell_target_valid:
            verdict       = "🟢 BUY TRIGGER HIT (Analyst Signal)"
            verdict_color = "#69f0ae"
            verdict_emoji = "🟢"
            upside_pct    = round((sell_t1 - ltp) / ltp * 100, 1) if ltp > 0 else 0
            action_lines = [
                f"Analyst Buy Target at ₹{buy_t1:,.4f} has been hit.",
                f"Upside to Sell Target is {upside_pct:.1f}%.",
                f"**Rule:** Enter only if momentum confirms. Check Confidence ≥ 3/5."
            ]
        # Priority 2: Technical setup (momentum + trend bullish)
        elif momentum.get("signal") in ("BUY", "STRONG BUY") and trend.get("direction") == "UP":
            verdict       = "🟢 STRONG BUY (Technical Setup)"
            verdict_color = "#69f0ae"
            verdict_emoji = "📊"
            action_lines = [
                f"No external analyst target available, but local technicals are strong.",
                f"Momentum Signal: {momentum.get('signal')}, Trend: {trend.get('direction')}",
                f"**Rule:** Enter with a tight stop-loss (5% below current price)."
            ]
        # Priority 3: 52W low play (if 10%+ below high)
        else:
            if high_52w > 0 and ltp > 0:
                discount_from_high = (high_52w - ltp) / high_52w * 100
                
                if discount_from_high >= 10:
                    verdict       = "💎 ACCUMULATE (52W Low Play)"
                    verdict_color = "#ba68c8"
                    verdict_emoji = "💎"
                    rule_text     = f"💎 PRICE IS {discount_from_high:.1f}% BELOW 52-WEEK HIGH – ENTRY SETUP"
                    action_lines = [
                        f"Current ₹{ltp:,.2f} is {discount_from_high:.1f}% below 52-week high (₹{high_52w:,.2f}).",
                        f"This stock is at {((ltp - low_52w) / (high_52w - low_52w) * 100):.0f}% of its 52-week range.",
                        f"**Action:** Build position gradually. Start with 30% of intended allocation."
                    ]
                # Priority 4: Fair value entry (if at historical mean)
                elif mean_val > 0:
                    deviation_pct = (ltp - mean_val) / mean_val * 100
                    
                    if abs(deviation_pct) <= 5:
                        verdict       = "⚖️ FAIR VALUE ENTRY"
                        verdict_color = "#64b5f6"
                        verdict_emoji = "⚖️"
                        rule_text     = "⚖️ PRICE AT HISTORICAL MEAN – NEUTRAL ENTRY"
                        action_lines = [
                            f"Current ₹{ltp:,.4f} is at or near 90-day mean (₹{mean_val:,.4f}).",
                            f"This is historically a fair value level with balanced risk/reward.",
                            f"**Action:** Suitable for systematic entry. No urgency—wait for confirmation."
                        ]
                    else:
                        # Priority 5: Monitor (default)
                        verdict       = "👀 MONITOR"
                        verdict_color = "#78909c"
                        verdict_emoji = "👀"
                        rule_text     = "📊 NO CLEAR SETUP – KEEP MONITORING"
                        action_lines = [
                            f"You do not hold this stock.",
                            f"No API targets or strong technical setup detected.",
                            f"**Action:** Monitor for analyst signals or until technicals improve."
                        ]
                else:
                    verdict       = "👀 MONITOR"
                    verdict_color = "#78909c"
                    verdict_emoji = "👀"
                    rule_text     = "📊 NO CLEAR SETUP – KEEP MONITORING"
                    action_lines = [
                        f"You do not hold this stock.",
                        f"No API targets or statistical data available.",
                        f"**Action:** Monitor for analyst signals or until technicals improve."
                    ]
    
    # Rule 4 removed as it is now covered by the Held & Profit Logic above.
    
    # ── Default (Fallback if absolutely nothing triggers) ──────────────────
    if not action_lines:
        action_lines = ["Insufficient data to generate a specific trigger. Review the Analyst tab for signals."]

    # ── Render verdict card ─────────────────────────────────────────────────
    st.markdown(
        f"<div style='background:{verdict_color}18;border:2px solid {verdict_color};"
        f"border-radius:10px;padding:16px 20px;margin-bottom:16px;'>"
        f"<div style='font-size:22px;font-weight:900;color:{verdict_color};'>"
        f"{verdict_emoji} {verdict}</div>"
        f"<div style='color:#ccc;font-size:12px;margin-top:4px;'>{rule_text}</div>"
        f"</div>",
        unsafe_allow_html=True,
    )

    if action_lines:
        for line in action_lines:
            st.markdown(f"› {line}")

    # ── Quick stats bar ─────────────────────────────────────────────────────
    if ltp > 0:
        st.markdown("")
        cols = st.columns(4)
        cols[0].metric("Current Price", _fmt_inr(ltp))
        if held:
            pnl_sign = "+" if pnl >= 0 else ""
            cols[1].metric("Your P&L", f"₹{pnl_sign}{pnl:,.0f}", delta=f"{pnl_pct:+.2f}%")
            cols[2].metric("Avg Cost", _fmt_inr(avg_cost))
            cols[3].metric("Term", term,
                           delta="Long-term tax (12.5%)" if term == "LONG" else "Short-term tax (20%)")
            st.markdown(f"<div style='margin-top:8px;font-size:12px;color:#aaa;'>🎯 Your Personal Target: ₹{personalized_sell_t1:,.2f} (Based on your entry + {profit_target_slider}% user-defined profit)</div>", unsafe_allow_html=True)
        else:
            if buy_t1 > 0:
                gap = round((buy_t1 - ltp) / ltp * 100, 1) if ltp > 0 else 0
                cols[1].metric("Buy Trigger", _fmt_inr(buy_t1), delta=f"{gap:+.1f}% from now")
            if buy_sl > 0:
                cols[2].metric("Stop Loss", _fmt_inr(buy_sl))
            if sell_t1 > 0:
                cols[3].metric("Sell Target", _fmt_inr(sell_t1))

    st.divider()


# ─────────────────────────────────────────────────────────────────────────────
# NEW: Confidence Score Breakdown
# ─────────────────────────────────────────────────────────────────────────────

def _compute_confidence_criteria(impact: dict, intel: dict, weights: dict = None) -> tuple[list[dict], float]:
    """
    Evaluates 5 core criteria using user-defined preference weights.
    Returns (criteria_list, percentage_score).
    """
    weights = weights or {}
    w_trend = float(weights.get("trend_weight", 20))
    w_mom   = float(weights.get("momentum_weight", 30))
    w_val   = float(weights.get("valuation_weight", 20))
    w_sea   = float(weights.get("seasonality_weight", 15))
    w_risk  = float(weights.get("risk_weight", 15))
    w_sum   = w_trend + w_mom + w_val + w_sea + w_risk
    if w_sum <= 0:
        w_trend, w_mom, w_val, w_sea, w_risk, w_sum = 20.0, 30.0, 20.0, 15.0, 15.0, 100.0

    momentum  = impact.get("momentum", {})
    analyst   = impact.get("analyst", {})
    analysis  = analyst.get("analysis", {})
    trend     = impact.get("trend", {})
    seasonal  = impact.get("seasonal", {})
    mmm       = impact.get("mmm", {})
    levels    = impact.get("price_levels", {})

    held     = intel.get("held", False)
    avg_cost = float(intel.get("avg_buy_price", 0) or 0)
    ltp      = float(levels.get("ltp", 0) or 0)

    criteria: list[dict] = []

    # 1. Trend
    direction = trend.get("direction", "FLAT")
    streak    = int(trend.get("streak", 0) or 0)
    if direction == "UP" and streak >= 3:
        criteria.append({"name": "Price Trend", "status": "✅ Pass",
            "color": "#00c853",
            "detail": f"Price has been rising for {streak} consecutive days — momentum is with you."})
        f_trend = 1.0
    elif direction == "DOWN":
        criteria.append({"name": "Price Trend", "status": "❌ Fail",
            "color": "#d50000",
            "detail": f"Price is in a {streak}-day downtrend. Buying into a falling stock adds risk."})
        f_trend = 0.0
    else:
        criteria.append({"name": "Price Trend", "status": "🟡 Neutral",
            "color": "#ffd740",
            "detail": f"Price direction is flat or mixed. No strong trend signal either way."})
        f_trend = 0.5

    # 2. Momentum (MACD + RSI)
    m_signal = momentum.get("signal", "HOLD")
    rsi      = float(momentum.get("rsi", 50) or 50)
    mac_sig  = momentum.get("macd_signal", "Neutral")
    if m_signal in ("BUY", "STRONG BUY") and rsi < 70:
        criteria.append({"name": "Momentum (MACD + RSI)", "status": "✅ Pass",
            "color": "#00c853",
            "detail": f"RSI {rsi:.0f} (not overbought) + {mac_sig} = bullish momentum confirmed."})
        f_mom = 1.0
    elif m_signal in ("SELL", "STRONG SELL") or rsi > 75:
        criteria.append({"name": "Momentum (MACD + RSI)", "status": "❌ Fail",
            "color": "#d50000",
            "detail": f"RSI {rsi:.0f} {'(overbought)' if rsi > 70 else ''} + {mac_sig} = bearish/exhausted momentum."})
        f_mom = 0.0
    else:
        criteria.append({"name": "Momentum (MACD + RSI)", "status": "🟡 Neutral",
            "color": "#ffd740",
            "detail": f"RSI {rsi:.0f} is neutral. {mac_sig}. No clear momentum edge."})
        f_mom = 0.5

    # 3. Valuation vs Mean
    mean    = float(mmm.get("mean", 0) or 0)
    std_dev = float(mmm.get("std_dev", 0) or 0)
    if mean > 0 and ltp > 0:
        deviation = (ltp - mean) / std_dev if std_dev > 0 else 0
        if deviation < -0.5:
            criteria.append({"name": "Statistical Valuation", "status": "✅ Pass",
                "color": "#00c853",
                "detail": f"Price ₹{ltp:,.4f} is {abs(deviation):.1f}σ BELOW 90-day mean ₹{mean:,.4f} — statistically undervalued."})
            f_val = 1.0
        elif deviation > 1.5:
            criteria.append({"name": "Statistical Valuation", "status": "❌ Fail",
                "color": "#d50000",
                "detail": f"Price ₹{ltp:,.4f} is {deviation:.1f}σ ABOVE 90-day mean ₹{mean:,.4f} — statistically stretched."})
            f_val = 0.0
        else:
            criteria.append({"name": "Statistical Valuation", "status": "🟡 Neutral",
                "color": "#ffd740",
                "detail": f"Price ₹{ltp:,.4f} is within ±1σ of the mean ₹{mean:,.4f}. Fair-valued range."})
            f_val = 0.5
    else:
        criteria.append({"name": "Statistical Valuation", "status": "⚫ No Data",
            "color": "#546e7a", "detail": "Historical price data not available."})
        f_val = 0.5

    # 4. Seasonality
    cur_rank  = seasonal.get("current_month_rank", "neutral")
    best_m    = seasonal.get("best_month", "")
    worst_m   = seasonal.get("worst_month", "")
    import datetime
    cur_month = _MONTH_NAMES[datetime.datetime.now().month - 1]
    if cur_rank == "best":
        criteria.append({"name": "Seasonality", "status": "✅ Pass",
            "color": "#00c853",
            "detail": f"{cur_month} is historically the BEST month for this stock. Seasonal tailwind."})
        f_sea = 1.0
    elif cur_rank == "worst":
        criteria.append({"name": "Seasonality", "status": "❌ Fail",
            "color": "#d50000",
            "detail": f"{cur_month} is historically the WORST month. Seasonal headwind working against you."})
        f_sea = 0.0
    else:
        criteria.append({"name": "Seasonality", "status": "🟡 Neutral",
            "color": "#ffd740",
            "detail": f"{cur_month} is a neutral month. Best: {best_m}. Worst: {worst_m}."})
        f_sea = 0.5

    # 5. Risk / Position context
    if held and avg_cost > 0 and ltp > 0:
        plan = analysis.get("trading_plan", {})
        sl   = float(plan.get("buy_stop_loss", 0) or 0)
        gap_to_sl = round((ltp - sl) / ltp * 100, 1) if sl > 0 and ltp > 0 else 99
        if gap_to_sl > 5:
            criteria.append({"name": "Risk Management (Stop Loss Buffer)", "status": "✅ Pass",
                "color": "#00c853",
                "detail": f"Stop Loss at ₹{sl:,.4f} is {gap_to_sl:.1f}% below current price — adequate buffer."})
            f_risk = 1.0
        elif 0 < gap_to_sl <= 5:
            criteria.append({"name": "Risk Management (Stop Loss Buffer)", "status": "❌ Fail",
                "color": "#d50000",
                "detail": f"Stop Loss ₹{sl:,.4f} is only {gap_to_sl:.1f}% away — dangerously close. High exit risk."})
            f_risk = 0.0
        else:
            criteria.append({"name": "Risk Management (Stop Loss Buffer)", "status": "🟡 Neutral",
                "color": "#ffd740", "detail": "No stop loss data available to assess risk buffer."})
            f_risk = 0.5
    else:
        criteria.append({"name": "Risk Management (Stop Loss Buffer)", "status": "🟡 Neutral",
            "color": "#ffd740", "detail": "Not currently holding — risk assessment pending entry."})
        f_risk = 0.5

    raw_weighted = (w_trend * f_trend) + (w_mom * f_mom) + (w_val * f_val) + (w_sea * f_sea) + (w_risk * f_risk)
    score_pct = round((raw_weighted / w_sum) * 100.0, 1)
    return criteria, score_pct


def _render_confidence_breakdown(impact: dict, intel: dict, weights: dict = None) -> float:
    """
    Renders the 5-criteria pass/fail breakdown with percentage score (0-100%).
    """
    criteria, total_pct = _compute_confidence_criteria(impact, intel, weights)

    st.markdown(
        f"<div style='display:flex;align-items:center;gap:12px;margin-bottom:8px;'>"
        f"<span style='font-size:18px;font-weight:800;'>Confidence Score</span>"
        f"{_confidence_badge(total_pct)}"
        f"<span style='color:#666;font-size:12px;'>({total_pct:.1f}% score across 5 weighted criteria)</span>"
        f"</div>",
        unsafe_allow_html=True,
    )

    with st.expander(f"Why {total_pct:.0f}%? — Click to see full breakdown", expanded=(total_pct <= 40)):
        for c in criteria:
            st.markdown(
                f"<div style='display:flex;gap:10px;align-items:flex-start;"
                f"padding:8px 0;border-bottom:1px solid #1e1e2e;'>"
                f"<span style='min-width:160px;font-size:13px;font-weight:600;"
                f"color:{c['color']};'>{c['status']}</span>"
                f"<div><span style='font-weight:700;font-size:13px;'>{c['name']}</span><br>"
                f"<span style='color:#aaa;font-size:12px;'>{c['detail']}</span></div>"
                f"</div>",
                unsafe_allow_html=True,
            )
        st.markdown("")
        trend_dir = impact.get("trend", {}).get("direction", "SIDEWAYS")
        mom_signal = impact.get("momentum", {}).get("signal", "HOLD")
        
        if trend_dir == "UP" and mom_signal in ("BUY", "STRONG BUY"):
            st.success("🟢 **Universal Market State:** Strong Bullish Setup. Favourable for entry or holding.")
        elif trend_dir == "DOWN" or mom_signal in ("SELL", "STRONG SELL"):
            st.error("🔴 **Universal Market State:** Overbought / Bearish. High risk for new longs.")
        else:
            st.info("🟡 **Universal Market State:** Range-bound / Neutral. Wait for a clear breakout.")

    return total_pct


# ─────────────────────────────────────────────────────────────────────────────
# Tab 1 — My Holdings  (bug-fixed + enhanced)
# ─────────────────────────────────────────────────────────────────────────────

def _tab_holdings(symbol: str, user_id: int, confidence: list[int]):
    try:
        intel = api_client.get_holding_intel(symbol, user_id)
    except Exception as e:
        st.error(f"Could not load holding data: {e}")
        return intel if 'intel' in dir() else {}

    if not intel.get("held"):
        st.info("You do not currently hold this stock.")
        st.caption("Showing general market data only. Use the Analyst tab for entry signals.")
        return intel

    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Quantity",       f"{intel['qty']:,.0f}")
    col2.metric("Avg Buy Price",  _fmt_inr(intel["avg_buy_price"]))
    # ✅ FIX: never show "0.0" for buy date
    buy_date_display = _safe_date(intel.get("buy_date"))
    col3.metric("Buy Date",       buy_date_display)
    holding_days = intel.get("holding_days", 0) or 0
    col4.metric("Holding Period", f"{holding_days} days" if holding_days else "—")

    term_color = "#69f0ae" if intel["term"] == "LONG" else "#ffd740"
    term_label = intel["term"]
    tax_rate   = "12.5%" if intel["term"] == "LONG" else "20%"
    st.markdown(
        f"<span style='background:{term_color};color:#000;padding:3px 10px;"
        f"border-radius:8px;font-weight:700;'>{term_label} TERM</span>"
        f"<span style='color:#888;font-size:12px;margin-left:8px;'>"
        f"Tax on gains: {tax_rate} {'(LTCG)' if intel['term'] == 'LONG' else '(STCG)'}</span>",
        unsafe_allow_html=True,
    )

    st.markdown("---")
    col5, col6, col7 = st.columns(3)
    col5.metric("Unrealized P&L",
                f"₹{intel['pnl']:+,.2f}",
                delta=f"{intel['pnl_pct']:+.2f}%")
    col6.metric("XIRR (approx)", f"{intel['xirr_approx']:.1f}%/yr")
    col7.metric("Current Price", _fmt_inr(intel.get("current_price", 0)))

    sig_col = _SIGNAL_COLOR.get(intel["signal"], "#78909c")
    st.markdown(
        f"<div style='background:{sig_col}22;border-left:4px solid {sig_col};"
        f"padding:10px;border-radius:4px;margin-top:8px;'>"
        f"<b style='color:{sig_col};font-size:16px;'>Signal: {intel['signal']}</b><br>"
        f"<span style='color:#ccc;font-size:13px;'>{intel['signal_reason']}</span>"
        f"</div>",
        unsafe_allow_html=True,
    )

    # ── Holding narrative ───────────────────────────────────────────────────
    avg   = float(intel.get("avg_buy_price", 0) or 0)
    ltp   = float(intel.get("current_price", 0) or 0)
    pnl_p = float(intel.get("pnl_pct", 0) or 0)
    xirr  = float(intel.get("xirr_approx", 0) or 0)

    if avg > 0 and ltp > 0:
        st.markdown("##### 📖 What This Means")
        diff     = round(ltp - avg, 4)
        pct_sign = "+" if diff >= 0 else ""
        context  = (
            f"You bought at ₹{avg:,.4f}. The stock is now at ₹{ltp:,.4f} "
            f"({pct_sign}₹{diff:,.2f}, {pnl_p:+.1f}%)."
        )
        if pnl_p >= 10:
            context += f" At an annualized return of {xirr:.1f}%, this is a strong performer. Consider protecting profits with a trailing stop-loss."
        elif pnl_p >= 0:
            context += f" You are in a small profit. Watch for momentum signals before adding more."
        elif pnl_p >= -10:
            context += f" You are in a minor loss. The stock needs to recover ₹{abs(diff):,.4f} for you to break even."
        else:
            context += f" This is a significant unrealized loss. Review your stop-loss rule — if breached, cut the position."
        st.info(context)

    confidence.append(intel.get("confidence_add", 0))
    return intel


# ─────────────────────────────────────────────────────────────────────────────
# Tab 2 — Analyst & Volatility  (enhanced with alignment narrative)
# ─────────────────────────────────────────────────────────────────────────────

def _tab_analyst(impact: dict, intel: dict, confidence: list[int]):
    analyst  = impact.get("analyst", {})
    momentum = impact.get("momentum", {})

    if not analyst and not momentum:
        st.info("Analyst data not available.")
        return

    # Bug fix: get_momentum_score() returns a placeholder shape (rsi=50.0,
    # signal="HOLD", etc.) with an "error" key set when the underlying
    # yfinance fetch failed. Previously that placeholder was rendered as if
    # it were real data, showing a fake neutral RSI of 50.0. Surface the
    # error instead of the fabricated numbers.
    momentum_error = momentum.get("error", "")
    if momentum_error and not analyst.get("stock_info"):
        st.warning(
            f"⚠️ Live technical data unavailable for this symbol ({momentum_error})."
        )
        return

    analysis  = analyst.get("analysis", {})
    technical = analysis.get("technical", {})
    hist      = analysis.get("historical", {})
    plan      = analysis.get("trading_plan", {})

    sig     = analysis.get("signal", momentum.get("signal", "HOLD"))
    o_score = analysis.get("overall_score", 0)
    display_score = round(o_score / 5, 1) if o_score > 20 else o_score

    sig_col = _SIGNAL_COLOR.get(sig, "#78909c")
    score_html = (
        f"<span style='float:right;color:#aaa;font-size:13px;'>Score {display_score}/20</span>"
        if o_score and analyst.get("stock_info")
        else ""
    )
    st.markdown(
        f"<div style='background:{sig_col}22;border-left:4px solid {sig_col};"
        f"padding:12px;border-radius:4px;'>"
        f"<span style='font-size:20px;font-weight:800;color:{sig_col};'>{sig}</span>"
        f"{score_html}"
        f"</div>",
        unsafe_allow_html=True,
    )
    st.markdown("")

    c1, c2, c3 = st.columns(3)
    c1.metric("Technical Score",    analysis.get("technical_score", "—"))
    c2.metric("Fundamental Score",  analysis.get("fundamental_score", "—"))
    c3.metric("Historical Score",   analysis.get("historical_score", "—"))

    if technical:
        st.markdown("##### 📊 Technical Indicators")
        t1, t2, t3, t4 = st.columns(4)
        rsi_raw = technical.get("rsi")
        if rsi_raw is not None:
            rsi = float(rsi_raw)
            t1.metric("RSI", f"{rsi:.1f}",
                      delta="Oversold ↑" if rsi < 40 else ("Overbought ↓" if rsi > 70 else "Neutral"))
        else:
            t1.metric("RSI", "—")
        macd_val = technical.get("macd_hist")
        t2.metric("MACD Hist", f"{float(macd_val):.3f}" if macd_val is not None else "—")
        adx_val = technical.get("adx")
        t3.metric("ADX", f"{float(adx_val):.1f}" if adx_val is not None else "—")
        vol_val = technical.get("volume_ratio")
        t4.metric("Vol Ratio", f"{float(vol_val):.2f}x" if vol_val is not None else "—")

    # ── Technical Alignment Narrative (NEW) ────────────────────────────────
    held     = intel.get("held", False)
    avg_cost = float(intel.get("avg_buy_price", 0) or 0)
    ltp      = float(impact.get("price_levels", {}).get("ltp", 0) or 0)

    if avg_cost > 0 and ltp > 0:
        st.markdown("##### 🧭 How These Indicators Apply to Your Position")

        rsi_val   = float(technical.get("rsi", 50) or 50) if technical else 50
        macd_h    = float(technical.get("macd_hist", 0) or 0) if technical else 0
        mac_label = str(momentum.get("macd_signal", "Neutral"))
        ma_label = str(momentum.get("ma_signal", "Neutral"))

        lines = []

        # RSI interpretation for HOLDER
        if rsi_val < 40:
            lines.append(f"**RSI {rsi_val:.0f} (Oversold):** The market has sold this stock down too aggressively. Statistically, a bounce is more likely than further selling. This is a signal to hold — not exit.")
        elif rsi_val > 70:
            lines.append(f"**RSI {rsi_val:.0f} (Overbought):** The stock has run up quickly. If you are in profit, consider booking partial gains. A pullback may be coming.")
        else:
            lines.append(f"**RSI {rsi_val:.0f} (Neutral):** Neither overbought nor oversold. Price could go either way — follow the MACD for directional bias.")

        # MACD
        if "BEARISH" in mac_label.upper():
            lines.append(f"**MACD ({mac_label}):** Bearish signal — selling pressure is accelerating. If you are in a loss, this increases the risk of the stock going further against you.")
        elif "BULLISH" in mac_label.upper():
            lines.append(f"**MACD ({mac_label}):** Bullish signal — buying pressure is building. This works in your favour if you are holding.")
        else:
            lines.append(f"**MACD ({mac_label}):** No clear directional signal. Price is in equilibrium.")

        # MA
        if "STRONG UPTREND" in ma_label.upper():
            lines.append(f"**MA ({ma_label}):** All moving averages are stacked bullishly. Price > 20-day > 50-day MA. Strong structural support below.")
        elif "DOWNTREND" in ma_label.upper():
            lines.append(f"**MA ({ma_label}):** Moving averages are bearishly stacked. Price is below key support levels — risk is elevated.")
        else:
            lines.append(f"**MA ({ma_label}):** Mixed moving average signals. No dominant trend.")

        for line in lines:
            st.markdown(f"› {line}")

    if hist:
        st.markdown("##### 📈 Price Context")
        h1, h2, h3 = st.columns(3)
        h1.metric("Trend",           hist.get("trend") or "—")
        h2.metric("% from 52W High", _fmt_num(hist.get("pct_from_52w_high"), ".1f", "%"))
        h3.metric("Volatility",      _fmt_num(hist.get("volatility"), ".2f"))

        sup = hist.get("supports", [])
        res = hist.get("resistances", [])
        if sup:
            st.caption(f"Supports: {' | '.join([_fmt_inr(x) for x in sup[:3]])}")
        if res:
            st.caption(f"Resistances: {' | '.join([_fmt_inr(x) for x in res[:3]])}")

    if plan and avg_cost > 0 and ltp > 0:
        st.markdown("##### 🎯 Trading Plan vs Your Position")
        buy_t1 = float(plan.get("buy_target_1", 0) or 0)
        buy_sl = float(plan.get("buy_stop_loss", 0) or 0)
        sell_t1= float(plan.get("sell_target_1", 0) or 0)

        p1, p2, p3 = st.columns(3)
        p1.metric("Buy Trigger",  _fmt_inr(buy_t1))
        p2.metric("Stop Loss",    _fmt_inr(buy_sl))
        p3.metric("Sell Target",  _fmt_inr(sell_t1))

        if buy_t1 > 0 and buy_t1 < avg_cost:
            st.warning(
                f"⚠️ **Note:** The generic analyst Buy Target (₹{buy_t1:,.4f}) is BELOW your average cost "
                f"(₹{avg_cost:,.4f}). Following this target would lock in a loss. "
                f"Your personal break-even is ₹{avg_cost:,.4f}. "
                f"Use the **'🎯 Suggestion' tab** for advice specific to your entry price."
            )
        elif sell_t1 > 0 and ltp >= sell_t1 * 0.97:
            st.success(
                f"✅ Price ₹{ltp:,.2f} is approaching the Sell Target ₹{sell_t1:,.2f}. "
                f"Consider booking profits partially."
            )

    if sig in ("BUY","STRONG BUY","SELL","STRONG SELL"):
        confidence.append(1)
    else:
        confidence.append(0)


# ─────────────────────────────────────────────────────────────────────────────
# Tab 3 — Statistics & Chart  (enhanced with position narrative)
# ─────────────────────────────────────────────────────────────────────────────

def _tab_statistics(impact: dict, intel: dict, symbol: str, confidence: list[int]):
    mmm    = impact.get("mmm", {})
    levels = impact.get("price_levels", {})

    if not mmm and not levels:
        st.info("Statistics not available.")
        return

    if mmm and not mmm.get("error"):
        st.markdown("##### 📐 Mean · Median · Mode · Std Dev (Last 90 days)")
        s1, s2, s3, s4 = st.columns(4)
        s1.metric("Mean",     _fmt_inr(mmm.get("mean")))
        s2.metric("Median",   _fmt_inr(mmm.get("median")))
        s3.metric("Mode Zone",
                  f"{_fmt_inr(mmm.get('mode_low'))} – {_fmt_inr(mmm.get('mode_high'))}",
                  delta=f"{mmm.get('mode_count',0)} trading days")
        s4.metric("Std Dev",  _fmt_inr(mmm.get("std_dev")))

        s5, s6 = st.columns(2)
        s5.metric("±1σ Band",
                  f"{_fmt_inr(mmm.get('band_1s_low'))} – {_fmt_inr(mmm.get('band_1s_high'))}")
        s6.metric("±2σ Band",
                  f"{_fmt_inr(mmm.get('band_2s_low'))} – {_fmt_inr(mmm.get('band_2s_high'))}")

        # ── "Your Position vs History" narrative (NEW) ──────────────────────
        avg_cost = float(intel.get("avg_buy_price", 0) or 0)
        ltp      = float(levels.get("ltp", 0) or 0)
        mean     = float(mmm.get("mean", 0) or 0)
        std_dev  = float(mmm.get("std_dev", 0) or 0)
        held     = intel.get("held", False)

        if ltp > 0 and mean > 0 and std_dev > 0:
            st.markdown("##### 📖 Your Position vs Historical Range")
            deviation = (ltp - mean) / std_dev
            dev_label = f"{abs(deviation):.1f}σ {'below' if deviation < 0 else 'above'} mean"

            narrative_parts = [
                f"The stock has traded around **₹{mean:,.2f}** on average over the last 90 days (with a ±₹{std_dev:,.2f} standard deviation).",
                f"Current price ₹{ltp:,.4f} is **{dev_label}** (₹{mean:,.4f}).",
            ]
            if deviation < -1.5:
                narrative_parts.append(
                    f"This level (below -1.5σ) is statistically rare — the stock is **deep in the oversold zone**. "
                    f"Historically, prices at this level tend to mean-revert upward. "
                    f"If you hold at avg cost ₹{avg_cost:,.4f}, you need a ₹{mean - ltp:,.4f} recovery to reach the mean."
                )
                confidence.append(1)
            elif deviation < -0.5:
                narrative_parts.append(
                    f"Price is modestly below the mean. A mean-reversion to ₹{mean:,.4f} "
                    f"would represent a {round((mean - ltp) / ltp * 100, 1):.1f}% gain from here."
                )
            elif deviation > 1.5:
                narrative_parts.append(
                    f"Price is **stretched above the historical mean** by {deviation:.1f}σ. "
                    f"This is where pullbacks historically occur. "
                    f"If you hold, consider setting a trailing stop-loss to protect gains."
                )
            else:
                narrative_parts.append(
                    f"Price is within the normal ±1σ range. No statistical edge in either direction."
                )

            if held and avg_cost > 0:
                recovery_needed = mean - avg_cost
                if recovery_needed > 0:
                    narrative_parts.append(
                        f"Your break-even is ₹{avg_cost:,.4f}. The stock needs to rise ₹{recovery_needed:,.4f} "
                        f"({recovery_needed / avg_cost * 100:.1f}%) to reach the historical mean."
                    )
                elif recovery_needed < 0:
                    narrative_parts.append(
                        f"Your avg cost ₹{avg_cost:,.4f} is **above** the 90-day mean ₹{mean:,.4f}. "
                        f"The stock would need exceptional momentum to sustain above your entry price."
                    )

            for part in narrative_parts:
                st.markdown(f"› {part}")

    if levels:
        st.markdown("##### 📊 Price Levels")
        l1, l2, l3, l4 = st.columns(4)
        l1.metric("52W High",  _fmt_inr(levels.get("high_52w")))
        l1.metric("52W Low",   _fmt_inr(levels.get("low_52w")))
        l2.metric("6M High",   _fmt_inr(levels.get("high_6m")))
        l2.metric("6M Low",    _fmt_inr(levels.get("low_6m")))
        l3.metric("3M High",   _fmt_inr(levels.get("high_3m")))
        l3.metric("3M Low",    _fmt_inr(levels.get("low_3m")))
        l4.metric("1M High",   _fmt_inr(levels.get("high_1m")))
        l4.metric("1M Low",    _fmt_inr(levels.get("low_1m")))

        st.markdown("##### ⚡ Max Single-Day Moves (52W)")
        d1, d2 = st.columns(2)
        d1.metric("Biggest Spike",
                  _fmt_num(levels.get("max_spike_pct"), "+.2f", "%"),
                  delta=levels.get("max_spike_date") or "")
        d2.metric("Biggest Drop",
                  _fmt_num(levels.get("max_drop_pct"), ".2f", "%"),
                  delta=levels.get("max_drop_date") or "")

    # Chart
    st.markdown("##### 📉 Price Chart")
    range_map = {"1M": 30, "3M": 90, "6M": 180, "1Y": 365}
    chosen = st.radio("Range", list(range_map.keys()), horizontal=True,
                      key=f"chart_range_{symbol}")
    days = range_map[chosen]

    chart_key = f"_chart_{symbol}_{days}"
    if chart_key not in st.session_state or st.session_state[chart_key] is None:
        with st.spinner(f"Fetching chart for {symbol}..."):
            st.session_state[chart_key] = _get_chart_data(symbol, days)

    df_chart = st.session_state.get(chart_key)

    if df_chart is None:
        st.info("Chart data not available. Ensure yfinance is installed and the symbol is valid.")
        return

    if not df_chart.empty:
        fig = go.Figure()
        date_col  = "Datetime" if "Datetime" in df_chart.columns else df_chart.columns[0]
        close_col = "Close"

        fig.add_trace(go.Scatter(
            x=df_chart[date_col], y=df_chart[close_col],
            mode="lines", name="Close",
            line=dict(color="#1976d2", width=2),
            hovertemplate="<b>%{x|%Y-%m-%d}</b><br>Price: ₹%{y:,.4f}<extra></extra>",
        ))

        # Add avg cost line for holders
        avg_cost = float(intel.get("avg_buy_price", 0) or 0)
        if avg_cost > 0 and intel.get("held"):
            fig.add_hline(y=avg_cost, line_dash="solid", line_color="#ff6d00",
                          line_width=2,
                          annotation_text=f"Your Cost ₹{avg_cost:,.4f}",
                          annotation_position="right")

        if mmm and not mmm.get("error"):
            for y_val, name, color, dash in [
                (mmm.get("mean"),         "Mean",    "#4caf50", "dash"),
                (mmm.get("band_1s_high"), "+1σ",     "#ff9800", "dot"),
                (mmm.get("band_1s_low"),  "−1σ",     "#ff9800", "dot"),
                (mmm.get("band_2s_high"), "+2σ",     "#f44336", "dashdot"),
                (mmm.get("band_2s_low"),  "−2σ",     "#f44336", "dashdot"),
            ]:
                if y_val:
                    fig.add_hline(y=y_val, line_dash=dash, line_color=color,
                                  annotation_text=name, annotation_position="right")

        fig.update_layout(
            height=350, template="plotly_dark",
            title=f"{symbol} — {chosen} Price Chart",
            margin=dict(t=40, b=20, l=10, r=120),
            xaxis=dict(showgrid=False),
            yaxis=dict(autorange=True, tickprefix="₹"),
            hovermode="x unified",
            showlegend=False,
        )
        st.plotly_chart(fig, width="stretch")
        if avg_cost > 0 and intel.get("held"):
            st.caption("🟠 Orange line = your average cost. Use this as your personal break-even reference.")


# ─────────────────────────────────────────────────────────────────────────────
# Tab 4 — Seasonality & Events  (enhanced with projection card)
# ─────────────────────────────────────────────────────────────────────────────

def _tab_seasonal_events(impact: dict, intel: dict, confidence: list[int], symbol: str = "", ca_events: list[dict] = None):
    seasonal    = impact.get("seasonal", {})
    corp_events = impact.get("corp_events", [])
    news_data   = impact.get("news", {})
    levels      = impact.get("price_levels", {})

    avg_cost = float(intel.get("avg_buy_price", 0) or 0)
    qty      = float(intel.get("qty", 0) or 0)
    ltp      = float(levels.get("ltp", 0) or 0)
    held     = intel.get("held", False)

    months = seasonal.get("months", [])
    if months:
        st.markdown("##### 🌡 Seasonal Monthly Returns — label = up years / total years")
        best  = seasonal.get("best_month",  "")
        worst = seasonal.get("worst_month", "")
        rank  = seasonal.get("current_month_rank", "neutral")

        import datetime
        cur_month_name = _MONTH_NAMES[datetime.datetime.now().month - 1]

        rank_badge = (
            f"🟢 **{cur_month_name} is historically the BEST month** for this stock" if rank == "best" else
            f"🔴 **{cur_month_name} is historically the WORST month** for this stock" if rank == "worst" else
            f"🟡 **{cur_month_name} is a neutral month** (best: {best}, worst: {worst})"
        )
        st.markdown(rank_badge)

        # ── Projection on Your Holding (NEW) ────────────────────────────────
        import datetime as _dt
        cur_m = _dt.datetime.now().month
        cur_month_data = next((m for m in months if m["month_num"] == cur_m), None)

        if cur_month_data and avg_cost > 0 and ltp > 0 and held:
            avg_ret  = float(cur_month_data.get("avg_ret", 0) or 0)
            win_rate = float(cur_month_data.get("win_rate", 0) or 0)
            projected_ltp = ltp * (1 + avg_ret / 100)
            projected_pnl = round((projected_ltp - avg_cost) * qty, 2)

            st.markdown("##### 📊 Seasonal Projection on Your Holding")
            p1, p2, p3 = st.columns(3)
            p1.metric(f"Avg Return in {cur_month_name}",
                      f"{avg_ret:+.1f}%",
                      delta=f"Green {win_rate:.0f}% of years")
            p2.metric("Projected Price (if avg plays out)",
                      _fmt_inr(projected_ltp),
                      delta=f"{avg_ret:+.1f}% from ₹{ltp:,.4f}")
            sign = "+" if projected_pnl >= 0 else ""
            p3.metric("Projected P&L on Your Holdings",
                      f"₹{sign}{projected_pnl:,.0f}",
                      delta="at avg seasonal return")

            if avg_ret < 0 and avg_cost > 0:
                st.warning(
                    f"⚠️ **Seasonal Headwind:** Historically, {cur_month_name} sees an average return of "
                    f"{avg_ret:.1f}%. If this pattern holds, your position (avg cost ₹{avg_cost:,.4f}) "
                    f"may see additional pressure. **Avoid averaging down** until the seasonal headwind passes."
                )
            elif avg_ret > 0:
                st.success(
                    f"✅ **Seasonal Tailwind:** {cur_month_name} has historically been positive ({avg_ret:+.1f}% avg). "
                    f"This works in your favour. However, seasonality is a bias, not a guarantee."
                )

        names  = [m["name"] for m in months]
        rets   = [m["avg_ret"] for m in months]
        colors = ["#00c853" if r >= 0 else "#d50000" for r in rets]
        labels = [f"{m.get('green', 0)}/{m.get('total', 0)}  {r:+.1f}%" for r, m in zip(rets, months)]

        fig = go.Figure(go.Bar(
            x=rets,
            y=list(range(len(names))),
            orientation="h",
            marker_color=colors,
            text=labels,
            textposition="outside",
        ))
        fig.update_layout(
            height=400, template="plotly_dark",
            margin=dict(t=20, b=20, l=200, r=80),
            xaxis_title="Avg Monthly Return (%)",
            yaxis=dict(
                tickmode="array",
                tickvals=list(range(len(names))),
                ticktext=names,
                showgrid=False,
            ),
            xaxis=dict(zeroline=True, zerolinecolor="#555"),
        )
        st.plotly_chart(fig, width="stretch")
    else:
        st.info("Seasonal data not available.")
        confidence.append(0)

    # ── Corporate Events (Unify market-wide CA with portfolio CA) ───────────
    all_upcoming = []
    if ca_events:
        all_upcoming.extend(ca_events)

    if corp_events:
        for cev in corp_events:
            edate = str(cev.get("ex_date", ""))[:10]
            atype = str(cev.get("action_type", "")).upper()
            if not any(str(u.get("event_date", ""))[:10] == edate and str(u.get("event_type", "")).upper() == atype for u in all_upcoming):
                all_upcoming.append({
                    "event_type": atype,
                    "purpose": cev.get("notes") or cev.get("action_details") or atype,
                    "event_date": edate,
                    "days_left": None,
                    "dividend_amount": 0.0,
                })

    if all_upcoming:
        st.markdown("##### 📅 Upcoming Corporate Events (Next 30 Days)")
        for ev in all_upcoming:
            etype = str(ev.get("event_type", "EVENT")).upper()
            edate = _safe_date(ev.get("event_date") or ev.get("ex_date", ""))
            purpose = ev.get("purpose") or ev.get("action_details") or ev.get("notes") or ""
            d_left = ev.get("days_left")

            icon = {
                "RESULTS": "⚡",
                "EARNINGS": "⚡",
                "DIVIDEND": "💰",
                "BUYBACK": "🎯",
                "BONUS": "🎁",
                "SPLIT": "✂️",
                "AGM": "📋",
            }.get(etype, "📢")

            if d_left is not None:
                d_str = "Today" if d_left == 0 else ("Tomorrow" if d_left == 1 else f"in {d_left} days")
                time_badge = f"`{edate}` · **{d_str}**"
            else:
                time_badge = f"`{edate}`"

            st.markdown(f"{icon} **{etype}** — {time_badge}" + (f"  ·  {purpose}" if purpose else ""))

            if etype in ("RESULTS", "EARNINGS"):
                st.caption("⚡ Expect heightened volatility and post-earnings IV crush around results.")

            # Impact estimate for DIVIDEND
            div_amt = float(ev.get("dividend_amount") or 0.0)
            if not div_amt and "DIVIDEND" in etype and purpose:
                try:
                    import re as _re_mod
                    matches = _re_mod.findall(r'(?:rs\.?|re\.?|₹)\s*([\d.]+)', str(purpose), _re_mod.I)
                    if matches:
                        div_amt = sum(float(m) for m in matches)
                except Exception:
                    pass

            if ("DIVIDEND" in etype or div_amt > 0) and qty > 0 and ltp > 0:
                try:
                    if div_amt > 0:
                        drop_pct = round(div_amt / ltp * 100, 1)
                        cash_received = round(div_amt * qty, 2)
                        st.info(
                            f"💡 **Dividend Impact on Your Holding:** "
                            f"You will receive ₹{cash_received:,.0f} cash (₹{div_amt:.2f} × {int(qty):,} shares). "
                            f"However, the stock typically **drops ~{drop_pct}%** on ex-date to reflect this. "
                            f"Net effect on portfolio value: ~zero on ex-date."
                            + (f" If you have a stop-loss below ₹{ltp - div_amt:,.2f}, it may trigger on ex-date." if avg_cost > 0 else "")
                        )
                except Exception:
                    pass
    else:
        st.success("✅ No upcoming corporate events in next 30 days")

    # ── News (Fetched for past 3 days / 72h) ────────────────────────────────
    articles = news_data.get("articles", [])
    if articles:
        st.markdown(f"##### 📰 Latest News — Past 3 Days / 72h ({len(articles)} articles)")
        for art in articles[:6]:
            sentiment = art.get("sentiment", "neutral").lower()
            emoji     = _SENTIMENT_EMOJI.get(sentiment, "🔵")
            title     = art.get("title", "")
            source    = art.get("source", "")
            pub       = str(art.get("published_at", ""))[:10]
            url       = art.get("url", "")
            if url:
                st.markdown(
                    f"{emoji} [{title}]({url})  "
                    f"<span style='color:#888;font-size:11px;'>{source} · {pub}</span>",
                    unsafe_allow_html=True,
                )
            else:
                st.markdown(
                    f"{emoji} **{title}**  "
                    f"<span style='color:#888;font-size:11px;'>{source} · {pub}</span>",
                    unsafe_allow_html=True,
                )
    else:
        st.info("ℹ️ No recent news found in the past 3 days (72 hours).")


# ─────────────────────────────────────────────────────────────────────────────
# Tab 5 — Suggestion (unchanged from v3 — already functional)
# ─────────────────────────────────────────────────────────────────────────────
def _render_sell_ce_conditions(sug: dict) -> None:
    """Display 4-condition check results for SELL_CE signal"""
    if sug.get("signal") != "SELL_CE" or "conditions" not in sug:
        return
    
    conditions = sug.get("conditions", {})
    condition_verdict = sug.get("condition_verdict", "⚠️ UNKNOWN")
    condition_detail = sug.get("condition_detail", "")
    
    st.markdown("---")
    st.markdown("#### 📊 4-Condition Check for Covered Call Eligibility")
    
    col1, col2 = st.columns([1, 3])
    with col1:
        st.markdown(f"**Verdict:** {condition_verdict}")
    with col2:
        st.markdown(f"**Detail:** {condition_detail}")
    
    # Show individual condition results
    st.markdown("**Individual Condition Results:**")
    
    for cond_name, cond_key in [("Profit", "profit"), ("Market", "market"), ("Seasonal", "seasonal"), ("Lot Size", "lot_size")]:
        cond = conditions.get(cond_key, {})
        status = cond.get("status", "⚠️")
        message = cond.get("message", "")
        
        col1, col2 = st.columns([0.5, 4])
        with col1:
            st.markdown(f"{status}")
        with col2:
            st.markdown(f"**{cond_name}:** {message}")
    
    # Show pass/fail count
    pass_count = sum(1 for c in conditions.values() if isinstance(c, dict) and c.get("status", "").startswith("✅"))
    st.info(f"✅ {pass_count}/4 conditions favorable")
    
def _tab_suggestion(symbol: str, entity_id: int, impact: dict, intel: dict, is_group: bool):
    if is_group:
        st.info("Suggestion details available in single-user mode only.")
        return

    price_levels = impact.get("price_levels", {})
    spot = float(price_levels.get("ltp", 0) or 0)

    sug_key = f"_sug_{symbol}_{entity_id}"
    if sug_key not in st.session_state:
        try:
            sug = api_client.get_suggestion(symbol=symbol, user_id=entity_id, spot=spot)
        except Exception as e:
            sug = {"signal": "NEUTRAL", "reason": f"Could not load: {e}",
                   "confidence": "LOW", "flags": []}
        st.session_state[sug_key] = sug

    sug        = st.session_state.get(sug_key, {})
    signal     = sug.get("signal", "NEUTRAL")
    
    # ── Override reason with multi-step guide if SQUARE_OFF and holding equity in loss
    reason = sug.get("reason", "No signal available")
    held = intel.get("held", False)
    avg_cost = float(intel.get("avg_buy_price", 0) or 0)
    qty = int(intel.get("qty", 0) or 0)

    if signal == "SQUARE_OFF":
        if held and avg_cost > 0 and spot < avg_cost:
            reason = (
                f"🚨 **Priority 1**: Square off the losing FUT immediately. "
                f"**Priority 2**: Once square, evaluate selling an ATM PE on your {qty} equity shares to recover costs."
            )

    try:
        fno_info = api_client.get_fno_info(symbol)
        fno_available = fno_info.get("fno_available", False)
        lot_size = int(sug.get("lot_size") or 0) or fno_info.get("lot_size", 0)
    except Exception:
        fno_available = bool(sug.get("lot_size"))
        lot_size = int(sug.get("lot_size") or 0)

    if not held:
        if fno_available:
            st.info(f"📈 **F&O is Available** (Lot Size: {lot_size}).")
            if signal == "NEUTRAL":
                signal = "SELL_PE"
                st_strike = sug.get("strike")
                strike_str = f"at strike ₹{st_strike}" if st_strike else "at ATM/OTM strike"
                reason = f"Since F&O is available, consider selling a PE {strike_str} to either acquire the stock at a discount or earn premium."
                sug["confidence"] = "MEDIUM"
        else:
            st.warning("📉 **F&O Not Available**. You must buy directly in the equity cash market.")

    confidence = sug.get("confidence", "LOW")
    flags      = sug.get("flags", [])
    strike     = sug.get("strike")
    expiry     = sug.get("expiry")
    premium    = sug.get("premium")
    total_prem = sug.get("total_premium")
    breakeven  = sug.get("breakeven")
    iv_val     = sug.get("iv")

    sig_col  = _SIGNAL_COLOR.get(signal, "#78909c")
    conf_col = {"HIGH": "#00c853", "MEDIUM": "#ffd740", "LOW": "#78909c"}.get(confidence, "#78909c")

    st.markdown(
        f"<div style='background:{sig_col}22;border-left:5px solid {sig_col};"
        f"padding:14px;border-radius:6px;margin-bottom:12px;'>"
        f"<span style='font-size:22px;font-weight:900;color:{sig_col};'>"
        f"{_SUGGESTION_LABEL.get(signal, signal)}</span>"
        f"<span style='float:right;background:{conf_col};color:#000;"
        f"padding:2px 8px;border-radius:8px;font-size:12px;font-weight:700;'>"
        f"{confidence} confidence</span><br>"
        f"<span style='color:#ccc;font-size:13px;margin-top:4px;display:block;'>{reason}</span>"
        f"</div>",
        unsafe_allow_html=True,
    )

    if strike or expiry or premium or breakeven:
        m1, m2, m3, m4, m5 = st.columns(5)
        m1.metric("Suggested Strike", _fmt_inr(strike) if strike else "—")
        m2.metric("Expiry",           str(expiry) if expiry else "—")
        m3.metric("Premium",          _fmt_inr(premium) if premium else "—")
        m4.metric("Est. Lot Credit",  f"₹{float(total_prem):,.0f}" if total_prem else "—")
        m5.metric("Breakeven",        _fmt_inr(breakeven) if breakeven else "—",
                  delta=f"IV {float(iv_val):.1f}%" if iv_val else None, delta_color="off")

    # Flags
    FLAG_EXPLANATIONS = {
        "corp_event_soon": {"icon": "💰", "label": "Corporate Event Soon",
            "impact_ce_seller": "✅ GOOD for CE seller — dividend-driven price drop reduces ITM risk.",
            "generic": "Stock has a dividend/results event within the option expiry window."},
        "rollover_due_CE": {"icon": "⏰", "label": "CE Expiring Soon (< 15 days)",
            "impact_ce_seller": "⚠️ Time decay accelerates. If OTM, let it expire. If losing, square off.",
            "generic": "Your CE position expires in less than 15 days."},
        "rollover_due_PE": {"icon": "⏰", "label": "PE Expiring Soon (< 15 days)",
            "impact_pe_seller": "⚠️ Time decay accelerates. Square off if in loss.",
            "generic": "Your PE position expires in less than 15 days."},
        "near_1m_high": {"icon": "📈", "label": "Near 1-Month High",
            "impact_ce_seller": "🔴 RISKY — breakout above this could put your CE ITM.",
            "generic": "Stock price is within 5% of its 1-month high."},
        "near_1m_low": {"icon": "📉", "label": "Near 1-Month Low",
            "impact_pe_seller": "🔴 RISKY — breakdown below this could put your PE ITM.",
            "generic": "Stock price is within 5% of its 1-month low."},
        "loss_near_expiry": {"icon": "🚨", "label": "Losing Position Expiring Soon",
            "impact_ce_seller": "🔴 CRITICAL — Square off the CE first. Never rollover a losing position.",
            "generic": "You are in a loss AND the contract expires soon."},
    }

    pos_key = f"_fno_pos_{entity_id}"
    if pos_key not in st.session_state:
        try:
            st.session_state[pos_key] = api_client.get_fno_positions(entity_id)
        except Exception:
            st.session_state[pos_key] = []

    all_pos  = st.session_state.get(pos_key, [])
    sym_pos  = [p for p in all_pos if str(p.get("underlying","")).upper() == symbol.upper()]

    if flags:
        st.markdown("##### 🏷️ Flags — What They Mean for You")
        pos_key_str = ""
        if sym_pos:
            itype = sym_pos[0].get("instrument_type","")
            qty_v = float(sym_pos[0].get("open_qty", 0) or 0)
            direction = "seller" if qty_v < 0 else "buyer"
            pos_key_str = f"{itype.lower()}_{direction}"

        for flag in flags:
            info       = FLAG_EXPLANATIONS.get(flag, {"icon":"📌","label":flag,"generic":"See details above."})
            impact_msg = info.get(f"impact_{pos_key_str}","") or info.get("generic","")
            st.markdown(
                f"<div style='background:#1a1a2e;border-left:3px solid #555;"
                f"padding:10px;border-radius:4px;margin:4px 0;'>"
                f"<b>{info['icon']} {info['label']}</b><br>"
                f"<span style='color:#ccc;font-size:13px;'>{impact_msg}</span>"
                f"</div>",
                unsafe_allow_html=True,
            )

    st.markdown("---")
    st.markdown("##### 📋 Current F&O Positions (this symbol)")
    if sym_pos:
        rows = []
        for p in sym_pos:
            qty_r  = float(p.get("open_qty", 0) or 0)
            avg_r  = float(p.get("avg_price", 0) or 0)
            itype  = str(p.get("instrument_type", ""))
            pnl_r  = round((spot - avg_r) * qty_r, 2) if itype == "FUT" and spot > 0 else 0.0
            rows.append({
                "Type":     itype,
                "Expiry":   str(p.get("expiry_date",""))[:10],
                "Strike":   f"{float(p.get('strike_price', 0) or 0):,.0f}" if itype in ("CE","PE") else "—",
                "Qty":      f"{int(abs(qty_r)):,}",
                "Direction":"SOLD" if qty_r < 0 else "BOUGHT",
                "Avg":      _fmt_inr(avg_r),
                "FUT P&L":  f"₹{pnl_r:+,.2f}" if pnl_r else "—",
            })
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
    else:
        st.info(f"No open F&O positions for {symbol}.")

    st.markdown("##### 📦 Equity Holding")
    intel = impact.get("account_context", {})
    if not intel:
        try:
            intel = api_client.get_holding_intel(symbol, entity_id)
        except Exception:
            intel = {}

    if intel.get("held"):
        e1, e2, e3, e4 = st.columns(4)
        e1.metric("Qty Held",  _fmt_num(intel.get("qty"), ",.0f"))
        e2.metric("Avg Cost",  _fmt_inr(intel.get("avg_buy_price",0)))
        e3.metric("CMP",       _fmt_inr(intel.get("current_price", spot)))
        pnl_h = float(intel.get("pnl", 0) or 0)
        pct_h = float(intel.get("pnl_pct", 0) or 0)
        e4.metric("P&L",       f"₹{pnl_h:+,.0f}", delta=f"{pct_h:+.2f}%")
    else:
        st.info("No equity holding for this stock.")

    if st.button("🔄 Refresh Suggestion", key=f"ref_sug_{symbol}_{entity_id}"):
        st.session_state.pop(sug_key, None)
        st.session_state.pop(pos_key, None)
        st.rerun()


# ─────────────────────────────────────────────────────────────────────────────
# Why dropdown — orchestrator  (redesigned: Decision Matrix first)
# ─────────────────────────────────────────────────────────────────────────────

def _render_why_dropdown(symbol: str, entity_id: int, is_group: bool = False, profit_target_slider: float = 10.0):
    """Load full impact data then render decision matrix + 5-tab analysis."""
    with st.spinner(f"Loading analysis for {symbol}…"):
        try:
            impact = cached_impact(symbol, 0 if is_group else entity_id)
            # Store in session_state so main render loop can access it without re-fetching
            st.session_state[f"_impact_{symbol}_{entity_id}"] = impact
        except Exception as e:
            st.error(f"Could not load impact data: {e}")
            return

    # Load holding intel (needed by multiple tabs)
    intel: dict = {}
    if not is_group:
        try:
            ltp = float(impact.get("price_levels", {}).get("ltp", 0) or 0)
            ctx = impact.get("account_context", {})
            if ctx and ctx.get("held"):
                intel = ctx
            else:
                intel = api_client.get_holding_intel(symbol, entity_id)
                if ltp > 0:
                    intel["current_price"] = ltp
        except Exception:
            intel = {}

    # Fetch Suggestion Engine Data for F&O Risk Check
    sug = {}
    if not is_group:
        sug_key = f"_sug_{symbol}_{entity_id}"
        if sug_key not in st.session_state:
            try:
                ltp_val = float(impact.get("price_levels", {}).get("ltp", 0) or 0)
                st.session_state[sug_key] = api_client.get_suggestion(symbol=symbol, user_id=entity_id, spot=ltp_val)
            except Exception as e:
                st.session_state[sug_key] = {"signal": "NEUTRAL", "reason": f"Could not load: {e}", "confidence": "LOW", "flags": []}
        sug = st.session_state[sug_key]

    # ── 1. Decision Matrix (always visible, no tab required) ────────────────
    st.markdown(f"#### 🧭 {symbol} — Decision Centre")

    sym_ca_list = st.session_state.get(f"_ca_map_{entity_id}", {}).get(symbol, [])
    if sym_ca_list:
        for ev in sym_ca_list[:2]:
            etype = ev.get("event_type", "EVENT")
            ev_date = ev.get("event_date", "")
            d_left = ev.get("days_left", 0)
            purpose = ev.get("purpose", "")
            d_str = "Today" if d_left == 0 else ("Tomorrow" if d_left == 1 else f"in {d_left} days")
            if etype == "RESULTS":
                st.warning(f"⚡ **Upcoming Results / Earnings:** {purpose} ({ev_date} · {d_str}). Expect heightened volatility & post-earnings IV crush.")
            elif etype == "DIVIDEND":
                st.info(f"💰 **Upcoming Dividend:** {purpose} (Ex-Date: {ev_date} · {d_str}). Stock price will adjust downward on ex-date.")
            elif etype == "BUYBACK":
                st.success(f"🎯 **Upcoming Buyback:** {purpose} (Date: {ev_date} · {d_str}). Provides a strong support/exit level.")
            else:
                st.info(f"📢 **Upcoming Corporate Event ({etype}):** {purpose} ({ev_date} · {d_str}).")

    _render_decision_matrix(symbol, impact, intel, entity_id, profit_target_slider, sug)

    # ── 2. Confidence score with breakdown ──────────────────────────────────
    confidence_score = _render_confidence_breakdown(impact, intel)

    # ── Reconciliation: don't let the top verdict and confidence score
    # silently contradict each other. If the verdict above said "BUY"/"SELL"
    # action but the confidence breakdown says low/very-low, call it out
    # explicitly instead of leaving the user to spot the conflict themselves.
    _decision_verdict_key = f"_last_verdict_{symbol}_{entity_id}"
    _last_verdict = st.session_state.get(_decision_verdict_key, "")
    _action_verdicts = ("BUY TRIGGER HIT", "BOOK PROFIT — CONSIDER SELLING")
    if _last_verdict in _action_verdicts and confidence_score <= 2:
        st.warning(
            f"⚠️ **Conflicting signals:** The verdict above suggests action, but the Confidence "
            f"Score is only {confidence_score}/5 — most criteria don't actually support it. "
            f"Treat the top verdict as a price-level trigger only, not a green light to act, "
            f"until more criteria confirm."
        )

    # ── Distance to Highs/Lows ──────────────────────────────────────────────
    ltp_val = float(impact.get("price_levels", {}).get("ltp", 0) or 0)
    is_held = intel.get("held", False)
    if ltp_val > 0:
        st.markdown(f"**Distance from Key Levels (LTP: ₹{ltp_val:,.2f})**")
        c1, c2, c3 = st.columns(3)
        price_levels = impact.get("price_levels", {})
        if is_held:
            h1m = float(price_levels.get("high_1m", 0) or 0)
            h3m = float(price_levels.get("high_3m", 0) or 0)
            h52 = float(price_levels.get("high_52w", 0) or 0)
            d1m = ((h1m - ltp_val) / h1m * 100) if h1m > 0 else 0
            d3m = ((h3m - ltp_val) / h3m * 100) if h3m > 0 else 0
            d52 = ((h52 - ltp_val) / h52 * 100) if h52 > 0 else 0
            c1.metric("1M High", f"₹{h1m:,.2f}" if h1m > 0 else "-", delta=f"-{d1m:.1f}% away" if h1m > 0 else "", delta_color="inverse")
            c2.metric("3M High", f"₹{h3m:,.2f}" if h3m > 0 else "-", delta=f"-{d3m:.1f}% away" if h3m > 0 else "", delta_color="inverse")
            c3.metric("12M High", f"₹{h52:,.2f}" if h52 > 0 else "-", delta=f"-{d52:.1f}% away" if h52 > 0 else "", delta_color="inverse")
        else:
            l1m = float(price_levels.get("low_1m", 0) or 0)
            l3m = float(price_levels.get("low_3m", 0) or 0)
            l52 = float(price_levels.get("low_52w", 0) or 0)
            d1m = ((ltp_val - l1m) / l1m * 100) if l1m > 0 else 0
            d3m = ((ltp_val - l3m) / l3m * 100) if l3m > 0 else 0
            d52 = ((ltp_val - l52) / l52 * 100) if l52 > 0 else 0
            c1.metric("1M Low", f"₹{l1m:,.2f}" if l1m > 0 else "-", delta=f"+{d1m:.1f}% away" if l1m > 0 else "", delta_color="off")
            c2.metric("3M Low", f"₹{l3m:,.2f}" if l3m > 0 else "-", delta=f"+{d3m:.1f}% away" if l3m > 0 else "", delta_color="off")
            c3.metric("12M Low", f"₹{l52:,.2f}" if l52 > 0 else "-", delta=f"+{d52:.1f}% away" if l52 > 0 else "", delta_color="off")

    st.divider()

    # ── 3. Deep-dive tabs ───────────────────────────────────────────────────
    tab1, tab2, tab3, tab4, tab5 = st.tabs([
        "📂 My Holdings",
        "🤖 Analyst",
        "📊 Statistics",
        "🌡 Seasonality & News",
        "🎯 Suggestion",
    ])

    confidence: list[int] = [1 if confidence_score >= 3 else 0]

    with tab1:
        if is_group:
            st.info("Holding details available in single-user mode.")
        else:
            _tab_holdings(symbol, entity_id, confidence)

    with tab2:
        _tab_analyst(impact, intel, confidence)

    with tab3:
        _tab_statistics(impact, intel, symbol, confidence)

    with tab4:
        _tab_seasonal_events(impact, intel, confidence, symbol=symbol, ca_events=sym_ca_list)

    with tab5:
        _tab_suggestion(symbol, entity_id, impact, intel, is_group)

    st.markdown(
        f"<div style='margin-top:12px;text-align:right;'>"
        f"Overall Confidence: {_confidence_badge(confidence_score)}</div>",
        unsafe_allow_html=True,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Main list row renderer
# ─────────────────────────────────────────────────────────────────────────────

def _render_stock_row(
    row: dict,
    idx: int,
    entity_id: int,
    is_group: bool,
    edit_mode: bool,
    selected_for_delete: list[str],
    profit_target_slider: float = 10.0,
):
    symbol = row.get("symbol", "")
    cache_key = f"_ql_{symbol}"
    qd = st.session_state.get(cache_key, {"price": {}, "trend": {}, "momentum": {}})

    price   = qd.get("price", {})
    trend   = qd.get("trend", {})
    moment  = qd.get("momentum", {})

    ltp        = float(price.get("ltp", 0) or 0)
    change_pct = float(price.get("change_pct", 0) or 0)
    t_arrow    = _trend_arrow(trend)
    m_signal   = moment.get("signal", "HOLD")
    m_score    = float(moment.get("score", 0) or 0)
    quick_conf = int(min(5, max(0, round((m_score + 12) / 4.8))))

    sug_key    = f"_sug_{symbol}_{entity_id}"
    sug        = st.session_state.get(sug_key, {})
    sug_signal = sug.get("signal", "")

    # ── Translate generic "HOLD" to something more meaningful ──────────────
    display_signal = m_signal
    if m_signal == "HOLD":
        if ltp > 0:
            display_signal = "⏳ Wait"
        else:
            display_signal = "—"

 
# ── NEW: Multi-day trend badge — mirrors movement.py's exact alert rule ─
    streak        = int(trend.get("streak", 0) or 0)
    direction     = trend.get("direction", "FLAT")
    cum_pct       = float(trend.get("cumulative_pct", 0) or 0)
    consec_fired  = bool(trend.get("consecutive_triggered", False))
    cumul_fired   = bool(trend.get("cumulative_triggered", False))

    if (consec_fired or cumul_fired) and direction in ("UP", "DOWN"):
        arrow = "📈" if direction == "UP" else "📉"
        sign  = "+" if cum_pct >= 0 else ""
        tag   = "🔥" if (consec_fired and cumul_fired) else ""  # both rules fired = stronger signal
        multi_trend_str = f"{tag}{arrow} {streak}d ({sign}{cum_pct:.1f}%)"
        multi_trend_color = "#00c853" if direction == "UP" else "#d50000"
    else:
        multi_trend_str = "—"
        multi_trend_color = "#666"

    # ── NEW: Financial Year of purchase (cached per symbol/entity) ─────────
    fy_cache_key = f"_fy_{symbol}_{entity_id}"
    _intel_cached = st.session_state.get(f"_intel_{symbol}_{entity_id}", {})
    if _intel_cached and _intel_cached.get("buy_date"):
        fy_label = _get_fy_label(_intel_cached.get("buy_date"))
        st.session_state[fy_cache_key] = fy_label
    elif fy_cache_key not in st.session_state:
        try:
            _intel_fy = _intel_cached
            if not _intel_fy and not is_group:
                _intel_fy = api_client.get_holding_intel(symbol, entity_id)
            st.session_state[fy_cache_key] = _get_fy_label((_intel_fy or {}).get("buy_date"))
        except Exception:
            st.session_state[fy_cache_key] = "—"
        fy_label = st.session_state[fy_cache_key]
    else:
        fy_label = st.session_state[fy_cache_key]

    col_check, col_name, col_fy, col_price, col_pct, col_trend, col_multi, col_sig, col_sug, col_conf, col_why = \
        st.columns([0.4, 1.8, 0.7, 1.0, 0.8, 0.6, 1.1, 1.1, 1.2, 0.8, 0.6])
        
    with col_check:
        if edit_mode:
            checked = st.checkbox("", key=f"del_{idx}_{symbol}",
                                  value=(symbol in selected_for_delete))
            if checked and symbol not in selected_for_delete:
                selected_for_delete.append(symbol)
            elif not checked and symbol in selected_for_delete:
                selected_for_delete.remove(symbol)

    with col_name:
        st.markdown(f"**{symbol}**")
        canon = row.get("canonical_symbol", "")
        if canon and canon != symbol:
            st.caption(canon)

        # Check upcoming CA events
        sym_ca_list = st.session_state.get(f"_ca_map_{entity_id}", {}).get(symbol, [])
        if sym_ca_list:
            top_ev = sym_ca_list[0]
            etype = str(top_ev.get("event_type", "OTHER")).upper()
            badge_txt = top_ev.get("badge") or etype
            b_bg = "#ff980022" if etype == "RESULTS" else ("#00c85322" if etype == "DIVIDEND" else "#00e5ff22")
            b_col = "#ff9800" if etype == "RESULTS" else ("#00c853" if etype == "DIVIDEND" else "#00e5ff")
            st.markdown(
                f"<span style='background:{b_bg};color:{b_col};border:1px solid {b_col};"
                f"padding:1px 5px;border-radius:4px;font-size:10px;font-weight:700;'>"
                f"{badge_txt}</span>",
                unsafe_allow_html=True
            )

    with col_price:
        if ltp:
            st.markdown(f"**{_fmt_inr(ltp)}**")
        else:
            st.markdown("—")

    with col_pct:
        if change_pct:
            st.markdown(_pct_badge(change_pct), unsafe_allow_html=True)
        else:
            st.markdown("—")

    with col_fy:
        st.markdown(
            f"<span style='font-size:12px;color:#aaa;'>{fy_label}</span>",
            unsafe_allow_html=True,
        )

    with col_trend:
        color = "#00c853" if "▲" in t_arrow else ("#d50000" if "▼" in t_arrow else "#aaa")
        st.markdown(
            f"<span style='color:{color};font-weight:700;'>{t_arrow}</span>",
            unsafe_allow_html=True,
        )

    with col_multi:
        st.markdown(
            f"<span style='color:{multi_trend_color};font-weight:600;font-size:12px;'>{multi_trend_str}</span>",
            unsafe_allow_html=True,
        )

# ⭐ Personalized Verdict label (kept — this is a distinct, quick-glance
    # summary of "what to do") but the confidence number now comes from the
    # SAME 5-criteria scorer used in the "Why?" breakdown, so the two never
    # contradict each other for the same stock.
    personalized_signal = "—"
    row_confidence = 0
    try:
        _intel = st.session_state.get(f"_intel_{symbol}_{entity_id}", {})
        if not _intel and not is_group:
            _intel = api_client.get_holding_intel(symbol, entity_id)
        if not _intel:
            _intel = {}

        _impact = st.session_state.get(f"_impact_{symbol}_{entity_id}", {})
        if not _impact and qd:
            _impact = {
                "price_levels": qd.get("price", {}),
                "trend": qd.get("trend", {}),
                "momentum": qd.get("momentum", {}),
                "mmm": qd.get("mmm", {}),
                "seasonal": qd.get("seasonal", {}),
            }

        if _impact:
            personalized_signal, _ = _get_personalized_verdict(_impact, _intel, symbol, profit_target_slider, ca_events=sym_ca_list)
            _, row_confidence = _compute_confidence_criteria(_impact, _intel)
    except Exception as e:
        logger.error(f"[WishlistUI] row calculation error for {symbol}: {e}")
        personalized_signal = "—"
        row_confidence = 0

    with col_sig:
        sig_col = _SIGNAL_COLOR.get("BUY", "#78909c") # fallback color
        if personalized_signal != "—":
            # extract signal name for coloring
            sig_name = personalized_signal.split(" ")[1] if " " in personalized_signal else personalized_signal
            sig_col = _SIGNAL_COLOR.get(sig_name, "#78909c")
            st.markdown(
                f"<span style='color:{sig_col};font-weight:700;font-size:12px;'>"
                f"{personalized_signal}</span>",
                unsafe_allow_html=True,
            )
        else:
            st.markdown("<span style='color:#555;font-size:11px;'>—</span>", unsafe_allow_html=True)

    with col_sug:
        if sug_signal:
            s_color = _SIGNAL_COLOR.get(sug_signal, "#78909c")
            st.markdown(
                f"<span style='color:{s_color};font-weight:700;font-size:12px;'>"
                f"{sug_signal}</span>",
                unsafe_allow_html=True,
            )
        else:
            st.markdown("<span style='color:#555;font-size:11px;'>—</span>", unsafe_allow_html=True)

    with col_conf:
        # Uses the same _compute_confidence_criteria() score shown in the
        # "Why?" dropdown — previously this was a different heuristic
        # (personalized_conf from _get_personalized_verdict), which could
        # disagree with the breakdown for the same stock.
        st.markdown(_confidence_badge(row_confidence), unsafe_allow_html=True)

    with col_why:
        if st.button("Why?", key=f"why_{idx}_{symbol}", type="secondary"):
            toggle_key = f"_why_open_{symbol}_{entity_id}"
            st.session_state[toggle_key] = not st.session_state.get(toggle_key, False)

    if st.session_state.get(f"_why_open_{symbol}_{entity_id}", False):
        with st.container():
            st.markdown(
                f"<div style='border:1px solid #333;border-radius:8px;"
                f"padding:16px;margin:4px 0 12px 0;background:#0e1117;'>",
                unsafe_allow_html=True,
            )
            _render_why_dropdown(symbol, entity_id, is_group=is_group, profit_target_slider=profit_target_slider)
            st.markdown("</div>", unsafe_allow_html=True)

    st.divider()


# ─────────────────────────────────────────────────────────────────────────────
# NSE search widget (unchanged)
# ─────────────────────────────────────────────────────────────────────────────

def _search_and_add_widget(cache_key: str, entity_id: int, add_fn, rows: list[dict]):
    existing_symbols = {r.get("symbol", "").upper() for r in rows}
    existing_isins = {str(r.get("isin", "")).strip().upper() for r in rows if r.get("isin")}
    st.markdown("#### 🔍 Search & Add Stock (by Symbol, Name, or ISIN)")
    search_input = st.text_input(
        "Type NSE symbol, company name, or ISIN",
        key=f"nse_search_{cache_key}",
        placeholder="e.g. RELIANCE, HDFC Bank, INE002A01018…",
    )
    raw_query = search_input.strip().upper() if search_input else ""
    suggestions = []
    if raw_query:
        try:
            suggestions = api_client.nse_search(raw_query)
        except Exception:
            suggestions = []

    selected_symbol = None
    selected_isin = ""
    if suggestions:
        st.caption("Click any suggestion to add:")
        for idx_s, sug in enumerate(suggestions[:8]):
            sym  = sug.get("symbol", "")
            name = sug.get("name", sym)
            exch = sug.get("exchange", "NSE")
            sug_isin = str(sug.get("isin", "") or "").strip().upper()
            already = (sym.upper() in existing_symbols) or (bool(sug_isin) and sug_isin in existing_isins)
            isin_tag = f" `{sug_isin}`" if sug_isin else ""
            btn_label = f"**{sym}** ({exch}) — {name}{isin_tag}" + ("  ✓ already added" if already else "")
            if st.button(btn_label, key=f"sug_{cache_key}_{sym}_{exch}_{idx_s}", disabled=already):
                selected_symbol = sym
                selected_isin = sug_isin

    if raw_query:
        sug_syms = {s.get("symbol", "").upper() for s in suggestions}
        sug_isins = {str(s.get("isin", "") or "").strip().upper() for s in suggestions}
        if raw_query not in sug_syms and raw_query not in sug_isins:
            already_raw = (raw_query in existing_symbols) or (raw_query in existing_isins)
            btn_txt = f"➕ Add '{raw_query}' directly to Wishlist" + (" (already added)" if already_raw else "")
            if st.button(btn_txt, key=f"add_direct_{cache_key}_{raw_query}", disabled=already_raw, type="primary"):
                selected_symbol = raw_query
                if len(raw_query) == 12 and raw_query.startswith("IN") and raw_query[2:].isalnum():
                    selected_isin = raw_query

    if selected_symbol:
        try:
            result = add_fn(entity_id, selected_symbol, selected_symbol, False, "", selected_isin)
            if result.get("status") == "added":
                added_sym = result.get("symbol", selected_symbol)
                added_isin = result.get("isin", selected_isin)
                isin_msg = f" ({added_isin})" if added_isin else ""
                st.success(f"✅ {added_sym}{isin_msg} added to wishlist")
                if cache_key in st.session_state:
                    st.session_state[cache_key] = None
                st.rerun()
            else:
                st.info(result.get("message", "Already in wishlist"))
        except Exception as e:
            st.error(f"Add failed: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# Core renderer (shared by single-user & group) — unchanged from v3
# ─────────────────────────────────────────────────────────────────────────────

def _render_core(
    *,
    cache_key:    str,
    entity_id:    int,
    is_group:     bool,
    get_fn,
    add_fn,
    remove_fn,
    sync_fn,
    clear_auto_fn,
    clear_all_fn,
):
    if cache_key not in st.session_state or st.session_state[cache_key] is None:
        with st.spinner("Loading wishlist..."):
            try:
                st.session_state[cache_key] = get_fn(entity_id)
            except Exception as e:
                st.error(f"Failed to load wishlist: {e}")
                st.session_state[cache_key] = []

    rows: list[dict] = st.session_state.get(cache_key, [])

    # ── Wishlist Configuration UI ──────────────────────────────────────────
    wishlist_config = {
        "weights": [
            {"key": "trend_weight", "label": "Trend Weight", "default": 20, "min": 0, "max": 100, "help": "Weight for moving average and directional trend alignment."},
            {"key": "momentum_weight", "label": "Momentum Weight", "default": 30, "min": 0, "max": 100, "help": "Weight for RSI and short-term momentum indicators."},
            {"key": "valuation_weight", "label": "Valuation Weight", "default": 20, "min": 0, "max": 100, "help": "Weight for fundamental valuation buffer."},
            {"key": "seasonality_weight", "label": "Seasonality Weight", "default": 15, "min": 0, "max": 100, "help": "Weight for historical monthly seasonality performance."},
            {"key": "risk_weight", "label": "Risk Buffer Weight", "default": 15, "min": 0, "max": 100, "help": "Weight for distance to stop-loss or support risk buffer."},
        ],
        "lookbacks": [
            {"key": "min_profit", "label": "Minimum Target Profit (₹)", "min": 1000, "max": 50000, "step": 1000, "default": 10000, "help": "Filters out setups where expected absolute profit is less than this."},
            {"key": "profit_target_pct", "label": "Lock-in Profit Target (%)", "min": 1, "max": 50, "step": 1, "default": 10, "help": "Target % return on entry cost."}
        ]
    }
    import frontend.engine_settings_ui as engine_settings_ui
    current_weights, current_lookbacks = engine_settings_ui.render_engine_settings(
        entity_id, "wishlist", wishlist_config, expander_title="⚙️ Wishlist Configuration"
    )
    profit_target_slider = float(current_lookbacks.get("profit_target_pct", 10.0))
    st.session_state["_wishlist_min_profit"] = float(current_lookbacks.get("min_profit", 10000))

    try:
        from recommendation_guides import render_pipeline_guide
    except ImportError:
        from frontend.recommendation_guides import render_pipeline_guide
    render_pipeline_guide("wishlist")


    # Lazy load Wishlist Analysis (non-blocking for fast initial render)
    analysis_cache_key = f"_wl_analysis_{cache_key}"
    analysis_map = st.session_state.get(analysis_cache_key, {})

    # Batch prefetch F&O status for all wishlist symbols so distance table and badges are instant
    fno_missing = [
        r.get("symbol", "").upper()
        for r in rows
        if r.get("symbol") and f"_fno_cache_{r.get('symbol','').upper()}" not in st.session_state
    ]
    if fno_missing:
        try:
            import api_client
            fno_batch = api_client.get_fno_info_batch(fno_missing)
            for sym_u, fno_data in fno_batch.items():
                st.session_state[f"_fno_cache_{sym_u}"] = (
                    bool(fno_data.get("fno_available")),
                    int(fno_data.get("lot_size") or 0)
                )
        except Exception:
            pass

    with st.expander("📊 Distance from Highs & Lows", expanded=False):
        if rows:
            import pandas as pd
            import api_client
            
            def _get_fno(target_sym: str) -> tuple[bool, int]:
                cache_k = f"_fno_cache_{target_sym.upper()}"
                if cache_k in st.session_state:
                    return st.session_state[cache_k]

                for grp_row in st.session_state.get("grp_sm_data") or []:
                    if target_sym.upper() in (str(grp_row.get("Canonical", "")).upper(), str(grp_row.get("Name", "")).upper()):
                        is_fno = "Yes" in str(grp_row.get("F&O", ""))
                        lot_val = grp_row.get("Lot Size")
                        res = (is_fno, int(lot_val) if str(lot_val).isdigit() else 0)
                        st.session_state[cache_k] = res
                        return res
                    for k, v in grp_row.items():
                        if str(k).endswith("_symbol") and str(v).upper() == target_sym.upper():
                            is_fno = "Yes" in str(grp_row.get("F&O", ""))
                            lot_val = grp_row.get("Lot Size")
                            res = (is_fno, int(lot_val) if str(lot_val).isdigit() else 0)
                            st.session_state[cache_k] = res
                            return res
                
                for sm_row in st.session_state.get("sm_grid_data") or []:
                    if target_sym.upper() in (str(sm_row.get("raw_symbol", "")).upper(), 
                                              str(sm_row.get("mapped_symbol", "")).upper(),
                                              str(sm_row.get("canonical_symbol", "")).upper()):
                        res = (bool(sm_row.get("fno_available")), int(sm_row.get("lot_size") or 0))
                        st.session_state[cache_k] = res
                        return res
                
                st.session_state[cache_k] = (False, 0)
                return (False, 0)

            data_rows = []
            for r in rows:
                sym = r.get("symbol", "")
                fno_avail, lot_sz = _get_fno(sym)
                
                state_data = st.session_state.get(f"_ql_{sym}", {})
                price_data = state_data.get("price", {})
                mmm_data = state_data.get("mmm", {})
                
                ltp = float(price_data.get("ltp", 0) or 0)
                mean_90 = float(mmm_data.get("mean", 0) or 0)
                std_dev = float(mmm_data.get("std_dev", 0) or 0)
                
                sigma = (ltp - mean_90) / std_dev if std_dev > 0 and mean_90 > 0 else None
                sigma_str = f"{sigma:+.2f}σ" if sigma is not None else "—"
                
                def calc_pct(target):
                    tgt = float(price_data.get(target, 0) or 0)
                    if tgt > 0 and ltp > 0:
                        pct = (ltp - tgt) / tgt * 100
                        if std_dev > 0 and mean_90 > 0:
                            tgt_sigma = (tgt - mean_90) / std_dev
                            return f"{pct:+.1f}% (₹{tgt:,.2f}, {tgt_sigma:+.2f}σ)"
                        return f"{pct:+.1f}% (₹{tgt:,.2f})"
                    return "—"
                
                data_rows.append({
                    "Symbol": sym,
                    "F&O": "✅" if fno_avail else "—",
                    "Lot Size": lot_sz if lot_sz > 0 else "—",
                    "Current Price": f"₹{ltp:,.2f}" if ltp > 0 else "—",
                    "90D Mean": f"₹{mean_90:,.2f}" if mean_90 > 0 else "—",
                    "Std Dev": f"₹{std_dev:,.2f}" if std_dev > 0 else "—",
                    "Sigma": sigma_str,
                    "1M High": calc_pct("high_1m"),
                    "1M Low": calc_pct("low_1m"),
                    "3M High": calc_pct("high_3m"),
                    "3M Low": calc_pct("low_3m"),
                    "12M High": calc_pct("high_52w"),
                    "12M Low": calc_pct("low_52w"),
                })
            st.caption(
                "💡 **Sigma (σ):** Standard deviation distance from 90-day mean. "
                "Negative values (e.g. -1.0σ to -2.0σ) indicate the stock is trading at a statistical discount (dip buy / sell PE candidate). "
                "Positive values (+1.0σ to +2.0σ) indicate the stock is extended above average."
            )
            st.dataframe(pd.DataFrame(data_rows), use_container_width=True, hide_index=True)
        else:
            st.info("Wishlist is empty.")

    # ── Tracking Panel for High-Confidence Setups (>60%) ────────
    if not is_group and rows:
        try:
            from tracking_ui import render_recommendation_tracker_panel
            high_conf_recs = []
            for wr in rows:
                sym = wr.get("symbol", "")
                if not sym:
                    continue
                an_item = analysis_map.get(sym, {})
                conf_score = float(an_item.get("confidence_score") or 0.0)
                verdict = str(an_item.get("verdict") or "BUY")
                if not conf_score:
                    qd = st.session_state.get(f"_ql_{sym}", {})
                    _intel = st.session_state.get(f"_intel_{sym}_{entity_id}", {})
                    if qd.get("price"):
                        _impact = {
                            "price_levels": qd.get("price", {}),
                            "trend": qd.get("trend", {}),
                            "momentum": qd.get("momentum", {}),
                            "mmm": qd.get("mmm", {}),
                            "seasonal": qd.get("seasonal", {}),
                        }
                        try:
                            _, conf_score = _compute_confidence_criteria(_impact, _intel)
                            verdict = "BUY" if conf_score >= 60 else "MONITOR"
                        except Exception:
                            conf_score = 0.0
                if conf_score < 60.0:
                    continue
                price_data = st.session_state.get(f"_ql_{sym}", {}).get("price", {})
                ltp = float(price_data.get("ltp", 0) or an_item.get("ltp", 0) or 0.0)
                high_conf_recs.append({
                    "symbol": sym,
                    "ltp": ltp,
                    "entry_price": ltp,
                    "current_price": ltp,
                    "confidence_score": conf_score,
                    "verdict": verdict,
                    "notes": f"[Wishlist] Confidence: {conf_score:.0f}% | LTP: ₹{ltp:,.2f}",
                })
            
            render_recommendation_tracker_panel(
                user_id=entity_id,
                recommendations=high_conf_recs,
                source_strategy="wishlist",
                key_prefix=f"wl_track_{entity_id}",
                title="📌 Add High-Confidence Wishlist Setups (>60%) to Tracking",
            )
        except Exception as e:
            st.caption(f"(Tracking panel: {e})")


    held_cache_key = f"_held_syms_{entity_id}_{is_group}"
    held_isin_cache_key = f"_held_isins_{entity_id}_{is_group}"
    if held_cache_key not in st.session_state or held_isin_cache_key not in st.session_state:
        possessed = set()
        possessed_isins = set()
        if not is_group:
            try:
                holdings_data = api_client.get_holdings(entity_id) or []
                for h in holdings_data:
                    q = float(h.get("quantity", 0) or 0)
                    sym = str(h.get("symbol", "")).strip().upper()
                    h_isin = str(h.get("isin", "") or "").strip().upper()
                    if q > 0 and sym:
                        possessed.add(sym)
                    if q > 0 and h_isin:
                        possessed_isins.add(h_isin)
            except Exception:
                pass
            try:
                fno_data = api_client.get_fno_positions(entity_id) or []
                for p in fno_data:
                    q = float(p.get("quantity", 0) or p.get("qty", 0) or 0)
                    und = str(p.get("underlying") or p.get("symbol") or "").strip().upper()
                    if q != 0 and und:
                        possessed.add(und)
            except Exception:
                pass
        st.session_state[held_cache_key] = possessed
        st.session_state[held_isin_cache_key] = possessed_isins
    possessed_set = st.session_state.get(held_cache_key, set())
    possessed_isin_set = st.session_state.get(held_isin_cache_key, set())

    def _is_possessed(r_item):
        s = str(r_item.get("symbol", "")).strip().upper()
        r_isin = str(r_item.get("isin", "") or "").strip().upper()
        if s in possessed_set or (r_isin and r_isin in possessed_isin_set):
            return True
        intel = st.session_state.get(f"_intel_{s}_{entity_id}", {})
        if intel.get("held") or (intel.get("qty") and float(intel.get("qty", 0)) > 0):
            return True
        return False

    with st.expander("📖 Column & Decision Playbook Guide (Signals, Actions & Formulas Explained)", expanded=False):
        st.markdown(r"""
        #### 🎯 What Should I Do With the Stocks I Possess? (Decision Playbook)
        The **Signal** and **F&O Action** columns provide personalized, automated guidance based on your acquisition cost, profit target, and statistical deviation:

        | Signal / Action | Condition & Rationale | Recommended Action |
        | :--- | :--- | :--- |
        | **📈 BOOK PROFIT** | Unrealized gain $\ge$ target % (default 10%) on purchases in current FY. | Lock in profits or raise trailing stop-loss to protect capital. |
        | **🚀 HOLD** | Profitable with strong momentum (`BUY`/`STRONG BUY`) & favorable seasonality. | Ride the uptrend toward the analyst target resistance. |
        | **👀 MONITOR** | Mild profit, but momentum is consolidating or neutral. | Keep holding; watch support levels before taking further action. |
        | **💰 BUY MORE** | Position is deeply oversold ($\sigma < -1.5$ standard deviations below 90D mean). | High statistical probability of mean-reversion. Accumulate equity on dips. |
        | **📉 SELL PE** | Stock is underwater ($LTP < \text{Avg Cost}$) and is F&O eligible. | Sell an OTM cash-secured Put (via *New Position PE* tab) to collect upfront cash premium (`₹ Income`), directly lowering your effective cost basis. |
        | **⏳ NO F&O (Can't Sell PE)** | Stock is underwater but not in the NSE F&O list. | Cannot write options; hold for fundamental recovery or average down in cash market. |
        | **🔄 ROLLOVER** | Open F&O contract with $\le 7$ DTE where the underlying thesis is still intact. | Square off the expiring near-month contract and simultaneously enter the next-month contract to avoid physical settlement. |
        | **✅ SQUARE OFF** | F&O position has achieved target profit or hit the stop-loss boundary. | Exit the open derivative contract in your broker terminal. |
        | **⚠️ EARNINGS WATCH** | Quarterly Results due within $\le 7$ days. Heightened volatility & binary gap risk. | Postpone option writing or fresh entries until post-earnings clarity. |

        ---

        #### 📋 Table Columns Explained:
        | Column | Description |
        | :--- | :--- |
        | **Symbol** | NSE ticker symbol with canonical name & **⚡ CA Event Badge** if Results, Dividend, or Buyback is coming up. |
        | **FY** | Financial Year the shares were bought (e.g. `24-25`). Helps separate legacy holdings from current-year trades. |
        | **Price** | Live market price (LTP) auto-refreshed from NSE / 5paisa feeds. |
        | **Chg%** | Today's percentage price movement from previous close. |
        | **Trend** | Consecutive directional trend streak (`▲ 3d` = up 3 consecutive sessions, `▼ 2d` = down 2 days). |
        | **Multi-Day** | Multi-session breakout indicator (`📈 5d (+4.2%)`) triggering momentum alerts. |
        | **Signal** | Personalized verdict generated from your real average buy price, current P&L %, and technical filters. |
        | **F&O Action** | Derivative-level actionable recommendation (`SELL_CE`, `SELL_PE`, `ROLLOVER`, `SQUARE_OFF`, `HOLD`). |
        | **Conf.** | Confidence score (0%–100%) computed across Trend, Momentum, Valuation, Seasonality, and Risk Buffer. |
        | **Why?** | Expandable card revealing the 5-point criteria pass/fail breakdown, price levels, and trade targets. |
        """)

    wl_flt_key = f"wl_flt_radio_{cache_key}"
    current_flt = st.session_state.get(wl_flt_key, "All Stocks")
    if current_flt == "🔴 My Possessed Stocks (Holdings & Open F&O)":
        pre_filtered = [r for r in rows if _is_possessed(r)]
    elif current_flt == "⚪ Watchlist Only (Not Held)":
        pre_filtered = [r for r in rows if not _is_possessed(r)]
    else:
        pre_filtered = list(rows)

    header_col, n_col, sync_col, edit_col = st.columns([4, 1, 1.5, 1])
    with header_col:
        if len(pre_filtered) != len(rows):
            st.markdown(f"**Showing {len(pre_filtered)} of {len(rows)} stocks**")
        else:
            st.markdown(f"**{len(rows)} stocks**")
    with n_col:
        if st.button("➕", key=f"add_btn_{cache_key}", help="Add stock"):
            st.session_state[f"show_search_{cache_key}"] = not \
                st.session_state.get(f"show_search_{cache_key}", False)
    with sync_col:
        if st.button("🔄 Sync", key=f"sync_{cache_key}", help="Sync from holdings"):
            with st.spinner("Syncing…"):
                try:
                    r = sync_fn(entity_id)
                    st.success(f"Synced — {r.get('added',0)} new")
                    st.session_state[cache_key] = None
                    st.session_state.pop(held_cache_key, None)
                    st.session_state.pop(held_isin_cache_key, None)
                    st.rerun()
                except Exception as e:
                    st.error(str(e))
    with edit_col:
        if st.button("✏️", key=f"edit_btn_{cache_key}", help="Edit / remove"):
            st.session_state[f"edit_mode_{cache_key}"] = not \
                st.session_state.get(f"edit_mode_{cache_key}", False)

    if st.session_state.get(f"show_search_{cache_key}", False):
        _search_and_add_widget(cache_key, entity_id, add_fn, rows)
        st.markdown("---")

    edit_mode          = st.session_state.get(f"edit_mode_{cache_key}", False)
    selected_for_delete: list[str] = st.session_state.get(f"_del_sel_{cache_key}", [])

    st.markdown("---")


    sort_options = [
        "As added",
        "Upcoming Corporate Actions (Earliest First)",
        "Market price ↓",
        "Day change % ↓",
        "Confidence ↓",
        "Alphabetically",
        "Financial Year (Newest First)",
    ]
    sort_key_s   = f"sort_{cache_key}"
    if sort_key_s not in st.session_state:
        st.session_state[sort_key_s] = "As added"

    search_col, wl_flt_col, sort_col = st.columns([1.3, 1.7, 1.0])
    with search_col:
        search_query = st.text_input(
            "🔍 Search in Wishlist:",
            key=f"wl_search_{cache_key}",
            placeholder="e.g. PTL, RELIANCE, TATA...",
            help="Filter wishlist stocks instantly without scrolling",
        ).strip().upper()
    with wl_flt_col:
        wl_filter_choice = st.radio(
            "Filter Stocks:",
            ["All Stocks", "🔴 My Possessed Stocks (Holdings & Open F&O)", "⚪ Watchlist Only (Not Held)"],
            horizontal=True,
            key=wl_flt_key,
            help="Filter wishlist to view what to do with stocks you currently possess vs unowned watchlist stocks."
        )
    with sort_col:
        sort_choice = st.selectbox("Sort by", sort_options, key=sort_key_s)

    if wl_filter_choice == "🔴 My Possessed Stocks (Holdings & Open F&O)":
        display_rows = [r for r in rows if _is_possessed(r)]
    elif wl_filter_choice == "⚪ Watchlist Only (Not Held)":
        display_rows = [r for r in rows if not _is_possessed(r)]
    else:
        display_rows = list(rows)

    if search_query:
        display_rows = [
            r for r in display_rows
            if search_query in str(r.get("symbol", "")).upper()
            or search_query in str(r.get("canonical_symbol", "")).upper()
            or search_query in str(r.get("isin", "")).upper()
            or search_query in str(r.get("company_name", "")).upper()
        ]
        s_c1, s_c2 = st.columns([3.5, 0.5])
        with s_c1:
            st.info(f"🔍 Filtered by **'{search_query}'** — {len(display_rows)} stock(s) matched")
        with s_c2:
            if st.button("✖ Clear", key=f"btn_clr_search_{cache_key}"):
                st.session_state[f"wl_search_{cache_key}"] = ""
                st.rerun()

    # Pre-fetch corporate actions (next 30 days) for all wishlist symbols so sorting and badges have instant data
    ca_key = f"_ca_map_{entity_id}"
    all_wl_syms = [r.get("symbol", "") for r in rows if r.get("symbol")]
    if ca_key not in st.session_state and all_wl_syms and not is_group:
        try:
            st.session_state[ca_key] = api_client.get_upcoming_events_by_symbols(all_wl_syms, days=30)
        except Exception:
            st.session_state[ca_key] = {}

    sorted_rows = list(display_rows)
    if sort_choice == "Upcoming Corporate Actions (Earliest First)":
        ca_map = st.session_state.get(ca_key, {})
        def _ca_sort_key(r):
            sym = r.get("symbol", "")
            ev_list = ca_map.get(sym, [])
            if ev_list:
                valid_days = [
                    int(ev.get("days_left", 999))
                    for ev in ev_list
                    if ev.get("days_left") is not None and int(ev.get("days_left", 999)) >= 0
                ]
                min_days = min(valid_days) if valid_days else 999
                return (0, min_days, sym)
            return (1, 999, sym)
        sorted_rows.sort(key=_ca_sort_key)
    elif sort_choice == "Market price ↓":
        sorted_rows.sort(
            key=lambda r: float(st.session_state.get(f"_ql_{r['symbol']}", {}).get("price", {}).get("ltp", 0) or 0),
            reverse=True,
        )
    elif sort_choice == "Day change % ↓":
        sorted_rows.sort(
            key=lambda r: float(st.session_state.get(f"_ql_{r['symbol']}", {}).get("price", {}).get("change_pct", 0) or 0),
            reverse=True,
        )
    elif sort_choice == "Confidence ↓":
        def _conf_sort_key(r):
            sym = r.get("symbol", "")
            _intel = st.session_state.get(f"_intel_{sym}_{entity_id}", {}) or {}
            _impact = st.session_state.get(f"_impact_{sym}_{entity_id}", {})
            if not _impact:
                _qd = st.session_state.get(f"_ql_{sym}", {})
                if _qd:
                    _impact = {
                        "price_levels": _qd.get("price", {}),
                        "trend": _qd.get("trend", {}),
                        "momentum": _qd.get("momentum", {}),
                        "mmm": _qd.get("mmm", {}),
                        "seasonal": _qd.get("seasonal", {}),
                    }
            if _impact:
                try:
                    _, score = _compute_confidence_criteria(_impact, _intel)
                    return float(score or 0)
                except Exception:
                    return 0.0
            return 0.0
        sorted_rows.sort(key=_conf_sort_key, reverse=True)
    elif sort_choice == "Alphabetically":
        sorted_rows.sort(key=lambda r: r.get("symbol", ""))
    elif sort_choice == "Financial Year (Newest First)":
        sorted_rows.sort(
            key=lambda r: _get_fy_label(
                r.get("buy_date") or st.session_state.get(f"_intel_{r.get('symbol', '')}_{entity_id}", {}).get("buy_date", "")
            ),
            reverse=True,
        )

    import time as _time_mod
    prices_loaded    = st.session_state.get(f"prices_loaded_{cache_key}", False)
    last_price_fetch = st.session_state.get(f"prices_last_fetch_{cache_key}", 0)
    _now             = _time_mod.time()
    _five_min        = 5 * 60

    if not prices_loaded and sorted_rows:
        with st.spinner(f"📡 Loading live prices for {len(sorted_rows)} stocks…"):
            _load_prices_batch(sorted_rows, entity_id, is_group, cache_key)
        st.session_state[f"prices_last_fetch_{cache_key}"] = _now
        st.rerun()

    if prices_loaded and sorted_rows and (_now - last_price_fetch) >= _five_min:
        import threading as _threading
        def _bg_refresh():
            try:
                _load_prices_batch(sorted_rows, entity_id, is_group, cache_key)
                st.session_state[f"prices_last_fetch_{cache_key}"] = _time_mod.time()
            except Exception:
                pass
        _threading.Thread(target=_bg_refresh, daemon=True).start()
        st.session_state[f"prices_last_fetch_{cache_key}"] = _now

    if prices_loaded:
        _elapsed = int(_now - last_price_fetch)
        _age_str  = "just now" if _elapsed < 60 else (
            f"{_elapsed // 60}m ago" if _elapsed < 3600 else f"{_elapsed // 3600}h ago"
        )
        _next_sec = max(0, _five_min - _elapsed)
        _next_str = f"{_next_sec // 60}m {_next_sec % 60}s" if _next_sec > 0 else "any moment"

        c1, c2, c3, c4 = st.columns([1.8, 1.8, 2.2, 2.2])
        with c1:
            if st.button("🔄 Refresh Now", key=f"refresh_prices_{cache_key}"):
                for sym in [r.get("symbol", "") for r in sorted_rows]:
                    st.session_state.pop(f"_ql_{sym}", None)
                    st.session_state.pop(f"_fy_{sym}_{entity_id}", None)
                    st.session_state.pop(f"_intel_{sym}_{entity_id}", None)
                cached_impact_quick_batch.clear()
                st.session_state[f"prices_loaded_{cache_key}"] = False
                st.session_state[f"prices_last_fetch_{cache_key}"] = 0
                st.session_state.pop(held_cache_key, None)
                st.session_state.pop(held_isin_cache_key, None)
                st.session_state.pop(f"_ca_map_{entity_id}", None)
                st.rerun()
        with c2:
            if st.button("💡 Load Suggestions", key=f"load_sug_{cache_key}"):
                if not is_group:
                    syms_missing = [
                        r.get("symbol", "") for r in sorted_rows
                        if r.get("symbol") and f"_sug_{r['symbol']}_{entity_id}" not in st.session_state
                    ]
                    if syms_missing:
                        with st.spinner(f"Fetching suggestions for {len(syms_missing)} stocks…"):
                            batch_sug = api_client.get_suggestion_batch(syms_missing, entity_id)
                        for sym, sug in batch_sug.items():
                            st.session_state[f"_sug_{sym}_{entity_id}"] = sug
                    st.rerun()
                else:
                    st.info("Suggestions available in single-user mode.")
        with c3:
            st.toggle("⚡ Live (10s)", value=True, key=f"_wl_live_{cache_key}", help="Auto-refresh live LTP every 10s during market hours (pauses when a Why? card is open)")
        with c4:
            st.caption(f"⏱ Prices updated {_age_str} · auto-refreshes in {_next_str}")

    if not sorted_rows:
        if wl_filter_choice == "🔴 My Possessed Stocks (Holdings & Open F&O)":
            st.info("ℹ️ **No possessed stocks found in your Wishlist (Null).** You currently have no active equity holdings or open F&O positions matching your Wishlist. Click '🔄 Sync' to auto-import your current holdings into Wishlist.")
        else:
            st.info("ℹ️ **Wishlist is empty (Null).** Click ➕ to add stocks or 🔄 to sync from holdings.")
        return

    if not is_group:
        all_syms = [r.get("symbol", "") for r in sorted_rows if r.get("symbol")]
        if all_syms:
            # Batch fetch intel
            try:
                intel_batch = api_client.get_holding_intel_batch(all_syms, entity_id)
                for sym, intel in intel_batch.items():
                    st.session_state[f"_intel_{sym}_{entity_id}"] = intel
            except Exception:
                pass
            
            # Batch fetch impact (already exists)
            try:
                syms_key = ",".join(sorted(set(all_syms)))
                cached_impact_quick_batch(syms_key, entity_id)
            except Exception:
                pass

            # Batch fetch upcoming corporate actions
            ca_key = f"_ca_map_{entity_id}"
            if ca_key not in st.session_state:
                try:
                    st.session_state[ca_key] = api_client.get_upcoming_events_by_symbols(all_syms, days=30)
                except Exception:
                    st.session_state[ca_key] = {}

    # Pause 10s live fragment while user is inspecting a Why? card or selecting rows to delete
    _any_why_open = any(
        st.session_state.get(f"_why_open_{r.get('symbol', '')}_{entity_id}", False)
        for r in sorted_rows
    )
    import importlib as _imp_wl
    import ui_utils as _ui_utils_wl
    try:
        _imp_wl.reload(_ui_utils_wl)
    except Exception:
        pass
    live_refresh_interval = _ui_utils_wl.live_refresh_interval
    _wl_interval = live_refresh_interval(
        f"_wl_live_{cache_key}",
        default=True,
        seconds=10,
        paused=(_any_why_open or edit_mode or not prices_loaded),
    )

    @st.fragment(run_every=_wl_interval)
    def _render_wishlist_rows_live():
        if _wl_interval is not None:
            _syms = [r.get("symbol", "") for r in sorted_rows if r.get("symbol")]
            if _syms:
                try:
                    _live_map = api_client.fetch_prices_with_change(_syms)
                    if isinstance(_live_map, dict):
                        for _sym in _syms:
                            _info = _live_map.get(_sym) or _live_map.get(_sym.upper())
                            if isinstance(_info, dict) and float(_info.get("price", 0) or 0) > 0:
                                _ql = st.session_state.setdefault(f"_ql_{_sym}", {"price": {}, "trend": {}, "momentum": {}})
                                _p = _ql.setdefault("price", {})
                                _p["ltp"] = round(float(_info["price"]), 4)
                                if _info.get("pct_change") is not None:
                                    _p["change_pct"] = round(float(_info["pct_change"]), 2)
                except Exception:
                    pass

        hc = st.columns([0.4, 1.8, 0.7, 1.0, 0.8, 0.6, 1.1, 1.1, 1.2, 0.8, 0.6])
        labels = ["", "Symbol", "FY", "Price", "Chg%", "Trend", "Multi-Day", "Signal", "F&O Action", "Conf.", ""]
        for col, lbl in zip(hc, labels):
            col.markdown(f"<span style='color:#666;font-size:11px;'>{lbl}</span>",
                         unsafe_allow_html=True)
        st.divider()

        for idx, row in enumerate(sorted_rows):
            _render_stock_row(row, idx, entity_id, is_group, edit_mode, selected_for_delete, profit_target_slider)

    _render_wishlist_rows_live()

    if edit_mode:
        st.session_state[f"_del_sel_{cache_key}"] = selected_for_delete
        if selected_for_delete:
            st.warning(f"Selected for removal: {', '.join(selected_for_delete)}")
            if st.button("🗑 Remove selected", key=f"del_confirm_{cache_key}", type="primary"):
                for sym in selected_for_delete:
                    try:
                        remove_fn(entity_id, sym)
                    except Exception:
                        pass
                st.session_state[cache_key] = None
                st.session_state[f"_del_sel_{cache_key}"] = []
                st.session_state[f"edit_mode_{cache_key}"] = False
                st.rerun()

        col_ca, col_all = st.columns(2)
        with col_ca:
            if st.button("🧹 Remove auto-synced", key=f"clr_auto_{cache_key}"):
                r = clear_auto_fn(entity_id)
                st.info(f"Removed {r.get('removed',0)} auto-synced symbols")
                st.session_state[cache_key] = None
                st.rerun()
        with col_all:
            if st.button("🗑 Clear all", key=f"clr_all_{cache_key}", type="primary"):
                r = clear_all_fn(entity_id)
                st.warning(f"Cleared {r.get('removed',0)} symbols")
                st.session_state[cache_key] = None
                st.rerun()



# ─────────────────────────────────────────────────────────────────────────────
# Public entry points
# ─────────────────────────────────────────────────────────────────────────────

def render_wishlist_tab(user_id: int, is_group: bool = False) -> None:
    st.header(f"{'👥 Group' if is_group else '👤 User'} Wishlist (The Aggregator)")
    st.caption(
        "Prices auto-load and refresh every 5 minutes. "
        "Click **Why?** on any row for a full decision breakdown — verdict, confidence score, and action guide."
    )
    import api_client
    if not is_group:
        api_fns = {
            "get": api_client.get_wishlist,
            "add": api_client.add_to_wishlist,
            "remove": api_client.remove_from_wishlist,
            "sync": api_client.sync_wishlist,
            "clear_auto": api_client.clear_wishlist_auto,
            "clear_all": api_client.clear_wishlist_all,
        }
    else:
        api_fns = {
            "get": api_client.get_group_wishlist,
            "add": api_client.add_to_group_wishlist,
            "remove": api_client.remove_from_group_wishlist,
            "sync": api_client.sync_group_wishlist,
            "clear_auto": api_client.clear_group_wishlist_auto,
            "clear_all": api_client.clear_group_wishlist_all,
        }
    _render_core(
        cache_key    = f"wl_{'group' if is_group else 'user'}_{user_id}",
        entity_id    = user_id,
        is_group     = is_group,
        get_fn       = api_fns["get"],
        add_fn       = api_fns["add"],
        remove_fn    = api_fns["remove"],
        sync_fn      = api_fns["sync"],
        clear_auto_fn= api_fns["clear_auto"],
        clear_all_fn = api_fns["clear_all"],
    )

def render_group_wishlist_tab(group_id: int) -> None:
    render_wishlist_tab(group_id, is_group=True)