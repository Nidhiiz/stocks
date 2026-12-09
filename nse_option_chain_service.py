"""
nse_option_chain_service.py
===========================
Fetches option chain and Implied Volatility (IV) from NSE India.
Includes:
  - Warmed-up requests.Session with browser-like headers & cookies
  - Short-lived in-memory caching to avoid repeated hits for the same underlying
  - Fallback to Black-Scholes IV calculation if NSE API is blocked, closed, or returns 0
"""

import time
import threading
import requests
import urllib.parse
from datetime import datetime, date
import logging
import re, math
from backend.services.analysis_service import compute_implied_volatility, compute_option_greeks, implied_vol_b76

logger = logging.getLogger(__name__)

_NSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
}

_session: requests.Session | None = None
_session_lock = threading.Lock()
_session_created_at: float = 0.0
_SESSION_TTL = 1800  # 30 minutes

# Cache: {SYMBOL: {"data": json_dict, "timestamp": float}}
_CHAIN_CACHE: dict[str, dict] = {}
_CACHE_TTL_SEC = 60.0  # 60 seconds TTL


def _get_nse_session(force_new: bool = False) -> requests.Session:
    """Return a warmed-up NSE session, recreating it if stale or forced."""
    global _session, _session_created_at
    with _session_lock:
        now = time.monotonic()
        if _session is None or force_new or (now - _session_created_at) > _SESSION_TTL:
            s = requests.Session()
            s.headers.update(_NSE_HEADERS)
            try:
                s.get("https://www.nseindia.com/", timeout=10)
                time.sleep(0.5)
            except Exception as e:
                logger.warning(f"[NSE OptionChain] Homepage warm-up warning: {e}")
            _session = s
            _session_created_at = time.monotonic()
        return _session


