import requests
import streamlit as st
API_BASE = "http://127.0.0.1:8001/api/v1"

def _request(method, url, headers=None, timeout=300, **kwargs):
    token = st.session_state.get("token")
    print(f"API CLIENT _request {method} {url} token={token[:10] if token else None}")
    if not headers:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
    return requests.request(method, url, headers=headers, timeout=timeout, **kwargs)

def _post(endpoint, files=None, data=None, timeout=300):
    url = f"{API_BASE}{endpoint}"
    token = st.session_state.get("token")
    print(f"API CLIENT _post {url} token={token[:10] if token else None}")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    resp = requests.post(url, files=files, data=data, headers=headers, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def create_user(username: str, broker: str) -> dict:
    resp = _request("POST",f"{API_BASE}/users/", json={"username": username, "broker": broker})
    resp.raise_for_status()
    return resp.json()

def list_users() -> list[dict]:
    resp = _request("GET",f"{API_BASE}/users/")
    resp.raise_for_status()
    return resp.json()

def upload_equity(files_input, user_id, broker, file_type="EQ"):
    if isinstance(files_input, list):
        files = [("files", (f.name, f.getvalue(), f.type)) for f in files_input]
    else:
        files = [("files", (files_input.name, files_input.getvalue(), files_input.type))]
    data = {"user_id": user_id, "broker": broker, "file_type": file_type}
    return _post("/upload/equity", files=files, data=data)

def get_holdings(user_id: int) -> list[dict]:
    resp = _request("GET",f"{API_BASE}/holdings/{user_id}")
    resp.raise_for_status()
    return resp.json()

def get_transactions(user_id: int) -> list[dict]:
    resp = _request("GET",f"{API_BASE}/transactions/{user_id}")
    resp.raise_for_status()
    return resp.json()

def update_transactions(user_id: int, updates: list[dict]) -> dict:
    resp = _request("POST", f"{API_BASE}/transactions/{user_id}/batch-update", json={"updates": updates})
    resp.raise_for_status()
    return resp.json()


def get_pnl(user_id: int) -> list[dict]:
    resp = _request("GET",f"{API_BASE}/pnl/{user_id}")
    resp.raise_for_status()
    return resp.json()

def get_intraday(user_id: int) -> list[dict]:
    resp = _request("GET",f"{API_BASE}/intraday/{user_id}")
    resp.raise_for_status()
    return resp.json()

def upload_fno(files_input, user_id, broker, file_type="FNO"):
    if isinstance(files_input, list):
        files = [("files", (f.name, f.getvalue(), f.type)) for f in files_input]
    else:
        files = [("files", (files_input.name, files_input.getvalue(), files_input.type))]
    data = {"user_id": user_id, "broker": broker, "file_type": file_type}
    return _post("/upload/fno", files=files, data=data)

def get_fno_positions(user_id: int, show_expired: bool = False) -> list[dict]:
    resp = _request(
        "GET",
        f"{API_BASE}/fno/positions/{user_id}",
        params={"show_expired": str(show_expired).lower()}
    )
    resp.raise_for_status()
    return resp.json()
def get_fno_pnl(user_id: int, start_date: str = None, end_date: str = None) -> list[dict]:
    params = {}
    if start_date: params['start_date'] = start_date
    if end_date: params['end_date'] = end_date
    resp = _request('GET', f'{API_BASE}/fno/pnl/{user_id}', params=params)
    resp.raise_for_status()
    return resp.json()

def get_stock_master_grid(user_id: int) -> list[dict]:
    resp = _request("GET",f"{API_BASE}/stock-master/grid/{user_id}")
    resp.raise_for_status()
    return resp.json()

def get_unmatched_symbols(user_id: int) -> list[dict]:
    resp = _request("GET",f"{API_BASE}/stock-master/unmatched/{user_id}")
    resp.raise_for_status()
    return resp.json()

def link_symbol(user_id: int, raw_symbol: str, broker: str, isin: str) -> dict:
    resp = _request("POST",
        f"{API_BASE}/stock-master/link",
        params={"user_id": user_id, "raw_symbol": raw_symbol, "broker": broker, "isin": isin}
    )
    resp.raise_for_status()
    return resp.json()

def get_wishlist(user_id: int):
    r = _request("GET", f"{API_BASE}/wishlist/{user_id}")
    r.raise_for_status()
    return r.json()

import json

def get_wishlist_analysis(user_id: int, weights: dict = None, lookbacks: dict = None):
    params = {}
    if weights: params["weights_json"] = json.dumps(weights)
    if lookbacks: params["lookbacks_json"] = json.dumps(lookbacks)
    r = _request("GET", f"{API_BASE}/wishlist/{user_id}/analysis", params=params)
    r.raise_for_status()
    return r.json()

def get_user_stats(user_id: int) -> dict:
    resp = _request("GET",f"{API_BASE}/stats/{user_id}")
    resp.raise_for_status()
    return resp.json()

def run_harvest(user_id: int, start: str, end: str):
    resp = _request("POST",f"{API_BASE}/tax-harvest/{user_id}?start={start}&end={end}")
    resp.raise_for_status()
    return resp.json()

def upload_ledger(file, user_id: int, broker: str = 'auto') -> dict:
    """
    Upload a ledger file.
    broker: '5paisa' | 'IIFL' | 'Zerodha' | 'auto' (auto-detect from filename)
    """
    resp = _request(
        'POST',
        f'{API_BASE}/ledger/upload',
        files={'file': (file.name, file.getvalue())},
        data={'user_id': user_id, 'broker': broker},
    )
    resp.raise_for_status()
    return resp.json()
 
 
def get_ledger(user_id: int, from_date: str = None, to_date: str = None, broker: str = None) -> list[dict]:
    params = {}
    if from_date: params["from_date"] = from_date
    if to_date: params["to_date"] = to_date
    if broker and broker != "All Brokers": params["broker"] = broker
    resp = _request('GET', f'{API_BASE}/ledger/{user_id}', params=params)
    resp.raise_for_status()
    return resp.json()
 
 
def get_ledger_periods(user_id: int) -> list[dict]:
    """Return per-upload period summaries (opening/closing balance, date range, etc.)."""
    resp = _request('GET', f'{API_BASE}/ledger/periods/{user_id}')
    resp.raise_for_status()
    return resp.json()

def update_ledger_reason(entry_id: int, reason: str) -> dict:
    resp = _request("POST", f"{API_BASE}/ledger/{entry_id}/reason", json={"reason": reason})
    resp.raise_for_status()
    return resp.json()

def reprocess_ledger_reasons(user_id: int) -> dict:
    resp = _request("POST", f"{API_BASE}/ledger/reprocess/{user_id}")
    resp.raise_for_status()
    return resp.json()

def get_monthly_intent_report(user_id: int, month: str = None) -> dict:
    params = {}
    if month:
        params["month"] = month
    resp = _request("GET", f"{API_BASE}/ledger/intent-report/{user_id}", params=params)
    resp.raise_for_status()
    return resp.json()


def get_ledger_reconciliation(user_id: int, broker: str = None, from_date: str = None, to_date: str = None) -> dict:
    """Fetch T-Account zero-sum reconciliation for the user's ledger, optionally filtered by broker and date range."""
    params = {}
    if broker and broker != "All Brokers": params["broker"] = broker
    if from_date: params["from_date"] = from_date
    if to_date: params["to_date"] = to_date
    resp = _request("GET", f"{API_BASE}/ledger/reconciliation/{user_id}", params=params)
    resp.raise_for_status()
    return resp.json()

def get_user_brokers(user_id: int) -> list:
    try:
        resp = _request("GET", f"{API_BASE}/ledger/brokers/{user_id}")
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return []


def update_ledger_bucket(entry_id: int, bucket: str) -> bool:
    """Update account_bucket for a single ledger entry."""
    try:
        resp = _request("POST", f"{API_BASE}/ledger/{entry_id}/bucket", json={"bucket": bucket})
        resp.raise_for_status()
        return resp.json().get("status") == "success"
    except Exception:
        return False





def seed_corp_actions(user_id: int) -> dict:
    resp = _request("POST",f"{API_BASE}/corp-actions/seed/{user_id}")
    resp.raise_for_status()
    return resp.json()

def get_corp_actions(user_id: int) -> list[dict]:
    resp = _request("GET",f"{API_BASE}/corp-actions/{user_id}")
    resp.raise_for_status()
    return resp.json()

def get_upcoming_corporate_actions(user_id: int, days: int = 30, refresh: bool = False) -> list[dict]:
    params = {"days": days}
    if refresh:
        params["refresh"] = "true"
    resp = _request("GET", f"{API_BASE}/corp-actions/upcoming/{user_id}", params=params)
    resp.raise_for_status()
    return resp.json()

def get_upcoming_events_by_symbols(symbols: list[str], days: int = 30) -> dict[str, list[dict]]:
    """Fetch upcoming corporate events map for a specific list of symbols."""
    if not symbols:
        return {}
    try:
        resp = _request("POST", f"{API_BASE}/corp-actions/upcoming-by-symbols", json={"symbols": symbols, "days": days}, timeout=10)
        if resp.status_code == 200:
            return resp.json()
    except Exception as e:
        logger.debug(f"[api_client] get_upcoming_events_by_symbols error: {e}")
    return {}

def get_corp_actions_fy(user_id: int, fy_start: str, fy_end: str, action_types: list[str]) -> list[dict]:
    params = {
        "fy_start": fy_start,
        "fy_end": fy_end,
    }
    # action_types needs to be passed as multiple query parameters: ?action_types=DIVIDEND&action_types=BONUS
    # requests handles list in params automatically if provided as list
    params["action_types"] = action_types
    resp = _request("GET", f"{API_BASE}/corp-actions/fy/{user_id}", params=params)
    resp.raise_for_status()
    return resp.json()

def add_manual_corp_action(user_id: int, data: dict) -> dict:
    resp = _request("POST",f"{API_BASE}/corp-actions/manual/{user_id}", json=data)
    resp.raise_for_status()
    return resp.json()

def sync_nse_corp_actions(user_id: int, force_refresh: bool = False) -> dict:
    params = {"force_refresh": "true"} if force_refresh else {}
    resp = _request("POST", f"{API_BASE}/corp-actions/sync-nse/{user_id}", params=params)
    resp.raise_for_status()
    return resp.json()

def update_corp_action_price(user_id: int, ca_id: int, price: float) -> dict:
    resp = _request("PUT", f"{API_BASE}/corp-actions/update-price/{user_id}/{ca_id}", json={"price": price})
    resp.raise_for_status()
    return resp.json()

def get_ipos(query: str = "", limit: int = 100, offset: int = 0) -> dict:
    params = {"limit": limit, "offset": offset}
    if query:
        params["q"] = query
    resp = _request("GET", f"{API_BASE}/ipo/list", params=params)
    resp.raise_for_status()
    return resp.json()

def add_manual_ipo(data: dict) -> dict:
    resp = _request("POST", f"{API_BASE}/ipo/upsert", json=data)
    resp.raise_for_status()
    return resp.json()

def sync_ipos() -> dict:
    resp = _request("POST", f"{API_BASE}/ipo/sync")
    resp.raise_for_status()
    return resp.json()

def add_manual_equity(user_id: int, txn: dict) -> dict:
    resp = _request("POST",f"{API_BASE}/manual/equity?user_id={user_id}", json=txn)
    resp.raise_for_status()
    return resp.json()

def add_manual_fno(user_id: int, txn: dict) -> dict:
    resp = _request("POST",f"{API_BASE}/manual/fno?user_id={user_id}", json=txn)
    resp.raise_for_status()
    return resp.json()

def delete_manual_equity(txn_id: int, user_id: int) -> dict:
    resp = _request("DELETE",f"{API_BASE}/manual/equity/{txn_id}?user_id={user_id}")
    resp.raise_for_status()
    return resp.json()

def delete_manual_fno(txn_id: int, user_id: int) -> dict:
    resp = _request("DELETE",f"{API_BASE}/manual/fno/{txn_id}?user_id={user_id}")
    resp.raise_for_status()
    return resp.json()

def create_group(name: str) -> dict:
    resp = _request("POST",f"{API_BASE}/groups/", json={"name": name})
    if resp.status_code >= 400:
        detail = None
        try:
            detail = resp.json().get("detail")
        except Exception:
            pass
        if detail:
            raise ValueError(detail)
    resp.raise_for_status()
    return resp.json()

def list_groups() -> list[dict]:
    resp = _request("GET",f"{API_BASE}/groups/")
    resp.raise_for_status()
    return resp.json()

def add_group_member(group_id: int, user_id: int, role: str = "") -> dict:
    resp = _request("POST",f"{API_BASE}/groups/{group_id}/members/{user_id}?broker_role={role}")
    resp.raise_for_status()
    return resp.json()

def remove_group_member(group_id: int, user_id: int) -> dict:
    resp = _request("DELETE",f"{API_BASE}/groups/{group_id}/members/{user_id}")
    resp.raise_for_status()
    return resp.json()

def get_group_members(group_id: int) -> list[dict]:
    resp = _request("GET",f"{API_BASE}/groups/{group_id}/members")
    resp.raise_for_status()
    return resp.json()

def get_group_holdings(group_id: int) -> list[dict]:
    resp = _request("GET",f"{API_BASE}/groups/{group_id}/holdings")
    resp.raise_for_status()
    return resp.json()

def delete_user(user_id: int):
    resp = _request("DELETE",f"{API_BASE}/users/{user_id}")
    resp.raise_for_status()

def check_user_exists(user_id: int) -> dict | None:
    try:
        resp = _request("GET", f"{API_BASE}/users/{user_id}/exists", timeout=10)
        if resp.status_code == 200:
            return resp.json()
    except Exception:
        pass
    return None
    
# ---------- Group delete (if not already present) ----------
def delete_group(group_id: int):
    resp = _request("DELETE",f"{API_BASE}/groups/{group_id}")
    resp.raise_for_status()
    
def get_merged_transactions(user_ids: list[int]) -> list[dict]:
    resp = _request("GET",f"{API_BASE}/merged/transactions", params={"user_ids": user_ids})
    resp.raise_for_status()
    return resp.json()

def get_merged_pnl(user_ids: list[int]) -> list[dict]:
    resp = _request("GET",f"{API_BASE}/merged/pnl", params={"user_ids": user_ids})
    resp.raise_for_status()
    return resp.json()

def get_merged_intraday(user_ids: list[int]) -> list[dict]:
    resp = _request("GET",f"{API_BASE}/merged/intraday", params={"user_ids": user_ids})
    resp.raise_for_status()
    return resp.json()

def get_merged_fno_positions(user_ids: list[int]) -> list[dict]:
    resp = _request("GET",f"{API_BASE}/merged/fno_positions", params={"user_ids": user_ids})
    resp.raise_for_status()
    return resp.json()

def get_merged_fno_pnl(user_ids: list[int]) -> list[dict]:
    resp = _request("GET",f"{API_BASE}/merged/fno_pnl", params={"user_ids": user_ids})
    resp.raise_for_status()
    return resp.json()

def run_harvest_multi(user_ids: list[int], start: str, end: str):
    params = {
        "start": start,
        "end": end,
    }
    # Pass user_ids as a list – requests will encode it as user_ids=1&user_ids=2&...
    resp = _request("POST",
        f"{API_BASE}/tax-harvest",
        params={**params, "user_ids": user_ids}
    )
    resp.raise_for_status()
    return resp.json()

def fetch_prices(symbols: list[str]) -> dict:
    resp = _request("GET",f"{API_BASE}/prices", params={"symbols": symbols})
    resp.raise_for_status()
    return resp.json()

def rename_stock(isin: str, new_name: str) -> dict:
    resp = requests.put(f"{API_BASE}/stock-master/rename", json={"isin": isin, "new_name": new_name})
    resp.raise_for_status()
    return resp.json()

def get_processed_files(user_id: int) -> list[dict]:
    resp = _request("GET",f"{API_BASE}/upload/history/{user_id}")
    resp.raise_for_status()
    return resp.json()

def download_file_content(user_id: int, filename: str) -> bytes | None:
    resp = _request("GET", f"{API_BASE}/upload/download/{user_id}/{filename}")
    if resp.status_code == 200:
        return resp.content
    return None

def get_fno_transactions(user_id: int) -> list[dict]:
    resp = _request("GET",f"{API_BASE}/fno/transactions/{user_id}")
    resp.raise_for_status()
    return resp.json()

def update_fno_transactions(user_id: int, updates: list[dict]) -> dict:
    resp = _request("POST", f"{API_BASE}/fno/transactions/{user_id}/batch-update", json={"updates": updates})
    resp.raise_for_status()
    return resp.json()

# ---------- Group Stock Master (already present? If not, add) ----------
def get_group_stock_master(group_id):
    resp = _request("GET",f"{API_BASE}/groups/{group_id}/stock-master")
    resp.raise_for_status()
    return resp.json()

def get_fy_holdings(user_id: int, fy_end: str = None) -> list[dict]:
    params = {}
    if fy_end:
        params['fy_end'] = fy_end
    resp = _request("GET",f"{API_BASE}/holdings/fy/{user_id}", params=params)
    resp.raise_for_status()
    return resp.json()

def get_holding_lots(user_id: int) -> list[dict]:
    resp = _request("GET",f"{API_BASE}/holdings/lots/{user_id}")
    resp.raise_for_status()
    return resp.json()


def create_portfolio_user(username: str, broker: str) -> dict:
    resp = _request("POST", f"{API_BASE}/portfolio-users", json={"username": username, "broker": broker})
    resp.raise_for_status()
    return resp.json()

def get_active_covered_calls(user_id: int) -> list[dict]:
    resp = _request("GET", f"{API_BASE}/ce_pe/active_covered_calls/{user_id}")
    resp.raise_for_status()
    return resp.json()

def get_ce_pe_covered_calls(user_id: int, weights: dict = None, lookbacks: dict = None) -> list[dict]:
    params = {}
    if weights: params["weights_json"] = json.dumps(weights)
    if lookbacks: params["lookbacks_json"] = json.dumps(lookbacks)
    resp = _request("GET", f"{API_BASE}/ce_pe/covered_calls/{user_id}", params=params)
    resp.raise_for_status()
    return resp.json()

def get_ce_pe_new_positions(user_id: int, weights: dict = None, lookbacks: dict = None) -> list[dict]:
    params = {}
    if weights: params["weights_json"] = json.dumps(weights)
    if lookbacks: params["lookbacks_json"] = json.dumps(lookbacks)
    resp = _request("GET", f"{API_BASE}/ce_pe/new_positions/{user_id}", params=params)
    resp.raise_for_status()
    return resp.json()

def get_loss_recovery(user_id: int, weights: dict = None, lookbacks: dict = None) -> list[dict]:
    params = {}
    if weights: params["weights_json"] = json.dumps(weights)
    if lookbacks: params["lookbacks_json"] = json.dumps(lookbacks)
    resp = _request("GET", f"{API_BASE}/loss_recovery/{user_id}", params=params)
    resp.raise_for_status()
    return resp.json()



def download_scrip_master() -> dict:
    """Trigger auto-download of ScripMaster from 5paisa URL into DB."""
    resp = _request("POST", f"{API_BASE}/stock-master/download-scrip-master")
    resp.raise_for_status()
    return resp.json()


def upload_scrip_master(file) -> dict:
    """Upload ScripMaster_all.csv to seed the DB cache."""
    resp = _request(
        "POST",
        f"{API_BASE}/stock-master/upload-scrip-master",
        files={"file": (file.name, file.getvalue(), "text/csv")},
    )
    resp.raise_for_status()
    return resp.json()


def get_scrip_master_stats() -> dict:
    """Get scrip_master_cache table stats."""
    resp = _request("GET", f"{API_BASE}/stock-master/scrip-master-stats")
    resp.raise_for_status()
    return resp.json()


def refresh_fno_from_scrip_master() -> dict:
    """Re-resolve F&O lot sizes for all stocks from the new ScripMaster DB."""
    resp = _request("POST", f"{API_BASE}/stock-master/refresh-all")
    resp.raise_for_status()
    return resp.json()


def get_ce_pe_screener_data(user_id: int) -> dict:
    resp = _request("GET", f"{API_BASE}/ce-pe-screener/{user_id}")
    resp.raise_for_status()
    return resp.json()

def get_advanced_screener_data(user_id: int) -> dict:
    """
    Advanced options screener — full 8-step pipeline (Section B).
    Returns {"status": "success"/"error", "rows": int, "data": [...]}.
    Heavy call — allow 30-40 sec.
    """
    resp = _request("GET", f"{API_BASE}/advanced-options-screener/{user_id}")
    resp.raise_for_status()
    return resp.json()

def get_group_advanced_screener_data(group_id: int) -> dict:
    """
    Group advanced options screener — full pipeline aggregated across members.
    Returns {"status": "success"/"error", "rows": int, "data": [...]}.
    Heavy call — allow 30-50 sec.
    """
    resp = _request("GET", f"{API_BASE}/advanced-options-screener/group/{group_id}")
    resp.raise_for_status()
    return resp.json()


def get_covered_call_analysis(user_id: int) -> dict:
    """
    Returns covered_calls, uncovered, correction_module tables for tab5.
    """
    resp = _request("GET", f"{API_BASE}/covered-call-analysis/{user_id}")
    resp.raise_for_status()
    return resp.json()


def get_master_reference_positions(requesting_account_id: int) -> dict:
    """
    For child accounts: returns Account 1's positions that are NOT covered calls.
    """
    resp = _request("GET", f"{API_BASE}/ce_pe/master-reference-positions/{requesting_account_id}")
    resp.raise_for_status()
    return resp.json()


# ─────────────────────────────────────────────────────────────────────────────
# Wishlist — Single User
# ─────────────────────────────────────────────────────────────────────────────

def get_merged_ledger(user_ids: list[int]) -> list[dict]:
    params = "&".join(f"user_ids={uid}" for uid in user_ids)
    resp = _request("GET", f"{API_BASE}/merged/ledger?{params}")
    resp.raise_for_status()
    return resp.json()

def get_group_master_reference_positions(gid: str) -> dict:
    resp = _request("GET", f"{API_BASE}/ce_pe/group/{gid}/master-reference-positions")
    resp.raise_for_status()
    return resp.json()


def add_to_wishlist(
    user_id: int,
    symbol: str,
    canonical_symbol: str = "",
    is_auto_added: bool = False,
    notes: str = "",
    isin: str = "",
) -> dict:
    """Add a symbol or ISIN to a user's wishlist."""
    resp = _request(
        "POST",
        f"{API_BASE}/wishlist/{user_id}/add",
        json={
            "symbol":           symbol,
            "canonical_symbol": canonical_symbol,
            "is_auto_added":    is_auto_added,
            "notes":            notes,
            "isin":             isin,
        },
    )
    resp.raise_for_status()
    return resp.json()


def remove_from_wishlist(user_id: int, symbol: str) -> dict:
    """Remove a symbol from a user's wishlist."""
    resp = _request("DELETE", f"{API_BASE}/wishlist/{user_id}/symbol/{symbol}")
    resp.raise_for_status()
    return resp.json()


def sync_wishlist(user_id: int) -> dict:
    """Auto-populate user wishlist from holdings + open F&O positions."""
    resp = _request("POST", f"{API_BASE}/wishlist/{user_id}/sync")
    resp.raise_for_status()
    return resp.json()


def clear_wishlist_auto(user_id: int) -> dict:
    """Remove auto-synced symbols; keep manually added ones."""
    resp = _request("DELETE", f"{API_BASE}/wishlist/{user_id}/clear-auto")
    resp.raise_for_status()
    return resp.json()


def clear_wishlist_all(user_id: int) -> dict:
    """Remove ALL symbols from a user's wishlist."""
    resp = _request("DELETE", f"{API_BASE}/wishlist/{user_id}/clear-all")
    resp.raise_for_status()
    return resp.json()


# ─────────────────────────────────────────────────────────────────────────────
# Wishlist — Group
# ─────────────────────────────────────────────────────────────────────────────

def get_group_wishlist(group_id: int):
    r = _request("GET", f"{API_BASE}/wishlist/group/{group_id}")
    r.raise_for_status()
    return r.json()

def get_group_wishlist_analysis(group_id: int, weights: dict = None, lookbacks: dict = None):
    params = {}
    if weights: params["weights_json"] = json.dumps(weights)
    if lookbacks: params["lookbacks_json"] = json.dumps(lookbacks)
    r = _request("GET", f"{API_BASE}/wishlist/group/{group_id}/analysis", params=params)
    r.raise_for_status()
    return r.json()


def add_to_group_wishlist(
    group_id: int,
    symbol: str,
    canonical_symbol: str = "",
    is_auto_added: bool = False,
    notes: str = "",
    isin: str = "",
) -> dict:
    """Add a symbol or ISIN to a group's wishlist."""
    resp = _request(
        "POST",
        f"{API_BASE}/wishlist/group/{group_id}/add",
        json={
            "symbol":           symbol,
            "canonical_symbol": canonical_symbol,
            "is_auto_added":    is_auto_added,
            "notes":            notes,
            "isin":             isin,
        },
    )
    resp.raise_for_status()
    return resp.json()


def remove_from_group_wishlist(group_id: int, symbol: str) -> dict:
    """Remove a symbol from a group's wishlist."""
    resp = _request("DELETE", f"{API_BASE}/wishlist/group/{group_id}/symbol/{symbol}")
    resp.raise_for_status()
    return resp.json()


def sync_group_wishlist(group_id: int) -> dict:
    """Auto-populate group wishlist from all members' holdings + F&O."""
    resp = _request("POST", f"{API_BASE}/wishlist/group/{group_id}/sync")
    resp.raise_for_status()
    return resp.json()


def clear_group_wishlist_auto(group_id: int) -> dict:
    """Remove auto-synced symbols from group wishlist."""
    resp = _request("DELETE", f"{API_BASE}/wishlist/group/{group_id}/clear-auto")
    resp.raise_for_status()
    return resp.json()


def clear_group_wishlist_all(group_id: int) -> dict:
    """Remove ALL symbols from a group's wishlist."""
    resp = _request("DELETE", f"{API_BASE}/wishlist/group/{group_id}/clear-all")
    resp.raise_for_status()
    return resp.json()


# def get_impact(symbol: str, user_id: int = None) -> dict:
#     params = {}
#     if user_id:
#         params["user_id"] = user_id
#     resp = _request("GET", f"{API_BASE}/impact/{symbol}", params=params)
#     resp.raise_for_status()
#     return resp.json()

# def get_suggestion(symbol: str, user_id: int, spot: float = 0) -> dict:
#     resp = _request("GET", f"{API_BASE}/suggest/{symbol}",
#                     params={"user_id": user_id, "spot": spot})
#     resp.raise_for_status()
#     return resp.json()




# ─────────────────────────────────────────────────────────────────────────────
# NSE autocomplete search
# ─────────────────────────────────────────────────────────────────────────────

def nse_search(query: str) -> list[dict]:
    """
    Autocomplete NSE symbols.
    Returns list of {symbol, name, exchange}.
    """
    if not query or not query.strip():
        return []
    try:
        resp = _request("GET", f"{API_BASE}/nse-search", params={"q": query.strip()})
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return []


# ─────────────────────────────────────────────────────────────────────────────
# Holding intelligence (My Holdings tab in Why dropdown)
# ─────────────────────────────────────────────────────────────────────────────
@st.cache_data(ttl=60, show_spinner=False)
def get_holding_intel(symbol: str, user_id: int) -> dict:
    """
    Returns holding details + sell/hold signal for a user's position.
    Keys: held, qty, avg_buy_price, buy_date, holding_days, term,
          pnl, pnl_pct, xirr_approx, signal, signal_reason, confidence_add
    """
    resp = _request(
        "GET",
        f"{API_BASE}/holding-intel/{symbol}",
        params={"user_id": user_id}
    )
    resp.raise_for_status()
    return resp.json()


def get_holding_intel_batch(symbols: list[str], user_id: int) -> dict:
    """
    Batch returns holding details for multiple symbols.
    Returns: { SYMBOL: { held, qty, avg_buy_price, buy_date, ... } }
    """
    if not symbols:
        return {}
    try:
        syms_str = ",".join(symbols)
        resp = _request(
            "GET",
            f"{API_BASE}/holding-intel/batch",
            params={"symbols": syms_str, "user_id": user_id},
            timeout=10,
        )
        if resp.status_code == 200:
            return resp.json()
    except Exception as e:
        logger.debug(f"[api_client] get_holding_intel_batch error: {e}")
    return {}


# ─────────────────────────────────────────────────────────────────────────────
# Full impact bundle (Why dropdown — all tabs)
# ─────────────────────────────────────────────────────────────────────────────

def get_impact(symbol: str, user_id: int | None = None) -> dict:
    """
    Returns full analysis bundle: price_levels, mmm, seasonal, trend,
    momentum, analyst, news, corp_events, account_context.
    """
    params = {}
    if user_id:
        params["user_id"] = user_id
    resp = _request("GET", f"{API_BASE}/impact/{symbol}", params=params)
    resp.raise_for_status()
    return resp.json()


def get_impact_quick_batch(symbols: list[str], user_id: int | None = None) -> dict:
    """
    Fast batch: price_levels + trend + momentum only for multiple symbols.
    Returns { SYMBOL: { price_levels, trend, momentum } }
    """
    if not symbols:
        return {}
    params = {"symbols": ",".join(symbols)}
    if user_id:
        params["user_id"] = user_id
    try:
        resp = _request("GET", f"{API_BASE}/impact/quick-batch", params=params)
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return {}


def get_impact_batch(symbols: list[str], user_id: int | None = None, quick: bool = False) -> dict:
    """
    Full batch impact for multiple symbols.
    Returns { SYMBOL: <full impact dict> }
    Set quick=True to skip analyst/news APIs (faster).
    """
    if not symbols:
        return {}
    params = {"symbols": ",".join(symbols), "quick": str(quick).lower()}
    if user_id:
        params["user_id"] = user_id
    try:
        resp = _request("GET", f"{API_BASE}/impact/batch", params=params)
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return {}


# ─────────────────────────────────────────────────────────────────────────────
# Suggestion engine
# ─────────────────────────────────────────────────────────────────────────────


def get_suggestion_batch(symbols: list[str], user_id: int = 0) -> dict:
    """
    Batch suggestions for multiple symbols in one API call.
    Returns { SYMBOL: <suggestion dict> }
    """
    if not symbols:
        return {}
    try:
        resp = _request("GET", f"{API_BASE}/suggest/batch",
                        params={"symbols": ",".join(symbols), "user_id": user_id})
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return {}

def get_suggestion(symbol: str, user_id: int, spot: float = 0.0) -> dict:
    resp = _request(
        "GET",
        f"{API_BASE}/suggest/{symbol}",
        params={"user_id": user_id, "spot": spot}
    )
    resp.raise_for_status()
    return resp.json()

def get_pending_adjustments_stored(user_id: int) -> list[dict]:
    """
    Fast read — returns PENDING records already in DB.
    Use for notification badge on page load (no 5paisa API calls).
    """
    resp = _request("GET", f"{API_BASE}/fno/adjustments/pending-stored/{user_id}")
    resp.raise_for_status()
    return resp.json()
 
 
def detect_pending_adjustments(user_id: int) -> list[dict]:
    """
    Full detection run (hits 5paisa for spot prices).
    Call once per session when the user opens Tab 5.
    """
    resp = _request("GET", f"{API_BASE}/fno/adjustments/pending/{user_id}")
    resp.raise_for_status()
    return resp.json()
 
 
def apply_fno_adjustment(adjustment_id: int, user_id: int) -> dict:
    """Apply a dividend adjustment synthetically (P&L neutral SELL+BUY pair)."""
    resp = _request(
        "POST",
        f"{API_BASE}/fno/adjustments/apply/{adjustment_id}",
        params={"user_id": user_id},
    )
    resp.raise_for_status()
    return resp.json()
 
 
def skip_fno_adjustment(adjustment_id: int, user_id: int) -> dict:
    """Mark adjustment as SKIPPED (user will upload adjusted trades)."""
    resp = _request(
        "POST",
        f"{API_BASE}/fno/adjustments/skip/{adjustment_id}",
        params={"user_id": user_id},
    )
    resp.raise_for_status()
    return resp.json()
 
 
def get_adjustment_history(user_id: int) -> list[dict]:
    """Return full audit log of all dividend adjustments for a user."""
    resp = _request("GET", f"{API_BASE}/fno/adjustments/history/{user_id}")
    resp.raise_for_status()
    return resp.json()

def get_stale_fno_positions(user_id: int) -> dict:
        resp = _request("GET", f"{API_BASE}/fno/stale-positions/{user_id}")
        resp.raise_for_status()
        return resp.json()

def get_fno_rollover_analysis(user_id: int, source_month: str = None, target_month: str = None) -> dict:
    """Fetch F&O rollover and carry-forward analysis comparing source month to target month."""
    params = {}
    if source_month:
        params["source_month"] = source_month
    if target_month:
        params["target_month"] = target_month
    resp = _request("GET", f"{API_BASE}/fno/rollover-analysis/{user_id}", params=params)
    resp.raise_for_status()
    return resp.json()
    
def fetch_prices_with_change(symbols: list[str]) -> dict:
    """Fetch live prices with % change for a list of symbols."""
    resp = _request("GET", f"{API_BASE}/prices/with-change", params={"symbols": symbols})
    resp.raise_for_status()
    return resp.json()  

def get_task_status(user_id: int, task_name: str = None) -> dict:
    """Poll whether a background task is running for this user."""
    try:
        params = {"task_name": task_name} if task_name else {}
        resp = _request("GET", f"{API_BASE}/task-status/{user_id}", params=params)
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return {"status": "idle"}
    
# Add at end of file:
def upload_holdings(file, user_id: int, broker: str) -> dict:
    """Upload broker holdings file for reconciliation."""
    files = {"file": (file.name, file.getvalue())}
    data = {"user_id": user_id, "broker": broker}
    resp = requests.post(
        f"{API_BASE}/holdings/reconcile/upload",
        files=files, data=data,
        headers={"Authorization": f"Bearer {st.session_state.get('token')}"},
    )
    resp.raise_for_status()
    return resp.json()

def apply_holdings_corrections(user_id: int, corrections: str) -> dict:
    """Apply user-confirmed corrections."""
    resp = requests.post(
        f"{API_BASE}/holdings/reconcile/apply",
        data={"user_id": user_id, "corrections": corrections},
        headers={"Authorization": f"Bearer {st.session_state.get('token')}"},
    )
    resp.raise_for_status()
    return resp.json()




def upload_holdings_reconcile(file, user_id: int, broker: str) -> dict:
    """Upload broker holdings file for reconciliation"""
    files = {"file": (file.name, file.getvalue())}
    data = {"user_id": user_id, "broker": broker}
    resp = requests.post(
        f"{API_BASE}/holdings/reconcile/upload",
        files=files, data=data,
        headers={"Authorization": f"Bearer {st.session_state.get('token')}"}
    )
    return resp.json()

def apply_holdings_corrections(user_id: int, corrections) -> dict:
    """Apply user-confirmed corrections"""
    import json
    corr_str = json.dumps(corrections) if isinstance(corrections, list) else corrections
    resp = requests.post(
        f"{API_BASE}/holdings/reconcile/apply",
        data={"user_id": user_id, "corrections": corr_str},
        headers={"Authorization": f"Bearer {st.session_state.get('token')}"}
    )
    return resp.json()


def get_5pct_raw_pool(user_id: int, symbols: str = "", lookbacks: dict = None) -> dict:
    import json
    params = {"symbols": symbols} if symbols else {}
    if lookbacks:
        params["lookbacks_json"] = json.dumps(lookbacks)
    resp = _request("GET", f"{API_BASE}/intraday/5pct/raw/{user_id}", params=params)
    resp.raise_for_status()
    return resp.json()

def score_5pct_pool(raw_edges: list, weights: dict, lookbacks: dict = None) -> dict:
    resp = _request("POST", f"{API_BASE}/intraday/5pct/score", json={"raw_edges": raw_edges, "weights": weights, "lookbacks": lookbacks or {}})
    resp.raise_for_status()
    return resp.json()

def get_engine_settings(user_id: int, engine: str = "intraday") -> dict:
    resp = _request("GET", f"{API_BASE}/settings/{engine}/{user_id}")
    resp.raise_for_status()
    return resp.json()

def save_engine_settings(user_id: int, engine: str, weights: dict, lookbacks: dict) -> dict:
    resp = _request("POST", f"{API_BASE}/settings/{engine}/{user_id}", json={"weights": weights, "lookbacks": lookbacks})
    resp.raise_for_status()
    return resp.json()

def get_5pct_settings(user_id: int) -> dict:
    return get_engine_settings(user_id, "intraday")

def save_5pct_settings(user_id: int, weights: dict, lookbacks: dict) -> dict:
    return save_engine_settings(user_id, "intraday", weights, lookbacks)

def get_intraday_5pct_history(symbol: str, days_back: int = 30) -> list[dict]:
    """
    Get the historical 5pct table data for a given symbol.
    """
    resp = _request("GET", f"{API_BASE}/intraday/5pct/history/{symbol}", params={"days_back": days_back})
    resp.raise_for_status()
    return resp.json()

def validate_dividends(user_id: int, fy_start: str, fy_end: str, tds_rate: float, tds_threshold: float, manual_mappings: dict, use_custom_dates: bool = False, bank_file=None, ais_file=None) -> dict:
    import json
    url = f"{API_BASE}/dividend-validation/reconcile"
    headers = {"Authorization": f"Bearer {st.session_state.get('token')}"} if st.session_state.get('token') else {}
    data = {
        "user_id": user_id,
        "fy_start": fy_start,
        "fy_end": fy_end,
        "tds_rate": tds_rate,
        "tds_threshold": tds_threshold,
        "use_custom_dates": str(use_custom_dates).lower(),
        "manual_mappings": json.dumps(manual_mappings)
    }
    files = {}
    if bank_file:
        files["bank_file"] = (bank_file.name, bank_file, "application/octet-stream")
    if ais_file:
        files["ais_file"] = (ais_file.name, ais_file, "application/octet-stream")
        
    resp = requests.post(url, data=data, files=files, headers=headers)
    if not resp.ok:
        try:
            err_msg = resp.json().get("detail", resp.text)
        except Exception:
            err_msg = resp.text
        raise Exception(err_msg)
    return resp.json()
# --- Screener Endpoints ---
def get_screener_data(signal_type: str = 'BUY') -> dict:
    try:
        resp = _request('GET', f'{API_BASE}/screener/{signal_type.lower()}')
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        return {'status': 'error', 'message': str(e)}



def get_ca_aware_lots(user_id: int) -> list[dict]:
    resp = _request('GET', f'{API_BASE}/holdings/ca-lots/{user_id}')
    resp.raise_for_status()
    return resp.json()

def auto_populate_master(user_id: int) -> dict:
    resp = _request("POST",f"{API_BASE}/stock-master/auto-populate/{user_id}")
    resp.raise_for_status()
    return resp.json()


def stream_5pct_pool(user_id: int, symbols: str = "", weights: dict = None, lookbacks: dict = None):
    import json
    params = {}
    if symbols: params["symbols"] = symbols
    if weights: params["weights_json"] = json.dumps(weights)
    if lookbacks: params["lookbacks_json"] = json.dumps(lookbacks)
        
    url = f"{API_BASE}/intraday/5pct/stream/{user_id}"
    headers = {"Authorization": f"Bearer {st.session_state.get('token')}"} if st.session_state.get('token') else {}
    
    with requests.get(url, params=params, headers=headers, stream=True) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if line:
                decoded = line.decode('utf-8')
                if decoded.startswith("data: "):
                    yield json.loads(decoded[6:])
                else:
                    yield json.loads(decoded)

def stream_covered_calls(user_id: int, weights: dict = None, lookbacks: dict = None):
    import json
    params = {}
    if weights: params["weights_json"] = json.dumps(weights)
    if lookbacks: params["lookbacks_json"] = json.dumps(lookbacks)
        
    url = f"{API_BASE}/ce_pe/stream/covered_calls/{user_id}"
    headers = {"Authorization": f"Bearer {st.session_state.get('token')}"} if st.session_state.get('token') else {}
    
    with requests.get(url, params=params, headers=headers, stream=True) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if line:
                decoded = line.decode('utf-8')
                yield json.loads(decoded)

def stream_new_positions(user_id: int, weights: dict = None, lookbacks: dict = None):
    import json
    params = {}
    if weights: params["weights_json"] = json.dumps(weights)
    if lookbacks: params["lookbacks_json"] = json.dumps(lookbacks)
        
    url = f"{API_BASE}/ce_pe/stream/new_positions/{user_id}"
    headers = {"Authorization": f"Bearer {st.session_state.get('token')}"} if st.session_state.get('token') else {}
    
    with requests.get(url, params=params, headers=headers, stream=True) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if line:
                decoded = line.decode('utf-8')
                yield json.loads(decoded)

def stream_loss_recovery(user_id: int, weights: dict = None, lookbacks: dict = None):
    import json
    import requests
    params = {}
    if weights: params["weights_json"] = json.dumps(weights)
    if lookbacks: params["lookbacks_json"] = json.dumps(lookbacks)

    url = f"{API_BASE}/loss_recovery/stream/{user_id}"
    headers = {"Authorization": f"Bearer {st.session_state.get('token')}"} if st.session_state.get("token") else {}

    with requests.get(url, params=params, headers=headers, stream=True) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if line:
                decoded = line.decode("utf-8")
                yield json.loads(decoded)

def get_fno_info(symbol: str) -> dict:
    try:
        resp = _request("GET", f"{API_BASE}/stock-master/fno-info/{symbol}")
        if resp.status_code == 200:
            return resp.json()
    except Exception:
        pass
    return {"fno_available": False, "lot_size": 0}

def get_fno_info_batch(symbols: list[str]) -> dict:
    if not symbols:
        return {}
    try:
        resp = _request("GET", f"{API_BASE}/stock-master/fno-info-batch", params={"symbols": ",".join(symbols)})
        if resp.status_code == 200:
            return resp.json()
    except Exception:
        pass
    return {}

def get_merged_fno_transactions(user_ids: list) -> list:
    resp = _request("GET", f"{API_BASE}/merged/fno_transactions", params={"user_ids": user_ids})
    resp.raise_for_status()
    return resp.json()


# ─── Recommendation Tracking ──────────────────────────────────────────────────

def get_tracking(user_id: int, status: str = "ALL") -> list:
    """Fetch tracking rows. status: OPEN | CLOSED | EXPIRED | MOVED_TO_TXN | ALL"""
    resp = _request("GET", f"{API_BASE}/tracking/{user_id}", params={"status": status})
    resp.raise_for_status()
    return resp.json().get("data", [])


def add_tracking(payload: dict) -> dict:
    """Add a new tracking entry."""
    resp = _request("POST", f"{API_BASE}/tracking/add", json=payload)
    resp.raise_for_status()
    return resp.json()


def close_tracking(tracking_id: int, close_price: float, close_date: str = None, notes: str = None) -> dict:
    """Close a tracked trade."""
    body = {"close_price": close_price}
    if close_date:
        body["close_date"] = close_date
    if notes:
        body["notes"] = notes
    resp = _request("PATCH", f"{API_BASE}/tracking/{tracking_id}/close", json=body)
    resp.raise_for_status()
    return resp.json()


def tracking_to_transaction(tracking_id: int, close_price: float, close_date: str = None, broker: str = "Manual") -> dict:
    """Move a tracked trade to the transaction table."""
    body = {"close_price": close_price, "broker": broker or "Manual"}
    if close_date:
        body["close_date"] = close_date
    resp = _request("PATCH", f"{API_BASE}/tracking/{tracking_id}/to-transaction", json=body)
    resp.raise_for_status()
    return resp.json()


def delete_tracking(tracking_id: int) -> dict:
    """Hard-delete a tracking row."""
    resp = _request("DELETE", f"{API_BASE}/tracking/{tracking_id}")
    resp.raise_for_status()
    return resp.json()


def auto_expire_tracking(user_id: int) -> dict:
    """Auto-expire F&O rows past their expiry date."""
    try:
        resp = _request("POST", f"{API_BASE}/tracking/auto-expire/{user_id}")
        if resp.ok:
            return resp.json()
    except Exception:
        pass
    return {"status": "success", "expired": 0}


def trigger_exit_monitor() -> dict:
    """Trigger the auto-exit rules monitor (profit target, stop-loss, expiry, confidence cutoff)."""
    try:
        resp = _request("POST", f"{API_BASE}/tracking/trigger-exit-monitor")
        if resp.ok:
            return resp.json()
    except Exception:
        pass
    return {"status": "success", "closed": 0, "expired": 0}


def trigger_db_sweep() -> dict:
    """
    Trigger the 24x7 DB-only exit sweep (no live prices needed).
    Expires past-dated F&O and closes by stored P&L / stored confidence.
    Safe to call on page load any time of day.
    """
    try:
        resp = _request("POST", f"{API_BASE}/tracking/trigger-db-sweep", timeout=8)
        if resp.ok:
            return resp.json()
    except Exception:
        pass
    return {"status": "success", "closed": 0, "expired": 0, "swept": 0}


def get_live_confidence(items: list) -> dict:
    """
    Fetch LIVE recalculated confidence for a list of tracked trades.

    Each item should be: {"id": int, "symbol": str, "source_strategy": str, "user_id": int}
    Returns: {str(trade_id): float_confidence_pct}
    e.g. {"42": 48.5, "17": 72.0}

    Uses a longer timeout since signal engines fetch live market data.
    """
    try:
        resp = _request("POST", f"{API_BASE}/tracking/live-confidence",
                        json={"items": items}, timeout=90)
        if resp.ok:
            return resp.json().get("confidence", {})
        else:
            print(f"[LiveConfidence] API error {resp.status_code}: {resp.text[:200]}")
    except Exception as e:
        print(f"[LiveConfidence] Failed: {e}")
    return {}


def get_historical_confidence(items: list, as_of_date: str) -> dict:
    """Fetch historical recalculated confidence for a list of tracked trades on a past date."""
    try:
        resp = _request("POST", f"{API_BASE}/tracking/historical-confidence",
                        json={"items": items, "as_of_date": as_of_date}, timeout=15)
        if resp.ok:
            return resp.json().get("confidence", {})
        else:
            print(f"[HistoricalConfidence] API error {resp.status_code}: {resp.text[:200]}")
    except Exception as e:
        print(f"[HistoricalConfidence] Failed: {e}")
    return {}


def get_tracking_summary(user_id: int) -> list:
    """Get win-rate and P&L summary grouped by strategy."""
    resp = _request("GET", f"{API_BASE}/tracking/{user_id}/summary")
    resp.raise_for_status()
    return resp.json().get("data", [])


def get_tracking_live_prices(items: list, as_of_date: str = None) -> dict:
    """Fetch live or historical prices for tracked items (EQ and F&O)."""
    try:
        resp = _request("POST", f"{API_BASE}/tracking/live-prices", json={
            "items": items,
            "as_of_date": as_of_date
        }, timeout=45)
        if resp.ok:
            return resp.json().get("prices", {})
        else:
            print(f"[Tracking Live Prices] API error {resp.status_code}: {resp.text[:200]}")
    except Exception as e:
        print(f"[Tracking Live Prices] Failed to fetch prices: {e}")
    return {}



def get_tracking_settings(user_id: int) -> dict:
    """Fetch per-user auto-exit rules and thresholds."""
    try:
        resp = _request("GET", f"{API_BASE}/tracking/settings/{user_id}")
        if resp.ok:
            return resp.json().get("data", {})
    except Exception:
        pass
    return {
        "user_id": user_id,
        "fno_target_profit": 10000.0,
        "fno_stop_loss": -5000.0,
        "equity_target_roi": 10.0,
        "equity_stop_loss_roi": -5.0,
    }


def save_tracking_settings(user_id: int, payload: dict) -> dict:
    """Save per-user auto-exit rules and thresholds."""
    resp = _request("POST", f"{API_BASE}/tracking/settings/{user_id}", json=payload)
    resp.raise_for_status()
    return resp.json()


def get_tracking_scan_status() -> dict:
    """Fetch last scheduled background scan time and status."""
    try:
        resp = _request("GET", f"{API_BASE}/tracking/scan-status", timeout=5)
        if resp.ok:
            return resp.json()
    except Exception:
        pass
    return {}



def auto_sync_tracking(user_id: int, items: list, source_strategy: str) -> dict:
    """Auto-sync recommendations from UI page view to tracking table (skipping duplicates)."""
    try:
        resp = _request("POST", f"{API_BASE}/tracking/auto-sync/{user_id}", json={
            "items": items,
            "source_strategy": source_strategy,
            "tracking_mode": "AUTO"
        }, timeout=8)
        if resp.ok:
            return resp.json()
    except Exception:
        pass
    return {"status": "skipped", "added": 0, "skipped": 0}


def get_adverse_fno_holdings(user_id: int, fy: str | None = None) -> dict:
    """Fetch equity holdings and cash transactions originating from adverse derivative positions."""
    params = {}
    if fy and fy != "All FYs":
        params["fy"] = fy
    resp = _request("GET", f"{API_BASE}/fno/adverse-holdings/{user_id}", params=params)
    resp.raise_for_status()
    return resp.json()


def get_unresolved_adverse_positions(user_id: int) -> list[dict]:
    """Fetch unresolved adverse F&O positions missing physical delivery transactions."""
    try:
        resp = _request("GET", f"{API_BASE}/fno/adverse-unresolved/{user_id}")
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return []


def resolve_adverse_position(payload: dict) -> dict:
    """Record physical delivery trade for an adverse derivative position."""
    resp = _request("POST", f"{API_BASE}/fno/adverse-resolve", json=payload)
    resp.raise_for_status()
    return resp.json()


def get_wishlist_analysis(user_id: int, current_weights: dict = None, current_lookbacks: dict = None) -> list:
    """Fetch parallel multithreaded wishlist analysis with 0-100% weighted scores."""
    import json
    params = {
        "weights_json": json.dumps(current_weights or {}),
        "lookbacks_json": json.dumps(current_lookbacks or {})
    }
    resp = _request("GET", f"{API_BASE}/wishlist/{user_id}/analysis", params=params, timeout=60)
    resp.raise_for_status()
    return resp.json()



def upload_and_reconcile_broker_pl(
    user_id: int,
    file_bytes: bytes,
    filename: str,
    broker: str = "5paisa",
    segment: str = "ALL",
    manual_mappings: dict = None,
    period_from: str = "",
    period_to: str = "",
) -> dict:
    """Uploads broker P&L report (Excel) and returns 3-way reconciliation audit."""
    import json
    files = {
        "file": (filename, file_bytes, "application/vnd.ms-excel")
    }
    data = {
        "user_id": user_id,
        "broker": broker,
        "segment": segment,
        "manual_mappings": json.dumps(manual_mappings or {}),
        "period_from": period_from or "",
        "period_to": period_to or "",
    }
    return _post("/reconciliation/broker-pl-reconcile", files=files, data=data, timeout=60)


def save_recon_symbol_mappings(
    user_id: int,
    broker: str,
    mappings: dict,
    apply_globally: bool = False,
    broker_isins: dict | None = None,
) -> dict:
    """Saves verified broker scrip to system stock mappings."""
    import json
    return _post("/reconciliation/save-symbol-mapping", data={
        "user_id": user_id,
        "broker": broker,
        "mappings": json.dumps(mappings or {}),
        "broker_isins": json.dumps(broker_isins or {}),
        "apply_globally": str(apply_globally).lower(),
    })


def apply_pl_corrections(user_id: int, broker: str, corrections: list) -> dict:
    """Applies user-confirmed 1-click P&L corrections and rebuilds FIFO P&L."""
    import json
    return _post("/reconciliation/apply-corrections", data={
        "user_id": user_id,
        "broker": broker,
        "corrections": json.dumps(corrections or []),
    }, timeout=90)


def resolve_proven_recon_causes(
    user_id: int,
    broker: str,
    file_hash: str = "",
    from_date: str = "",
    to_date: str = "",
) -> dict:
    """One-click resolver for all proven causes backed by broker_pnl_lots / corporate actions."""
    return _post("/reconciliation/resolve-proven", data={
        "user_id": user_id,
        "broker": broker,
        "file_hash": file_hash or "",
        "from_date": from_date or "",
        "to_date": to_date or "",
    }, timeout=90)


def undo_recon_batch(user_id: int, batch_id: str = "") -> dict:
    """Reverts the latest (or specified) Step 3 reconciliation batch."""
    return _post("/reconciliation/undo-batch", data={
        "user_id": user_id,
        "batch_id": batch_id or "",
    }, timeout=90)


def save_recon_acceptances(user_id: int, broker: str, period_from: str, period_to: str, items: list) -> dict:
    """Accept/revoke explained reconciliation rows (no data change)."""
    import json
    return _post("/reconciliation/accept-rows", data={
        "user_id": user_id,
        "broker": broker,
        "period_from": period_from or "",
        "period_to": period_to or "",
        "items": json.dumps(items or []),
    })


def resolve_corp_action(
    user_id: int,
    ca_id: int,
    target_symbol: str,
    target_isin: str,
    cost_split_pct: float = 0.0,
    apply_to_all_users: bool = True,
) -> dict:
    """Configures target_symbol, target_isin, and cost_split_pct for a merger or demerger."""
    resp = _request("PUT", f"{API_BASE}/corp-actions/resolve/{user_id}/{ca_id}", json={
        "target_symbol": target_symbol,
        "target_isin": target_isin,
        "cost_split_pct": cost_split_pct,
        "apply_to_all_users": apply_to_all_users,
    })
    resp.raise_for_status()
    return resp.json()


def get_current_ipos(refresh: bool = False) -> list[dict]:
    """Fetch live current and upcoming IPO issues."""
    try:
        resp = _request("GET", f"{API_BASE}/ipo/current", params={"refresh": refresh}, timeout=15)
        if resp.status_code == 200:
            return resp.json().get("ipos", [])
    except Exception as e:
        print(f"Error fetching current ipos: {e}")
    return []


def get_ipo_detail(symbol: str) -> dict:
    """Fetch detailed bid breakdown for an IPO symbol."""
    try:
        resp = _request("GET", f"{API_BASE}/ipo/detail/{symbol}", timeout=15)
        if resp.status_code == 200:
            return resp.json().get("data", {})
    except Exception as e:
        print(f"Error fetching ipo detail for {symbol}: {e}")
    return {}


def get_past_ipos(query: str = "", limit: int = 50) -> list[dict]:
    """Fetch stored historical and recently listed IPOs."""
    try:
        resp = _request("GET", f"{API_BASE}/ipo/list", params={"q": query, "limit": limit}, timeout=15)
        if resp.status_code == 200:
            return resp.json().get("ipos", [])
    except Exception as e:
        print(f"Error fetching past ipos: {e}")
    return []









def get_fno_position_matrix(user_id: int, fy_label: str = None) -> dict:
    """Fetch F&O 12-month position tracking matrix for an FY."""
    params = {}
    if fy_label:
        params["fy_label"] = fy_label
    resp = _request("GET", f"{API_BASE}/fno/position-matrix/{user_id}", params=params, timeout=30)
    resp.raise_for_status()
    return resp.json()