def _normalize_expiry(d_str: str) -> str:
    """Normalize date string to 'YYYY-MM-DD'."""
    if not d_str:
        return ""
    d_clean = str(d_str).strip()[:10]
    if len(d_clean) == 10 and d_clean[4] == "-" and d_clean[7] == "-":
        return d_clean
    for fmt in ("%d-%b-%Y", "%d-%b-%y", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(str(d_str).strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return d_clean


def fetch_nse_option_chain(symbol: str) -> dict | None:
    """
    Fetch raw Option Chain JSON from NSE for an index or equity symbol.
    Cached for 60 seconds to avoid hammering NSE.
    """
    sym_upper = symbol.strip().upper()
    now = time.time()

    cached = _CHAIN_CACHE.get(sym_upper)
    if cached and (now - cached["timestamp"]) < _CACHE_TTL_SEC:
        return cached["data"]

    is_index = sym_upper in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50")
    if is_index:
        url = f"https://www.nseindia.com/api/option-chain-indices?symbol={sym_upper}"
    else:
        url = f"https://www.nseindia.com/api/option-chain-equities?symbol={urllib.parse.quote(sym_upper)}"

    for attempt in range(2):
        try:
            s = _get_nse_session(force_new=(attempt > 0))
            resp = s.get(url, headers={"Referer": "https://www.nseindia.com/option-chain"}, timeout=2.5)
            if resp.status_code in (401, 403):
                logger.warning(f"[NSE OptionChain] {resp.status_code} for {sym_upper}, recreating session")
                _get_nse_session(force_new=True)
                continue
            if resp.status_code == 200:
                data = resp.json()
                _CHAIN_CACHE[sym_upper] = {"data": data, "timestamp": now}
                return data
            else:
                logger.warning(f"[NSE OptionChain] HTTP {resp.status_code} for {sym_upper}")
        except Exception as e:
            logger.warning(f"[NSE OptionChain] attempt {attempt} error for {sym_upper}: {e}")
            time.sleep(0.3)

    return None


def enrich_positions_with_nse_iv(positions: list[dict]) -> None:
    """
    Enriches open position dicts in-place with:
    - 'iv': Implied Volatility percentage or 'Deep ITM'
    - 'delta', 'gamma', 'theta', 'vega', 'pop': Option Greeks via Black-Scholes / Black-76
    - 'oi', 'oi_change', 'oi_pchange': Open Interest from NSE (or 5paisa fallback)
    - 'spot_price': CMP of underlying stock
    """
    if not positions:
        return

    # Collect unique underlying symbols across ALL positions (both FUT and Options)
    unique_symbols = list({
        str(p.get("underlying", "")).strip().upper()
        for p in positions
        if p.get("underlying")
    })

    from concurrent.futures import ThreadPoolExecutor

    # 1. Batch fetch spot prices in ONE single call
    spot_prices: dict[str, float] = {}
    try:
        from backend.services.engine_price_fetch import fetch_current_prices
        raw_spots = fetch_current_prices(unique_symbols)
        for s, v in raw_spots.items():
            spot_prices[str(s).upper()] = float(v or 0.0)
    except Exception as e:
        logger.warning(f"[NSE IV] Batch spot price fetch error: {e}")

    # Map FUT prices and initialize non-option positions
    fut_prices: dict[tuple, float] = {}
    for p in positions:
        und = str(p.get("underlying", "")).strip().upper()
        itype = str(p.get("instrument_type", "")).upper()
        p_exp = _normalize_expiry(str(p.get("expiry_date", "") or ""))
        p["spot_price"] = spot_prices.get(und, 0.0)
        if itype == "FUT":
            lp = float(p.get("live_price", 0) or 0)
            if lp > 0:
                fut_prices[(und, p_exp)] = lp
            p["iv"] = None
            qty_f = float(p.get("open_qty", 0) or 0)
            p["delta"] = 1.0 if qty_f > 0 else (-1.0 if qty_f < 0 else 0.0)
            p["gamma"] = 0.0
            p["theta"] = 0.0
            p["vega"] = 0.0
            p["pop"] = None
        elif itype not in ("CE", "PE"):
            p["iv"] = None
            p["delta"] = None
            p["gamma"] = None
            p["theta"] = None
            p["vega"] = None
            p["pop"] = None

    option_positions = [
        p for p in positions 
        if str(p.get("instrument_type", "")).upper() in ("CE", "PE")
    ]
    if not option_positions:
        return

    opt_symbols = list({
        str(p.get("underlying") or p.get("symbol") or "").strip().upper()
        for p in option_positions
        if (p.get("underlying") or p.get("symbol"))
    })

    if not opt_symbols:
        return

    # 2. Fetch NSE option chains in parallel with ThreadPoolExecutor
    chains: dict[str, dict | None] = {}
    def _fetch_chain_worker(sym):
        try:
            return sym, fetch_nse_option_chain(sym)
        except Exception as e:
            logger.debug(f"[NSE IV] parallel fetch error {sym}: {e}")
            return sym, None

    with ThreadPoolExecutor(max_workers=max(1, min(len(opt_symbols), 5))) as pool:
        for sym, chain in pool.map(_fetch_chain_worker, opt_symbols):
            chains[sym] = chain

    # 2b. If NSE option chain returned empty/None (e.g. datacenter IP / Akamai), fallback to 5paisa option chain
    five_paisa_chains: dict[str, list[dict]] = {}
    missing_symbols = [s for s in opt_symbols if not chains.get(s)]
    if missing_symbols:
        try:
            from backend.auth_manager import get_client
            client = get_client()
            if client:
                for ms in missing_symbols:
                    try:
                        exp_resp = client.get_expiry("N", ms)
                        if exp_resp and exp_resp.get("Status") == 0:
                            for exp_entry in exp_resp.get("Expiry", []):
                                ts_raw = str(exp_entry.get("ExpiryDate", ""))
                                m_ts = re.search(r'\d+', ts_raw)
                                if m_ts:
                                    ts_val = int(m_ts.group())
                                    fp_chain = client.get_option_chain("N", ms, ts_val)
                                    if isinstance(fp_chain, dict):
                                        opts = fp_chain.get("Options") or fp_chain.get("Data", [])
                                        if opts:
                                            five_paisa_chains.setdefault(ms, []).extend(opts)
                    except Exception as fe:
                        logger.debug(f"[5paisa OptionChain fallback error] {ms}: {fe}")
        except Exception as e:
            logger.debug(f"[5paisa OptionChain client error]: {e}")

    # 3. Enrich each option position
    for p in option_positions:
        und = str(p.get("underlying", "")).strip().upper()
        itype = str(p.get("instrument_type", "")).upper()
        pos_expiry = _normalize_expiry(str(p.get("expiry_date", "") or ""))
        strike = float(p.get("strike_price", 0) or 0)
        live_price = float(p.get("live_price", 0) or 0)

        chain_data = chains.get(und)
        iv_val: float | None = None
        spot_price: float = spot_prices.get(und, 0.0)

        if chain_data and isinstance(chain_data, dict):
            records = chain_data.get("records", {})
            nse_spot = float(records.get("underlyingValue") or 0.0)
            if nse_spot > 0:
                spot_price = nse_spot
                p["spot_price"] = nse_spot
            data_list = records.get("data", [])

            best_item = None
            min_day_diff = 999

            for item in data_list:
                item_exp = _normalize_expiry(str(item.get("expiryDate", "")))
                item_strike = float(item.get("strikePrice", 0) or 0)

                if abs(item_strike - strike) < 0.5:
                    if item_exp == pos_expiry:
                        best_item = item
                        break
                    elif len(item_exp) >= 7 and len(pos_expiry) >= 7 and item_exp[:7] == pos_expiry[:7]:
                        try:
                            d1 = datetime.strptime(item_exp[:10], "%Y-%m-%d").date()
                            d2 = datetime.strptime(pos_expiry[:10], "%Y-%m-%d").date()
                            diff = abs((d1 - d2).days)
                            if diff < min_day_diff and diff <= 7:
                                min_day_diff = diff
                                best_item = item
                        except Exception:
                            pass

            if best_item:
                opt_side = best_item.get(itype, {})
                raw_iv = opt_side.get("impliedVolatility")
                raw_oi = opt_side.get("openInterest")
                raw_oi_chg = opt_side.get("changeinOpenInterest")
                raw_oi_pchg = opt_side.get("pchangeinOpenInterest")

                if raw_oi is not None and float(raw_oi or 0) > 0:
                    p["oi"] = int(float(raw_oi))
                if raw_oi_chg is not None:
                    p["oi_change"] = int(float(raw_oi_chg))
                if raw_oi_pchg is not None:
                    p["oi_pchange"] = round(float(raw_oi_pchg), 2)
                if p.get("volume", 0) <= 0:
                    nse_vol = opt_side.get("totalTradedVolume")
                    if nse_vol and float(nse_vol or 0) > 0:
                        p["volume"] = int(float(nse_vol))

                if raw_iv is not None and float(raw_iv or 0) > 0:
                    iv_val = round(float(raw_iv), 2)
                if spot_price <= 0:
                    spot_price = float(opt_side.get("underlyingValue") or 0.0)
                    p["spot_price"] = spot_price

                # Closing Bid/Ask fallback from NSE if 5paisa didn't provide it
                if not p.get("bid_price") or not p.get("ask_price"):
                    nse_bid = float(opt_side.get("bidprice") or opt_side.get("bidPrice") or 0.0)
                    nse_ask = float(opt_side.get("askPrice") or opt_side.get("askprice") or 0.0)
                    if nse_ask > 0 and nse_bid > 0:
                        p["bid_price"] = round(nse_bid, 2)
                        p["ask_price"] = round(nse_ask, 2)
                        p["bid_ask_spread"] = round(nse_ask - nse_bid, 2)

        # 5paisa option chain fallback for OI, OI change, volume, and quotes if NSE provided none
        if und in five_paisa_chains and (not p.get("oi") or p.get("volume", 0) <= 0 or not p.get("bid_price") or not p.get("ask_price")):
            for opt in five_paisa_chains[und]:
                cp = str(opt.get("CPType") or opt.get("OptionType", "")).upper()
                if cp != itype:
                    continue
                opt_strike = float(opt.get("StrikeRate", 0) or 0)
                if abs(opt_strike - strike) < 0.5:
                    fp_oi = opt.get("OpenInterest")
                    fp_oi_chg = opt.get("ChangeInOI")
                    fp_vol = opt.get("Volume") or opt.get("TotalTradedQty")
                    if fp_oi is not None and float(fp_oi or 0) > 0 and not p.get("oi"):
                        p["oi"] = int(float(fp_oi))
                    if fp_oi_chg is not None and float(fp_oi_chg or 0) != 0 and p.get("oi_change") is None:
                        p["oi_change"] = int(float(fp_oi_chg))
                    if p.get("volume", 0) <= 0 and fp_vol and float(fp_vol or 0) > 0:
                        p["volume"] = int(float(fp_vol))

                    # Bid / Ask extraction from 5paisa option chain
                    fp_bid = float(opt.get("BidRate") or opt.get("BuyRate") or opt.get("BidPrice") or opt.get("Bid") or 0.0)
                    fp_ask = float(opt.get("AskRate") or opt.get("SellRate") or opt.get("AskPrice") or opt.get("Ask") or 0.0)
                    if fp_bid > 0 and not p.get("bid_price"):
                        p["bid_price"] = fp_bid
                    if fp_ask > 0 and not p.get("ask_price"):
                        p["ask_price"] = fp_ask
                    if p.get("bid_price") and p.get("ask_price"):
                        p["bid_ask_spread"] = round(float(p["ask_price"]) - float(p["bid_price"]), 2)
                    break

        # Forward price F: prefer same-expiry futures price, else S * exp(r * T)
        fut_p = fut_prices.get((und, pos_expiry))
        F_val = fut_p if (fut_p and fut_p > 0) else None

        is_call_opt = (itype == "CE")
        is_deep_itm = False

        # Fallback to Black-76 IV calculation using forward price
        if (iv_val is None or iv_val <= 0) and live_price > 0 and strike > 0 and pos_expiry:
            try:
                exp_dt = datetime.strptime(pos_expiry, "%Y-%m-%d").date()
                dte = max(1, (exp_dt - date.today()).days)
                T = dte / 365.0
                r_rate = 0.07
                if not F_val and spot_price > 0:
                    F_val = spot_price * math.exp(r_rate * T)

                if F_val and F_val > 0:
                    calc_iv = implied_vol_b76(
                        F=F_val,
                        K=strike,
                        T=T,
                        r=r_rate,
                        price=live_price,
                        call=is_call_opt,
                    )
                    if calc_iv is not None and calc_iv > 0:
                        iv_val = round(calc_iv, 2)
                    elif calc_iv is None:
                        is_deep_itm = True
            except Exception as e:
                logger.debug(f"[Black-76 IV Fallback] calculation failed for {und} {strike} {itype}: {e}")

        if is_deep_itm:
            p["iv"] = "Deep ITM"
            qty_f = float(p.get("open_qty", 0) or 0)
            p["delta"] = 1.0 if is_call_opt else -1.0
            p["gamma"] = 0.0
            p["theta"] = 0.0
            p["vega"] = 0.0
            p["pop"] = 100.0 if ((is_call_opt and qty_f > 0) or (not is_call_opt and qty_f < 0)) else 0.0
        else:
            p["iv"] = iv_val

            # Compute Greeks via Black-Scholes
            p["delta"] = None
            p["gamma"] = None
            p["theta"] = None
            p["vega"] = None
            p["pop"] = None

            if spot_price > 0 and strike > 0 and iv_val and iv_val > 0 and pos_expiry:
                try:
                    exp_dt = datetime.strptime(pos_expiry, "%Y-%m-%d").date()
                    dte = max(1, (exp_dt - date.today()).days)
                    T = dte / 365.0
                    sigma = iv_val / 100.0
                    g = compute_option_greeks(spot_price, strike, T, 0.07, sigma, itype)
                    p["delta"] = g.get("delta")
                    p["gamma"] = g.get("gamma")
                    p["theta"] = g.get("theta_per_day")
                    p["vega"] = g.get("vega")
                    if g.get("delta") is not None:
                        qty_f = float(p.get("open_qty", 0) or 0)
                        abs_delta = abs(g["delta"])
                        p["pop"] = round((1 - abs_delta) * 100, 1) if qty_f < 0 else round(abs_delta * 100, 1)
                except Exception as ge:
                    logger.debug(f"[Greeks compute error] {und} {strike} {itype}: {ge}")
