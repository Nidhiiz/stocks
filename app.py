import sys
import os
import threading
import concurrent.futures
from holdings_reconciliation_ui import (
    render_holdings_upload_section,
    render_reconciliation_results
)
# Add the backend folder to Python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
import math  
import re
import streamlit as st
from datetime import date
import requests
from tax_harvest_ui import render_harvest_ui
import backend.services.market_status as market_status
from ce_pe_ui import render_ce_pe_tab
from ledger_ui import render_ledger_tab
import ui_utils
import importlib
try:
    importlib.reload(ui_utils)
except Exception:
    pass
from ui_utils import _lazy, fmt_qty, fmt_inr, live_refresh_interval
from group_ui import render_group_sidebar, render_group_main
import api_client
try:
    importlib.reload(api_client)
except Exception:
    pass
from api_client import (
    list_users, create_user, upload_equity, get_holdings,
    get_transactions, update_transactions, get_pnl, get_intraday,
    upload_fno, get_fno_positions, get_fno_pnl, auto_populate_master,
    get_stock_master_grid, get_unmatched_symbols, link_symbol,
    run_harvest, upload_ledger, get_ledger, seed_corp_actions, get_corp_actions, get_upcoming_corporate_actions, get_corp_actions_fy, add_manual_corp_action, update_corp_action_price,
    resolve_corp_action,
    sync_nse_corp_actions, add_manual_equity, add_manual_fno, delete_manual_equity, delete_manual_fno,
    get_ipos, add_manual_ipo, sync_ipos,
    delete_user,
    fetch_prices, rename_stock,
    get_fno_transactions, update_fno_transactions,
    get_processed_files, download_file_content, get_fy_holdings, get_holding_lots, get_ca_aware_lots,
    get_user_stats, create_portfolio_user, get_ce_pe_screener_data, get_scrip_master_stats, upload_scrip_master,
    refresh_fno_from_scrip_master, download_scrip_master, get_advanced_screener_data,
    get_covered_call_analysis, get_master_reference_positions, get_wishlist, add_to_wishlist, remove_from_wishlist, sync_wishlist, clear_wishlist_auto,
    clear_wishlist_all, get_pending_adjustments_stored,
    detect_pending_adjustments, fetch_prices_with_change,
    apply_fno_adjustment,
    skip_fno_adjustment, upload_holdings_reconcile, apply_holdings_corrections,
    get_adjustment_history, get_impact_quick_batch, get_adverse_fno_holdings,
    get_unresolved_adverse_positions, resolve_adverse_position,
    get_fno_rollover_analysis,
)
import importlib
if 'backend.services.engine' in sys.modules:
    importlib.reload(sys.modules['backend.services.engine'])
from backend.services.engine import (
    get_fy_list, 
    get_fy_realized_pnl, 
    get_fy_realized_pnl_summary,
    get_realized_pnl_by_date,
    get_realized_pnl_summary_by_date,
    get_fy_intraday,
    get_fy_intraday_summary,
    get_fy_transactions,
    get_fy_transactions_summary,
    get_fy_summary
)
from be_graph_utils import extract_legs_from_op_df, build_be_figure
import pandas as pd
from intraday_5pct_ui import render_5pct_dashboard_tab 

API_BASE = os.getenv("API_BASE", "http://127.0.0.1:8001/api/v1")

import math

def _ok(v):
    try:
        if v is None:
            return False
        if isinstance(v, float) and math.isnan(v):
            return False
        s = str(v).strip().lower()
        if s in ("nan", "none", "null", ""):
            return False
        return True
    except Exception:
        return False


def clear_user_data_cache(uid: int):
    """
    Clears all session state cache keys that are derived from transaction data
    (holdings, P&L, stats, grid data, etc.) for a specific user.
    """
    uid_str = str(uid)
    keys_to_pop = []
    
    for k in st.session_state.keys():
        if f"_{uid_str}" in k or k.endswith(f"_{uid_str}"):
            if any(x in k for x in [
                "stats_", "pfiles_", "holdings_", "ca_aware_", "unresolved_",
                "resolved_mappings_", "stale_fno_", "adj_hist_", "pending_adj_stored_",
                "corp_actions_fy_"
            ]):
                keys_to_pop.append(k)
        if any(x in k for x in ["txn_data_fy_", "pnl_data_fy_", "intraday_data_fy_"]):
            keys_to_pop.append(k)
            
    generic_keys = [
        "sm_grid_data", "fno_pos_data", "fno_pos_last_loaded", 
        "txn_data", "fno_txn_data", "_unreal_rows", "_total_unrealized", 
        "_unreal_last_fetch", "fno_pnl_data", "cc_analysis_data", 
        "be_positions", "_harvest_price_map"
    ]
    
    for k in generic_keys:
        if k in st.session_state:
            keys_to_pop.append(k)
            
    for k in set(keys_to_pop):
        st.session_state.pop(k, None)

def _guarded_button(label: str, user_id: int, task_name: str, key: str, help_text: str = "", **kwargs):
    """
    Shows a button, but first checks if this task is already running for
    the user. If so, shows a spinner-style badge instead of the button
    and returns False so the caller doesn't fire a duplicate request.
    """
    status = api_client.get_task_status(user_id, task_name)
    if status.get("status") == "running":
        st.info(f"⏳ {status.get('message', 'Processing in background…')}")
        st.caption("This button is disabled until the current job finishes. Refresh to check progress.")
        return False
    if status.get("status") == "error":
        st.error(f"⚠️ Last run failed: {status.get('error', 'unknown error')}")
    return st.button(label, key=key, help=help_text, **kwargs)

def _fno_unrealized_total():
    """
    Sums live_pnl across all cached F&O open positions.
    Returns (total, any_data_loaded).
    Uses st.session_state['fno_pos_data'] — already populated by the
    background preload worker, so this costs ZERO extra API calls.
    """
    data = st.session_state.get("fno_pos_data") or []
    total = 0.0
    has_live = False
    for p in data:
        v = p.get("live_pnl")
        if v is not None:
            try:
                total += float(v)
                has_live = True
            except (TypeError, ValueError):
                pass
    return total, has_live

# ─────────────────────────────────────────────────────────────────────────────
# Auth pages
# ─────────────────────────────────────────────────────────────────────────────

def login_page():
    st.title("📈 Portfolio Tracker Login")
    email = st.text_input("Email")
    password = st.text_input("Password", type="password")
    if st.button("Login"):
        clean_email = email.strip().lower()
        try:
            resp = requests.post(f"{API_BASE}/auth/login",
                                 json={"email": clean_email, "password": password})
            if resp.status_code != 200:
                try:
                    err_detail = resp.json().get("detail", "Invalid email or password")
                except Exception:
                    err_detail = "Invalid email or password"
                st.error(f"Login failed: {err_detail}")
                return
            data = resp.json()
            st.session_state.token = data["access_token"]
            st.session_state.display_name = data.get("display_name", clean_email)
            st.rerun()
        except KeyError:
            st.error("Login succeeded but token missing.")
        except requests.exceptions.ConnectionError:
            st.error("Cannot connect to the backend server. Please make sure the database and backend are running.")
        except Exception as e:
            st.error(f"Login failed: {e}")

    if st.button("Forgot Password?"):
        st.session_state.show_forgot = True
        st.rerun()


def signup_page():
    st.title("Create Account")
    email = st.text_input("Email")
    password = st.text_input("Password", type="password")
    confirm = st.text_input("Confirm Password", type="password")
    display_name = st.text_input("Display Name (optional)")
    if st.button("Sign Up"):
        if password != confirm:
            st.error("Passwords do not match")
        else:
            clean_email = email.strip().lower()
            try:
                resp = requests.post(f"{API_BASE}/auth/signup",
                                     json={"email": clean_email, "password": password,
                                           "display_name": display_name.strip()})
                if resp.status_code != 200:
                    try:
                        err_detail = resp.json().get("detail", "Signup failed. Email may already be in use.")
                    except Exception:
                        err_detail = "Signup failed. Email may already be in use."
                    st.error(err_detail)
                    return
                st.success("Account created! You can now log in.")
                st.session_state.show_signup = False
                st.rerun()
            except requests.exceptions.ConnectionError:
                st.error("Cannot connect to the backend server. Please make sure the database and backend are running.")
            except Exception as e:
                st.error(f"Signup failed: {e}")


def forgot_page():
    st.title("Forgot Password")
    email = st.text_input("Enter your registered email")
    if st.button("Send Reset Link"):
        clean_email = email.strip().lower()
        if not clean_email:
            st.warning("Please enter your registered email.")
            return
        try:
            resp = requests.post(f"{API_BASE}/auth/forgot-password",
                                 json={"email": clean_email})
            resp.raise_for_status()
            st.success("If the email is registered, a reset link has been sent.")
        except requests.exceptions.ConnectionError:
            st.error("Cannot connect to the backend server. Please make sure the database and backend are running.")
        except Exception:
            st.error("Something went wrong.")


def reset_page(token: str):
    st.title("Reset Password")
    clean_token = str(token).strip()

    # Pre-check token validity so the user doesn't waste time typing if link expired/used
    try:
        chk = requests.get(f"{API_BASE}/auth/check-reset-token", params={"token": clean_token}, timeout=5)
        if chk.status_code != 200:
            err_detail = chk.json().get("detail", "This reset link is invalid or has expired.")
            st.error(f"⚠️ {err_detail}")
            st.info("Password reset links are valid for 60 minutes and can only be used once.")
            if st.button("Request a New Reset Link"):
                st.query_params.clear()
                st.session_state["auth_choice"] = "Forgot Password"
                st.rerun()
            return
    except Exception:
        # Best-effort check; if timeout, proceed to let user submit form
        pass

    new_password = st.text_input("New Password", type="password")
    confirm = st.text_input("Confirm Password", type="password")
    if st.button("Reset Password"):
        if not new_password:
            st.error("Please enter a new password.")
        elif new_password != confirm:
            st.error("Passwords do not match.")
        elif len(new_password) < 6:
            st.error("Password must be at least 6 characters.")
        else:
            try:
                resp = requests.post(
                    f"{API_BASE}/auth/reset-password",
                    json={"token": clean_token, "new_password": new_password},
                    timeout=10,
                )
                if resp.status_code == 200:
                    st.success("✅ Password reset successfully! You can log in now.")
                    st.query_params.clear()
                    if st.button("Proceed to Login"):
                        st.session_state.pop("token", None)
                        st.session_state["auth_choice"] = "Login"
                        st.rerun()
                else:
                    detail = resp.json().get("detail", "Reset link expired or invalid.")
                    st.error(f"❌ {detail}")
            except Exception as e:
                st.error(f"❌ Could not reach the server: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

reset_token = st.query_params.get("reset_token", None)
if reset_token:
    reset_page(reset_token)
else:
    if "token" not in st.session_state:
        if "show_signup" in st.session_state and st.session_state.show_signup:
            signup_page()
        elif "show_forgot" in st.session_state and st.session_state.show_forgot:
            forgot_page()
        else:
            choice = st.radio("", ["Login", "Sign Up", "Forgot Password"], horizontal=True)
            if choice == "Login":
                login_page()
            elif choice == "Sign Up":
                signup_page()
            else:
                forgot_page()
    else:
        # ── Set API token for all subsequent calls ─────────────────────────────
        import api_client
        import importlib
        importlib.reload(api_client)

        # ── Fetch current account_id (cached for session) ─────────────────────
        if "current_account_id" not in st.session_state:
            try:
                me_resp = requests.get(
                    f"{API_BASE}/auth/me",
                    headers={"Authorization": f"Bearer {st.session_state.token}"}
                )
                st.session_state.current_account_id = me_resp.json().get("id") if me_resp.status_code == 200 else None
            except Exception:
                st.session_state.current_account_id = None

        st.set_page_config(page_title="Portfolio Tracker v2", layout="wide")
        
        # ─────────────────────────────────────────────────────────────────────
        # Sidebar
        # ─────────────────────────────────────────────────────────────────────
        # ── Market status indicator ──────────────────────────────────────────────
        st.sidebar.markdown("---")
        st.sidebar.markdown(market_status.get_market_status_badge(), help="Market status based on NSE holiday list and trading hours (9:15 AM - 3:30 PM IST)")
        st.sidebar.markdown("---")
        st.sidebar.title("📈 Portfolio v2")
        selected_group = None
        selected_group_name = None
        mode = st.sidebar.radio("Mode", ["👤 Single User", "👥 Group"], horizontal=True)

        if mode == "👤 Single User":
            with st.sidebar.expander("➕ New User"):
                username = st.text_input("Username", help="Enter a unique name for this portfolio user")
                broker = st.selectbox("Broker", ["5paisa", "IIFL", "Zerodha", "Multiple"], help="Choose the broker where you trade")
                if st.button("Create", key="create_user", help="Create a new portfolio user"):
                    if username.strip():
                        try:
                            user = create_portfolio_user(username.strip(), broker)
                            st.success(f"User '{user['username']}' created")
                            st.rerun()
                        except Exception as e:
                            st.error(f"Error: {e}")
            
            users = []
            try:
                users = list_users()
            except Exception:
                st.sidebar.warning("Could not load users – is the API running?")
            
            selected_user = None
            if users:
                user_names = [u["username"] for u in users]
                chosen = st.sidebar.selectbox("Select user", user_names, help="Choose a user to view their portfolio data")
                selected_user = next((u for u in users if u["username"] == chosen), None)
                
                if selected_user:
                    with st.sidebar.expander("🗑️ Delete User"):
                        st.warning("Type the username to confirm deletion")
                        confirm_text = st.text_input("Confirm username", key="del_confirm")
                        if _guarded_button("Delete User", selected_user["id"], "delete_user", key="del_btn"):
                            if confirm_text == selected_user["username"]:
                                try:
                                    _del_uid = selected_user["id"]
                                    delete_user(_del_uid)
                                    clear_user_data_cache(_del_uid)
                                    for _k in [
                                        f"last_reconciliation_diff_{_del_uid}",
                                        f"holdings_reconciliation_active_{_del_uid}",
                                        f"holdings_broker_detected_{_del_uid}",
                                        f"corrections_extra_{_del_uid}",
                                        f"corrections_missing_{_del_uid}",
                                        f"corrections_qty_diff_{_del_uid}",
                                        f"recon_3way_data_{_del_uid}",
                                        f"last_recon_file_{_del_uid}",
                                        f"recon_user_overrides_{_del_uid}",
                                        f"recon_just_applied_{_del_uid}",
                                        "active_user_id",
                                    ]:
                                        st.session_state.pop(_k, None)
                                    st.sidebar.success("User deleted")
                                    st.rerun()
                                except Exception as e:
                                    st.sidebar.error(str(e))
                            else:
                                st.sidebar.error("Username does not match")
            else:
                st.sidebar.info("👤 **No users yet. Create your first user above.**")
            
            group_mode = False

        else:  # Group mode
            group_mode = True
            selected_user = None
            selected_group, selected_group_name = render_group_sidebar()

        # ── Settings ──────────────────────────────────────────────────────────
        with st.sidebar:
            with st.expander("⚙️ Settings"):
                st.write(f"Logged in as: {st.session_state.display_name}")
                new_name = st.text_input("Display Name", value=st.session_state.display_name)
                if st.button("Update Name"):
                    resp = requests.put(f"{API_BASE}/auth/profile",
                                        json={"display_name": new_name},
                                        headers={"Authorization": f"Bearer {st.session_state.token}"})
                    if resp.status_code == 200:
                        st.session_state.display_name = new_name
                        st.success("Name updated")
                    else:
                        st.error("Failed to update name")

                if st.button("Change Password"):
                    st.session_state.show_change_pwd = True

                if st.button("Sign Out"):
                    del st.session_state.token
                    st.rerun()

            if st.session_state.get("show_change_pwd"):
                with st.form("change_pwd_form"):
                    st.write("Change Password")
                    old_pwd = st.text_input("Old Password", type="password")
                    new_pwd = st.text_input("New Password", type="password")
                    confirm = st.text_input("Confirm New Password", type="password")
                    submitted = st.form_submit_button("Update Password")
                    if submitted:
                        if new_pwd != confirm:
                            st.error("Passwords don't match")
                        else:
                            resp = requests.put(
                                f"{API_BASE}/auth/change-password",
                                json={"old_password": old_pwd, "new_password": new_pwd},
                                headers={"Authorization": f"Bearer {st.session_state.token}"}
                            )
                            if resp.status_code == 200:
                                st.success("Password changed")
                                st.session_state.show_change_pwd = False
                                st.rerun()
                            else:
                                st.error("Old password is incorrect")
                if st.button("Cancel"):
                    st.session_state.show_change_pwd = False
                    st.rerun()
        
        # ── External links ──────────────────────────────────────────────────────────────
        st.sidebar.markdown("---")
        st.sidebar.markdown("### 🔗 External Tools")
        if st.sidebar.link_button(
            "📊 Stock Analyzer",
            "http://139.59.74.2:8080",
            help="Open Stock Analyzer website in new tab",
            width="stretch",
        ):
            pass  # link_button opens the URL automatically in a new tab

        if st.sidebar.link_button(
            "📰 Stock Pulse",
            "http://159.89.225.5:8010",
            help="Open Stock Pulse website in new tab",
            width="stretch",
        ):
            pass

        if st.sidebar.link_button(
            "🔍 Stock 360",
            "/Stock_Analysis",
            help="Mega Dashboard for Spot Price, Historical M.M.M and Seasonality",
            width="stretch",
        ):
            pass

        if not group_mode and selected_user:
            if st.sidebar.link_button(
                "🏦 Check Dividend",
                f"/Dividend_Check?user_id={selected_user['id']}",
                help="Validate Bank and AIS Dividends",
                width="stretch",
            ):
                pass
            if st.sidebar.link_button(
                "💡 Recommendations",
                f"/Recommendations?user_id={selected_user['id']}",
                help="View tailored recommendations, covered calls, and wishlists",
                width="stretch",
            ):
                pass
        # ─────────────────────────────────────────────────────────────────────
        # Main Area
        # ─────────────────────────────────────────────────────────────────────
        if group_mode:
            render_group_main(selected_group_name)
        
        else:
            # ─────────────────────────────────────────────────────────────────
            # Single user mode
            # ─────────────────────────────────────────────────────────────────
            if selected_user:
                h_col1, h_col2, h_col3 = st.columns([2.8, 1.6, 1.6], vertical_alignment="center")
                with h_col1:
                    st.success(f"Active user: **{selected_user['username']}** (ID {selected_user['id']})")
                with h_col2:
                    from tax_calendar_utils import render_advance_tax_badge
                    render_advance_tax_badge(popover_key=f"adv_tax_{selected_user['id']}")
                with h_col3:
                    import system_sync_ui
                    if not hasattr(system_sync_ui, "render_sync_progress_banner"):
                        import importlib
                        importlib.reload(system_sync_ui)
                    system_sync_ui.render_header_sync_alert(popover_key=f"sync_alert_{selected_user['id']}")

                system_sync_ui.render_sync_progress_banner()

                # ── Invalidate caches when user changes ──────────────────────────────────
                if "active_user_id" not in st.session_state:
                    st.session_state.active_user_id = None

                user_changed = selected_user["id"] != st.session_state.active_user_id

                if user_changed:
                    uid = selected_user["id"]
                    for key in [
                        "sm_grid_data", "txn_data", "fno_txn_data", "pnl_data", "intraday_data",
                        "fno_pos_data", "fno_pnl_data", "su_th_result", "be_positions", "ledger_entries",
                        "cc_analysis_data", "master_ref_data", "_preload_done",
                        f"stats_{uid}", f"holdings_{uid}", f"unresolved_{uid}", f"corp_actions_{uid}",
                        f"pfiles_{uid}", f"ca_aware_{uid}",
                    ]:
                        st.session_state.pop(key, None)
                    st.session_state.active_user_id = uid

                _uid = selected_user["id"]

                # ── Background preload: kick off heavy tabs in parallel threads ──────────
                # Runs once per user selection; results land in session_state for instant
                # tab switching.  Uses daemon threads so they don't block Streamlit reruns.
                if not st.session_state.get("_preload_done"):
                    import threading
                    from concurrent.futures import ThreadPoolExecutor

                    def _preload_worker(uid: int):
                        """Fetch holdings grid, stats, CA holdings, F&O positions, and transactions concurrently in background."""
                        import requests as _req
                        token = st.session_state.get('token', '')
                        headers = {"Authorization": f"Bearer {token}"} if token else {}

                        def _load_stats():
                            try:
                                key = f"stats_{uid}"
                                if key not in st.session_state or st.session_state.get(key) is None:
                                    st.session_state[key] = get_user_stats(uid)
                            except Exception:
                                pass

                        def _load_grid():
                            try:
                                if "sm_grid_data" not in st.session_state or st.session_state.get("sm_grid_data") is None:
                                    st.session_state["sm_grid_data"] = get_stock_master_grid(uid)
                            except Exception:
                                pass

                        def _load_holdings():
                            try:
                                h_key = f"holdings_{uid}"
                                if h_key not in st.session_state or st.session_state.get(h_key) is None:
                                    st.session_state[h_key] = get_holdings(uid)
                            except Exception:
                                pass

                        def _load_ca_aware():
                            try:
                                ca_key = f"ca_aware_{uid}"
                                if ca_key not in st.session_state or st.session_state.get(ca_key) is None:
                                    resp = _req.get(f"{API_BASE}/holdings/ca-aware/{uid}", headers=headers, timeout=15)
                                    if resp.status_code == 200:
                                        st.session_state[ca_key] = resp.json()
                            except Exception:
                                pass

                        def _load_fno():
                            try:
                                if "fno_pos_data" not in st.session_state or st.session_state.get("fno_pos_data") is None:
                                    resp = _req.get(f"{API_BASE}/fno/positions/{uid}", headers=headers, timeout=15)
                                    if resp.status_code == 200:
                                        st.session_state["fno_pos_data"] = resp.json()
                            except Exception:
                                pass

                        def _load_txns():
                            try:
                                if "txn_data" not in st.session_state or st.session_state.get("txn_data") is None:
                                    st.session_state["txn_data"] = get_transactions(uid)
                            except Exception:
                                pass

                        with ThreadPoolExecutor(max_workers=6) as executor:
                            for task in [_load_stats, _load_grid, _load_holdings, _load_ca_aware, _load_fno, _load_txns]:
                                executor.submit(task)

                    try:
                        from streamlit.runtime.scriptrunner import add_script_run_ctx
                    except ImportError:
                        from streamlit.scriptrunner import add_script_run_ctx

                    t = threading.Thread(target=_preload_worker, args=(_uid,), daemon=True)
                    add_script_run_ctx(t)
                    t.start()
                    st.session_state["_preload_done"] = True

                stats = _lazy(f"stats_{_uid}", get_user_stats, _uid)
                if not stats:
                    stats = {"stocks_held": 0, "total_invested": 0, "realized_pnl": 0, "tax_due": 0, "total_records": 0}

                last_dt = stats.get("last_trade_date")
                def _fmt_dt_nice(d_str):
                    if not d_str: return ""
                    try:
                        from datetime import datetime
                        return datetime.strptime(str(d_str)[:10], "%Y-%m-%d").strftime("%d %b %Y")
                    except:
                        return str(d_str)

                last_dt_nice = _fmt_dt_nice(last_dt)
                last_dt_info = f"\n📅 Portfolio updated till: {last_dt_nice} ({last_dt})\nUpload newer trade files to add recent transactions." if last_dt else "\n📅 No transactions uploaded yet."

                c1, c2, c3, c4, c5 = st.columns(5)
                c1.metric(
                    "Stocks Held (Current Holdings)",
                    stats.get("stocks_held", 0),
                    help=f"Number of unique equity symbols with quantity > 0{last_dt_info}"
                )
                c2.metric(
                    "Total Invested (Current Holdings)",
                    fmt_inr(stats.get("total_invested", 0)),
                    help="Total buy cost of shares currently held (not yet sold)"
                )
                c3.metric(
                    "Realized P&L (Equity Closed Trades)",
                    fmt_inr(stats.get("realized_pnl", 0)),
                    help="Profit/loss from completed equity sell transactions only. F&O P&L is in the F&O tab."
                )
                # c4 = Equity unrealized (populated after P&L tab computes it)
                _unreal_metric_placeholder = c4.empty()
                # c5 = F&O unrealized (populated from cached fno_pos_data — no extra API call)
                _fno_unreal_metric_placeholder = c5.empty()

                st.divider()

                # Equity Unrealized P&L (Non-blocking)
                if "holdings_prices_cache" not in st.session_state:
                    st.session_state.holdings_prices_cache = {}

                def _calc_partial_unrealized(uid: int):
                    try:
                        raw_holdings = get_holdings(uid)
                        if not raw_holdings: return 0.0, []
                        missing = []
                        unreal = 0.0
                        for h in raw_holdings:
                            sym = h.get('symbol', '').upper()
                            qty = float(h.get('quantity', 0))
                            avg = float(h.get('avg_buy_price', 0))
                            if qty > 0:
                                if sym in st.session_state.holdings_prices_cache:
                                    cmp = float(st.session_state.holdings_prices_cache[sym].get('price', 0))
                                    if cmp > 0: unreal += (cmp - avg) * qty
                                else:
                                    missing.append(sym)
                        return unreal, list(set(missing))
                    except Exception:
                        return None, []

                _unreal_val, _missing_unreal_syms = _calc_partial_unrealized(_uid)
                if _unreal_val is not None:
                    if _missing_unreal_syms:
                        _unreal_metric_placeholder.metric(
                            "Unrealized P&L (Live)",
                            f"₹{_unreal_val:+,.4f} ⏳",
                            help="Loading live prices..."
                        )
                    else:
                        _unreal_metric_placeholder.metric(
                            "Unrealized P&L (Live)",
                            f"₹{_unreal_val:+,.4f}" if _unreal_val != 0 else "₹0.0000",
                            help="Prices loaded."
                        )
                else:
                    _unreal_metric_placeholder.metric(
                        "Unrealized P&L (Live)",
                        "—",
                        help="Failed to load live prices."
                    )
                    
                # We save a reference to the placeholder and user ID so the threaded fetcher can update it
                st.session_state._unreal_metric_placeholder = _unreal_metric_placeholder
                st.session_state._fno_unreal_metric_placeholder = _fno_unreal_metric_placeholder
                st.session_state._current_uid = _uid

                # Trigger live holdings prices fetching immediately in background if missing
                _fetch_flag = f"_fetching_holdings_prices_{_uid}"
                if _missing_unreal_syms and not st.session_state.get(_fetch_flag):
                    st.session_state[_fetch_flag] = True
                    try:
                        from streamlit.runtime.scriptrunner import add_script_run_ctx
                    except ImportError:
                        from streamlit.scriptrunner import add_script_run_ctx

                    def _fetch_holdings_prices_top(missing_syms_list, uid_target):
                        try:
                            import concurrent.futures
                            chunk_sz = 30
                            chunks = [missing_syms_list[i:i + chunk_sz] for i in range(0, len(missing_syms_list), chunk_sz)]
                            with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(chunks), 4)) as ex:
                                future_to_chunk = {ex.submit(fetch_prices_with_change, c): c for c in chunks}
                                for future in concurrent.futures.as_completed(future_to_chunk):
                                    chunk = future_to_chunk[future]
                                    try:
                                        data = future.result()
                                        st.session_state.holdings_prices_cache.update(data)
                                    except Exception:
                                        for s in chunk:
                                            if s not in st.session_state.holdings_prices_cache:
                                                st.session_state.holdings_prices_cache[s] = {"price": 0, "pct_change": 0}
                                    
                                    # Update global unrealized P&L metric live as each chunk returns
                                    try:
                                        if hasattr(st.session_state, "_unreal_metric_placeholder"):
                                            _raw = get_holdings(uid_target)
                                            _still_missing = False
                                            _tot_unreal = 0.0
                                            for h in _raw:
                                                _sym = h.get('symbol', '').upper()
                                                _qty = float(h.get('quantity', 0))
                                                _avg = float(h.get('avg_buy_price', 0))
                                                if _qty > 0:
                                                    if _sym in st.session_state.holdings_prices_cache:
                                                        _cmp = float(st.session_state.holdings_prices_cache[_sym].get('price', 0))
                                                        if _cmp > 0:
                                                            _tot_unreal += (_cmp - _avg) * _qty
                                                    else:
                                                        _still_missing = True
                                            if _still_missing:
                                                st.session_state._unreal_metric_placeholder.metric(
                                                    "Unrealized P&L (Live)",
                                                    f"₹{_tot_unreal:+,.4f} ⏳",
                                                    help="Loading live prices..."
                                                )
                                            else:
                                                st.session_state._unreal_metric_placeholder.metric(
                                                    "Unrealized P&L (Live)",
                                                    f"₹{_tot_unreal:+,.4f}" if _tot_unreal != 0 else "₹0.0000",
                                                    help="Prices loaded."
                                                )
                                    except Exception:
                                        pass
                        finally:
                            st.session_state[_fetch_flag] = False

                    import threading
                    _t_prices = threading.Thread(target=_fetch_holdings_prices_top, args=(_missing_unreal_syms, _uid), daemon=True)
                    add_script_run_ctx(_t_prices)
                    _t_prices.start()

                # ⚡ Lightweight 10s Live KPI Fragment (updates Equity & F&O Unrealized P&L without full-page rerun)
                st.toggle("⚡ Live P&L (10s)", value=True, key=f"_dash_live_{_uid}", help="Auto-refresh Unrealized P&L every 10s during market hours")
                _dash_interval = live_refresh_interval(
                    f"_dash_live_{_uid}",
                    default=True,
                    seconds=10,
                    paused=bool(_missing_unreal_syms or st.session_state.get(_fetch_flag)),
                )

                @st.fragment(run_every=_dash_interval)
                def _dash_live_pnl_tick():
                    if _dash_interval is None:
                        return
                    try:
                        _raw_h = get_holdings(_uid) or []
                        _held_syms = list({h.get("symbol", "").upper() for h in _raw_h if float(h.get("quantity", 0) or 0) > 0 and h.get("symbol")})
                        if _held_syms:
                            for i in range(0, len(_held_syms), 40):
                                _chunk = _held_syms[i:i + 40]
                                _fresh = fetch_prices_with_change(_chunk)
                                if isinstance(_fresh, dict):
                                    st.session_state.holdings_prices_cache.update(_fresh)
                        _u_val, _u_miss = _calc_partial_unrealized(_uid)
                        if _u_val is not None and not _u_miss:
                            _unreal_metric_placeholder.metric(
                                "Unrealized P&L (Live)",
                                f"₹{_u_val:+,.4f}" if _u_val != 0 else "₹0.0000",
                                help="Live auto-updated (10s)",
                            )
                    except Exception:
                        pass

                _dash_live_pnl_tick()

                # F&O Unrealized P&L (NEW)
                _fno_unreal_val, _fno_has_live = _fno_unrealized_total()
                if _fno_has_live:
                    _fno_metric_color = "normal" if _fno_unreal_val >= 0 else "inverse"
                    _fno_metric_delta = "Profit" if _fno_unreal_val >= 0 else "Loss"
                    _fno_unreal_metric_placeholder.metric(
                        "F&O Unrealized P&L (Live)",
                        fmt_inr(_fno_unreal_val),
                        delta=_fno_metric_delta,
                        delta_color=_fno_metric_color,
                        help="Sum of live_pnl across all open F&O positions. Visit F&O tab for per-contract breakdown."
                    )
                elif st.session_state.get("fno_pos_data") is not None and len(st.session_state.get("fno_pos_data")) == 0:
                    _fno_unreal_metric_placeholder.metric(
                        "F&O Unrealized P&L (Live)",
                        "₹0.00",
                        help="No open F&O positions."
                    )
                elif st.session_state.get("fno_pos_data"):
                    # Data loaded but no live prices could be fetched for any contract
                    _fno_unreal_metric_placeholder.metric(
                        "F&O Unrealized P&L (Live)",
                        "—",
                        help="Positions loaded, but live prices unavailable for any contract."
                    )
                else:
                    _fno_unreal_metric_placeholder.metric(
                        "F&O Unrealized P&L (Live)",
                        "₹0.00",
                        help="No open F&O positions."
                    )
               
               
                # Determine if a master reference tab should be shown
                _current_acct_id = st.session_state.get("current_account_id")
                _is_child_account = False
                if _current_acct_id is not None:
                    try:
                        _acct_resp = requests.get(
                            f"{API_BASE}/auth/me",
                            headers={"Authorization": f"Bearer {st.session_state.token}"}
                        )
                        # We already have the account id; check role via a simple approach:
                        # query DB indirectly — if account has role != master, show ref tab
                        # We'll check via the master-reference endpoint returning data vs error
                        _is_child_account = True  # default true; endpoint will return error if master
                    except Exception:
                        _is_child_account = False

                _tab_labels = [
                    "📤 Upload & Manage", "📊 Holdings / Stock Master", "🔁 Transactions",
                    "📈 P&L (Realized + Unrealized + Intraday)",
                    "🎯 F&O Position Tracking",
                    "📈 F&O (Positions & P&L)",
                    "🌾 Tax Harvest", "📉 BE Graphs", "📒 Ledger",
                    "📡 Master Reference"
                ]
                _all_tabs = st.tabs(_tab_labels)
                (tab1, tab2, tab3, tab4, tab_fno_matrix, tab5, tab6, tab7, tab8, tab9) = _all_tabs

                # ── Tab 1: Upload & Manage ─────────────────────────────────────
                with tab1:
                    st.subheader("📤 Upload & Manage")

                    with st.expander("⚙️ Independent Data Sources & Sync Manager", expanded=False):
                        from system_sync_ui import render_data_sources_page
                        render_data_sources_page()

                    with st.expander("📈 Equity Upload", expanded=True):
                        broker = st.selectbox("Broker for this file", ["5paisa", "IIFL", "Zerodha"], key="eq_broker_main")
                        if broker == "5paisa":
                            st.info("📌 **Download path:** Report → Trade Report → Transaction → Select date & transaction type")
                        elif broker == "IIFL":
                            st.info("📌 **Download path:** Report → Trade Listing → Select date")
                        elif broker == "Zerodha":
                            st.info("📌 **Download path:** Console → Reports → Tradebook → Select date and file type (Equity)")

                        uploaded_files = st.file_uploader(
                            "Choose Equity Excel files", type=["xls", "xlsx"], accept_multiple_files=True, key="eq_upload_main",
                            help="Upload trade transaction files from your broker. Supported: 5paisa, IIFL, Zerodha"
                        )
                        _upload_status = api_client.get_task_status(selected_user["id"], "upload_equity")
                        if _upload_status.get("status") == "running":
                            st.info(f"⏳ {_upload_status.get('message', 'Upload already processing…')}")
                        if st.button("▶ Process Equity Files", type="primary",
                                    disabled=(not uploaded_files or _upload_status.get("status") == "running"),
                                    key="eq_process_main"):
                            with st.spinner("Uploading and processing..."):
                                try:
                                    result = upload_equity(uploaded_files, selected_user["id"], broker, file_type="EQ")
                                    if result["status"] == "success":
                                        st.success(result["message"])
                                    elif result["status"] == "skipped":
                                        st.warning(result["message"])
                                    else:
                                        st.error(result["message"])
                                except Exception as e:
                                    st.error(f"Upload failed: {e}")
                            try:
                                auto_populate_master(selected_user["id"])
                            except Exception:
                                pass
                            clear_user_data_cache(selected_user["id"])
                            st.rerun()

                    with st.expander("📊 F&O Upload"):
                        fno_broker = st.selectbox("Broker (F&O)", ["5paisa", "IIFL", "Zerodha"], key="fno_broker_main")
                        if fno_broker == "5paisa":
                            st.info("📌 **Download path:** Report → Trade Report FNO → Select date")
                        elif fno_broker == "IIFL":
                            st.info("📌 **Download path:** Report → Trade Listing (F&O) → Select date")
                        elif fno_broker == "Zerodha":
                            st.info("📌 **Download path:** Console → Reports → F&O → Select date")

                        fno_files = st.file_uploader(
                            "Choose F&O Excel files", type=["xls", "xlsx"], accept_multiple_files=True, key="fno_upload_main"
                        )
                        if st.button("▶ Process F&O Files", type="primary", disabled=(not fno_files), key="fno_process_main"):
                            with st.spinner("Uploading and processing..."):
                                try:
                                    result = upload_fno(fno_files, selected_user["id"], fno_broker, file_type="FNO")
                                    if result["status"] == "success":
                                        st.success(result["message"])
                                    elif result["status"] == "skipped":
                                        st.warning(result["message"])
                                    else:
                                        st.error(result["message"])
                                except Exception as e:
                                    st.error(f"Upload failed: {e}")
                            clear_user_data_cache(selected_user["id"])
                            st.rerun()

                    render_holdings_upload_section(
                            user_id=selected_user["id"],
                            token=st.session_state.token
                        )

                    with st.expander("⚖️ Broker P&L Upload (for 3-Way Reconciliation)", expanded=False):
                        from pl_reconciliation_ui import render_3way_pl_reconciliation
                        render_3way_pl_reconciliation(user_id=selected_user["id"], user_broker=selected_user.get("broker", "5paisa"), key_prefix="tab1_")
                        
                            
                    st.divider()
                    st.subheader("✏️ Manual Entry")
                    entry_type = st.radio("Type", ["Equity", "F&O"], horizontal=True, key="manual_type")
                    with st.form("manual_form"):
                        if entry_type == "Equity":
                            sym = st.text_input("Symbol")
                            tt = st.selectbox("Trade Type", ["BUY","SELL","TRANSFER_IN","TRANSFER_OUT","BONUS","DEMERGER_IN","MERGER_OUT"])
                            qty = st.number_input("Quantity", min_value=0.0, value=1.0)
                            price = st.number_input("Price", min_value=0.0, value=1.0)
                            m_date = st.date_input("Date")
                            broker_man = st.text_input("Broker", value="Manual")
                            rem = st.text_input("Remarks", value="Manual")
                            if st.form_submit_button("Add Equity"):
                                data = {
                                    "symbol": sym, "trade_type": tt, "quantity": qty, "price": price,
                                    "trade_date": str(m_date), "broker": broker_man, "remarks": rem,
                                    "company_name": sym, "exchange": "NSE", "isin": "", "segment": "EQ",
                                    "brokerage": 0, "tax_charges": 0
                                }
                                try:
                                    res = add_manual_equity(selected_user["id"], data)
                                    if res.get("status") == "success":
                                        st.success(res.get("message", "Added successfully"))
                                        clear_user_data_cache(selected_user["id"])
                                        st.rerun()
                                    else:
                                        msg = str(res.get("message", "Error adding entry"))
                                        if any(k in msg.lower() for k in ["duplicate", "already exists", "1062", "unique"]):
                                            st.warning("⚠️ Entry already exists.")
                                        else:
                                            st.error(msg)
                                except Exception as e:
                                    err_str = str(e)
                                    if any(k in err_str.lower() for k in ["duplicate", "already exists", "1062", "unique"]):
                                        st.warning("⚠️ Entry already exists.")
                                    else:
                                        st.error(err_str)
                        else:
                            und = st.text_input("Underlying")
                            itype = st.selectbox("Instrument", ["FUT","CE","PE"])
                            tt = st.selectbox("Trade Type", ["BUY","SELL"])
                            qty = st.number_input("Quantity", min_value=0.0, value=1.0)
                            price = st.number_input("Price", min_value=0.0, value=1.0)
                            exp = st.date_input("Expiry")
                            strike = st.number_input("Strike", min_value=0.0, value=0.0)
                            m_date = st.date_input("Trade Date")
                            broker_man = st.text_input("Broker", value="Manual")
                            rem = st.text_input("Remarks", value="Manual")
                            if st.form_submit_button("Add F&O"):
                                data = {
                                    "underlying": und, "instrument_type": itype, "expiry_date": str(exp),
                                    "strike_price": strike, "trade_date": str(m_date), "trade_type": tt,
                                    "quantity": qty, "price": price, "brokerage": 0, "tax_charges": 0,
                                    "broker": broker_man, "remarks": rem
                                }
                                try:
                                    res = add_manual_fno(selected_user["id"], data)
                                    if res.get("status") == "success":
                                        st.success(res.get("message", "Added successfully"))
                                        clear_user_data_cache(selected_user["id"])
                                        st.rerun()
                                    else:
                                        msg = str(res.get("message", "Error adding entry"))
                                        if any(k in msg.lower() for k in ["duplicate", "already exists", "1062", "unique"]):
                                            st.warning("⚠️ Entry already exists.")
                                        else:
                                            st.error(msg)
                                except Exception as e:
                                    err_str = str(e)
                                    if any(k in err_str.lower() for k in ["duplicate", "already exists", "1062", "unique"]):
                                        st.warning("⚠️ Entry already exists.")
                                    else:
                                        st.error(err_str)

                    st.divider()
                    st.subheader("🗑️ Delete Manual Entry")
                    del_type = st.radio("Delete type", ["Equity", "F&O"], key="del_type")
                    txn_id = st.number_input("Transaction ID", min_value=0, step=1, key="del_txn_id")
                    
                    txn_to_delete = None
                    if txn_id > 0:
                        if del_type == "Equity":
                            t_data = st.session_state.get("txn_data")
                            if not t_data:
                                t_data = get_transactions(selected_user["id"])
                                st.session_state["txn_data"] = t_data
                            txn_to_delete = next((t for t in t_data if t.get("id") == txn_id), None)
                            if txn_to_delete:
                                st.info(f"**Preview:** {txn_to_delete.get('trade_date')} | {txn_to_delete.get('symbol')} | {txn_to_delete.get('trade_type')} | Qty: {txn_to_delete.get('quantity')}")
                        else:
                            f_data = st.session_state.get("fno_txn_data")
                            if not f_data:
                                f_data = get_fno_transactions(selected_user["id"])
                                st.session_state["fno_txn_data"] = f_data
                            txn_to_delete = next((t for t in f_data if t.get("id") == txn_id), None)
                            if txn_to_delete:
                                st.info(f"**Preview:** {txn_to_delete.get('trade_date')} | {txn_to_delete.get('underlying')} | {txn_to_delete.get('instrument_type')} | {txn_to_delete.get('trade_type')} | Qty: {txn_to_delete.get('quantity')}")
                        
                        if not txn_to_delete:
                            st.warning(f"No {del_type} transaction found with ID {txn_id}.")

                    if st.button("Delete Transaction", key="del_manual_btn", disabled=(txn_to_delete is None or txn_id <= 0)):
                        try:
                            if del_type == "Equity":
                                res = delete_manual_equity(int(txn_id), selected_user["id"])
                            else:
                                res = delete_manual_fno(int(txn_id), selected_user["id"])
                            if res["status"] == "deleted":
                                st.success("Deleted!")
                                clear_user_data_cache(selected_user["id"])
                                st.rerun()
                            else:
                                st.error(res.get("message","Error"))
                        except Exception as e:
                            st.error(str(e))

                    st.divider()
                    st.subheader("📋 Uploaded Files")

                    if st.button("🔄 Refresh File List", key="pfiles_refresh"):
                        st.session_state.pop(f"pfiles_{_uid}", None)
                    pfiles = _lazy(f"pfiles_{_uid}", get_processed_files, selected_user["id"]) or []

                    if pfiles:
                        if len(pfiles) >= 2:
                            import zipfile, io as _io
                            zip_buf = _io.BytesIO()
                            with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
                                for pf in pfiles:
                                    fb = download_file_content(selected_user["id"], pf["filename"])
                                    if fb:
                                        zf.writestr(pf["filename"], fb)
                            zip_buf.seek(0)
                            st.download_button(
                                label=f"⬇️ Download All {len(pfiles)} Files as ZIP",
                                data=zip_buf.getvalue(),
                                file_name=f"{selected_user['username']}_uploaded_files.zip",
                                mime="application/zip",
                                key="dl_all_zip",
                            )

                        for pf in pfiles:
                            col1, col2, col3, col4, col5 = st.columns([3, 1, 1, 2, 1])
                            file_type_label = "📊 F&O" if pf.get("file_type") == "FNO" else "📄 EQ"
                            col1.write(pf["filename"])
                            col2.write(f"{pf['records_added']} recs")
                            col3.write(file_type_label)
                            col4.write(pf["processed_at"][:10])
                            file_bytes = download_file_content(selected_user["id"], pf["filename"])
                            if file_bytes:
                                col5.download_button(
                                    label="⬇️", data=file_bytes,
                                    file_name=pf["filename"],
                                    mime="application/vnd.ms-excel",
                                    key=f"dl_tab1_{pf['id']}"
                                )
                            else:
                                col5.caption("—")
                    else:
                        st.info("No files uploaded yet.")

                    st.divider()
                    with st.expander("📥 ScripMaster DB (Symbol/ISIN/F&O cache)", expanded=False):
                        st.caption(
                            "Upload `ScripMaster_all.csv` to enable accurate symbol→ISIN mapping "
                            "and correct F&O lot sizes."
                        )
                        try:
                            sm_stats = get_scrip_master_stats()
                            if sm_stats.get("populated"):
                                col_s1, col_s2, col_s3, col_s4 = st.columns(4)
                                col_s1.metric("Total Rows", f"{sm_stats.get('total_rows', 0):,}")
                                col_s2.metric("NSE EQ Rows", f"{sm_stats.get('nse_eq_rows', 0):,}")
                                col_s3.metric("Rows with ISIN", f"{sm_stats.get('rows_with_isin', 0):,}")
                                col_s4.metric("F&O Symbols", f"{sm_stats.get('symbols_with_lot', 0):,}")
                                st.success("✅ ScripMaster DB is populated")
                            else:
                                st.warning("⚠️ ScripMaster DB is empty")
                        except Exception as e:
                            st.error(f"Could not fetch stats: {e}")

                        st.divider()
                        st.markdown("**Option 1 — Auto-Download (recommended)**")
                        if st.button("⬇️ Download Latest ScripMaster from 5paisa", type="primary", key="sm_auto_download_btn"):
                            with st.spinner("Downloading from 5paisa (~34 MB)… please wait"):
                                try:
                                    result = download_scrip_master()
                                    st.success(f"✅ {result['message']}  |  Size: {result.get('download_size', '?')}  |  ~{result['inserted']:,} rows saved")
                                    if result.get("errors", 0) > 0:
                                        st.warning(f"{result['errors']} rows had errors (safe to ignore)")
                                    st.rerun()
                                except Exception as e:
                                    st.error(f"Auto-download failed: {e}")

                        st.divider()
                        st.markdown("**Option 2 — Manual Upload**")
                        sm_file = st.file_uploader("Choose ScripMaster_all.csv", type=["csv"], key="sm_csv_uploader")
                        if st.button("⬆️ Upload & Save to DB", type="primary", disabled=(sm_file is None), key="sm_upload_btn"):
                            with st.spinner(f"Uploading {sm_file.name}…"):
                                try:
                                    result = upload_scrip_master(sm_file)
                                    st.success(f"✅ {result['message']}  |  ~{result['inserted']:,} inserted, ~{result['updated']:,} updated")
                                    st.rerun()
                                except Exception as e:
                                    st.error(f"Upload failed: {e}")


                # ── Tab 2: Holdings / Stock Master ─────────────────────────────
                with tab2:
                    from holdings_stock_master_ui import render_holdings_stock_master_tab
                    render_holdings_stock_master_tab(
                        selected_user=selected_user,
                        uid=_uid,
                        last_dt_info=last_dt_info
                    )

                # # ── Tab 3: Transactions ────────────────────────────────────────
                with tab3:
                    st.subheader("All Transactions")
                    col_t1, col_t2 = st.columns([1, 4])
                    with col_t1:
                        if st.button("Refresh Transactions", key="txn_refresh_btn"):
                            st.session_state.pop("txn_data", None)
                    with col_t2:
                        st.caption("💡 You can edit **Date** (YYYY-MM-DD), **Price**, and **Remarks** directly in the table. Click **Save Transaction Changes** below to apply.")
                    data = _lazy("txn_data", get_transactions, selected_user["id"])
                    if data:
                        df = pd.DataFrame(data)
                        if not df.empty:
                            df = df.astype(object).where(pd.notna(df), None)

                        def _ok(v):
                            try:
                                if v is None:
                                    return False
                                if isinstance(v, float) and math.isnan(v):
                                    return False
                                s = str(v).strip().lower()
                                if s in ("nan", "none", "null", ""):
                                    return False
                                return True
                            except Exception:
                                return False
                        if "remarks" not in df.columns:
                            df["remarks"] = ""
                        else:
                            df["remarks"] = df["remarks"].fillna("").astype(str)

                        base_cols = ["id", "trade_date", "symbol", "trade_type", "quantity", "price", "brokerage"]
                        disp_cols = ["Txn ID", "Date", "Symbol", "Type", "Qty", "Price", "Brokerage"]
                        for col, disp in [("left_qty", "Left Qty"), ("avg_price", "Avg Price"), ("realised_pl", "Realised P&L")]:
                            if col in df.columns:
                                base_cols.append(col)
                                disp_cols.append(disp)
                        base_cols.append("remarks")
                        disp_cols.append("Remarks")

                        edit_df = df[base_cols].copy()
                        edit_df.columns = disp_cols

                        disabled_cols = [c for c in disp_cols if c not in ["Date", "Price", "Remarks"]]

                        edited_df = st.data_editor(
                            edit_df,
                            column_config={
                                "Txn ID": st.column_config.NumberColumn("Txn ID", disabled=True),
                                "Date": st.column_config.TextColumn("Date", help="Format: YYYY-MM-DD", required=True),
                                "Price": st.column_config.NumberColumn("Price", min_value=0.0, format="%.2f", help="Trade price"),
                                "Remarks": st.column_config.TextColumn("Remarks", help="Transaction remarks / notes"),
                            },
                            disabled=disabled_cols,
                            width="stretch",
                            hide_index=True,
                            key=f"equity_txn_editor_{selected_user['id']}"
                        )

                        if st.button("💾 Save Transaction Changes", key=f"save_equity_txn_{selected_user['id']}"):
                            updates = []
                            has_date_err = False
                            for idx, row in edited_df.iterrows():
                                orig_row = edit_df.iloc[idx]
                                orig_date = str(orig_row["Date"]).strip()
                                new_date = str(row["Date"]).strip()
                                orig_price = float(orig_row["Price"] if pd.notna(orig_row["Price"]) else 0.0)
                                new_price = float(row["Price"] if pd.notna(row["Price"]) else 0.0)
                                orig_rem = str(orig_row["Remarks"] if pd.notna(orig_row["Remarks"]) else "").strip()
                                new_rem = str(row["Remarks"] if pd.notna(row["Remarks"]) else "").strip()

                                if orig_date != new_date or abs(orig_price - new_price) > 1e-6 or orig_rem != new_rem:
                                    if not re.match(r'^\d{4}-\d{2}-\d{2}$', new_date):
                                        st.error(f"Invalid date format for Txn ID {row['Txn ID']}: '{new_date}'. Date must be YYYY-MM-DD.")
                                        has_date_err = True
                                        break
                                    updates.append({
                                        "id": int(row["Txn ID"]),
                                        "trade_date": new_date,
                                        "price": new_price,
                                        "remarks": new_rem
                                    })

                            if not has_date_err:
                                if updates:
                                    with st.spinner(f"Saving {len(updates)} transaction change(s)..."):
                                        try:
                                            res = update_transactions(selected_user["id"], updates)
                                            if res.get("status") == "success":
                                                st.success(f"✅ Successfully updated {res.get('updated_count', len(updates))} transaction(s)!")
                                                clear_user_data_cache(selected_user["id"])
                                                st.rerun()
                                            else:
                                                st.error(f"Failed to update transactions: {res.get('message', 'Unknown error')}")
                                        except Exception as ex:
                                            st.error(f"Error saving transactions: {ex}")
                                else:
                                    st.info("No changes detected to save.")
                    else:
                        st.info("No data yet — upload files first in the Upload & Manage tab.")

                    st.divider()
                    st.subheader("📊 F&O Transactions")
                    col_f1, col_f2 = st.columns([1, 4])
                    with col_f1:
                        if st.button("Refresh F&O Transactions", key="fno_txn_refresh"):
                            st.session_state.pop("fno_txn_data", None)
                    with col_f2:
                        st.caption("💡 You can edit **Date** (YYYY-MM-DD) and **Remarks** directly in the table. Click **Save F&O Transaction Changes** below to apply.")
                    fno_txn_data = _lazy("fno_txn_data", get_fno_transactions, selected_user["id"])
                    if fno_txn_data:
                        fdf = pd.DataFrame(fno_txn_data)
                        if "remarks" not in fdf.columns:
                            fdf["remarks"] = ""
                        else:
                            fdf["remarks"] = fdf["remarks"].fillna("").astype(str)

                        fno_base = ["id", "trade_date", "underlying", "instrument_type", "expiry_date",
                                    "strike_price", "trade_type", "quantity", "price", "broker", "remarks"]
                        fno_cols = [c for c in fno_base if c in fdf.columns]
                        fdf_edit = fdf[fno_cols].copy()

                        fno_col_names = {
                            "id": "Txn ID",
                            "trade_date": "Date",
                            "underlying": "Underlying",
                            "instrument_type": "Type",
                            "expiry_date": "Expiry",
                            "strike_price": "Strike",
                            "trade_type": "B/S",
                            "quantity": "Qty",
                            "price": "Price",
                            "broker": "Broker",
                            "remarks": "Remarks"
                        }
                        disp_fno_cols = [fno_col_names[c] for c in fno_cols]
                        fdf_edit.columns = disp_fno_cols

                        disabled_fno = [c for c in disp_fno_cols if c not in ["Date", "Remarks"]]

                        edited_fdf = st.data_editor(
                            fdf_edit,
                            column_config={
                                "Txn ID": st.column_config.NumberColumn("Txn ID", disabled=True),
                                "Date": st.column_config.TextColumn("Date", help="Format: YYYY-MM-DD", required=True),
                                "Remarks": st.column_config.TextColumn("Remarks", help="Transaction remarks / notes"),
                            },
                            disabled=disabled_fno,
                            width="stretch",
                            hide_index=True,
                            key=f"fno_txn_editor_{selected_user['id']}"
                        )

                        if st.button("💾 Save F&O Transaction Changes", key=f"save_fno_txn_{selected_user['id']}"):
                            fno_updates = []
                            has_fno_date_err = False
                            for idx, row in edited_fdf.iterrows():
                                orig_row = fdf_edit.iloc[idx]
                                orig_date = str(orig_row["Date"]).strip()
                                new_date = str(row["Date"]).strip()
                                orig_rem = str(orig_row["Remarks"] if pd.notna(orig_row["Remarks"]) else "").strip()
                                new_rem = str(row["Remarks"] if pd.notna(row["Remarks"]) else "").strip()

                                if orig_date != new_date or orig_rem != new_rem:
                                    if not re.match(r'^\d{4}-\d{2}-\d{2}$', new_date):
                                        st.error(f"Invalid date format for Txn ID {row['Txn ID']}: '{new_date}'. Date must be YYYY-MM-DD.")
                                        has_fno_date_err = True
                                        break
                                    fno_updates.append({
                                        "id": int(row["Txn ID"]),
                                        "trade_date": new_date,
                                        "remarks": new_rem
                                    })

                            if not has_fno_date_err:
                                if fno_updates:
                                    with st.spinner(f"Saving {len(fno_updates)} F&O transaction change(s)..."):
                                        try:
                                            res = update_fno_transactions(selected_user["id"], fno_updates)
                                            if res.get("status") == "success":
                                                st.success(f"✅ Successfully updated {res.get('updated_count', len(fno_updates))} F&O transaction(s)!")
                                                clear_user_data_cache(selected_user["id"])
                                                st.rerun()
                                            else:
                                                st.error(f"Failed to update F&O transactions: {res.get('message', 'Unknown error')}")
                                        except Exception as ex:
                                            st.error(f"Error saving F&O transactions: {ex}")
                                else:
                                    st.info("No changes detected to save.")
                    else:
                        st.info("No data yet — upload files first in the Upload & Manage tab.")
                        
                    st.divider()
                    
                    st.subheader("🔁 Transactions — FY Snapshot")
                    
                    # FY Selector
                    fy_list = get_fy_list(current_year=date.today().year, years_back=10)
                    fy_options = [fy["fy_label"] for fy in fy_list]
                    sel_fy_txn = st.selectbox(
                        "Select FY (Transactions)", 
                        fy_options, 
                        key="fy_select_txn"
                    )
                    
                    # Get FY end date for selected FY
                    sel_fy_data = next(fy for fy in fy_list if fy["fy_label"] == sel_fy_txn)
                    fy_end_txn = sel_fy_data["end_date"]
                    fy_start_txn = str(int(fy_end_txn[:4]) - 1) + "-04-01"
                    
                    # Segment filter
                    txn_segment = st.selectbox("Segment", ["EQ", "FNO", "All"], key="txn_segment")
                    seg_param = txn_segment
                    
                    if st.button("Refresh Transactions", key="fy_txn_refresh_btn"):
                        for s in ["EQ", "FNO", "All"]:
                            st.session_state.pop(f"txn_data_fy_{fy_end_txn}_{selected_user['id']}_{s}", None)
                            st.session_state.pop(f"txn_summary_fy_{fy_end_txn}_{selected_user['id']}_{s}", None)
                        st.session_state.pop(f"txn_data_fy_{fy_end_txn}_{selected_user['id']}", None)
                        st.session_state.pop(f"txn_summary_fy_{fy_end_txn}_{selected_user['id']}", None)
                        st.session_state.pop(f"txn_data_fy_{fy_end_txn}", None)
                        st.rerun()
                    
                    _txn_key = f"txn_data_fy_{fy_end_txn}_{selected_user['id']}_{txn_segment}"
                    _summary_key = f"txn_summary_fy_{fy_end_txn}_{selected_user['id']}_{txn_segment}"
                    txn_data = _lazy(_txn_key, get_fy_transactions, selected_user["id"], fy_end_txn, seg_param)
                    txn_summary = _lazy(_summary_key, 
                                       get_fy_transactions_summary, selected_user["id"], fy_end_txn, seg_param)
                    
                    if txn_data is not None and len(txn_data) > 0:
                        txn_df = pd.DataFrame(txn_data)
                        
                        if "trade_date" in txn_df.columns:
                            txn_df = txn_df[txn_df['trade_date'].astype(str) >= fy_start_txn]
                        
                        # ── Transaction summary metrics ──────────────────────
                        _total_txn = txn_summary.get("total_transactions", 0)
                        _total_buys = txn_summary.get("total_buys", 0)
                        _total_sells = txn_summary.get("total_sells", 0)
                        _buy_value = txn_summary.get("total_buy_value", 0)
                        _sell_value = txn_summary.get("total_sell_value", 0)
                        
                        _tx1, _tx2, _tx3, _tx4 = st.columns(4)
                        _tx1.metric("Total Transactions", _total_txn)
                        _tx2.metric("Buy Orders", _total_buys)
                        _tx3.metric("Sell Orders", _total_sells)
                        _net_label = "Net Invested" if txn_segment == "EQ" else ("Net Premium" if txn_segment == "FNO" else "Net Amount")
                        _tx4.metric(_net_label, fmt_inr(_buy_value - _sell_value))
                        
                        st.markdown("")
                        
                        # --- Search Options ---
                        col_s1, col_s2 = st.columns(2)
                        with col_s1:
                            search_sym_label = "🔍 Search by Underlying / Symbol" if txn_segment == "FNO" else "🔍 Search by Stock Name/Symbol"
                            search_symbol = st.text_input(search_sym_label, key=f"fy_txn_search_sym_{fy_end_txn}_{txn_segment}")
                        with col_s2:
                            search_date = st.text_input("📅 Search by Date (YYYY-MM-DD)", key=f"fy_txn_search_date_{fy_end_txn}_{txn_segment}")
                            
                        # Apply Filters
                        if search_symbol:
                            cond = txn_df['symbol'].astype(str).str.contains(search_symbol, case=False, na=False)
                            if 'underlying' in txn_df.columns:
                                cond = cond | txn_df['underlying'].astype(str).str.contains(search_symbol, case=False, na=False)
                            if 'company_name' in txn_df.columns:
                                cond = cond | txn_df['company_name'].astype(str).str.contains(search_symbol, case=False, na=False)
                            txn_df = txn_df[cond]
                        if search_date:
                            txn_df = txn_df[txn_df['trade_date'].astype(str).str.contains(search_date, case=False, na=False)]
                            
                        if txn_df.empty:
                            st.info("No matching transactions found.")
                        else:
                            # Display transactions
                            if txn_segment == "FNO":
                                fno_col_map = [
                                    ("id", "Txn ID"),
                                    ("trade_date", "Date"),
                                    ("underlying", "Underlying"),
                                    ("instrument_type", "Type"),
                                    ("expiry_date", "Expiry"),
                                    ("strike_price", "Strike"),
                                    ("trade_type", "B/S"),
                                    ("quantity", "Qty"),
                                    ("price", "Price (₹)"),
                                    ("broker", "Broker"),
                                    ("remarks", "Remarks"),
                                    ("symbol", "Symbol")
                                ]
                                base_cols = [c for c, _ in fno_col_map if c in txn_df.columns]
                                disp_cols = [d for c, d in fno_col_map if c in txn_df.columns]
                                txn_disp = txn_df[base_cols].copy()
                                txn_disp.columns = disp_cols
                                
                                if "Qty" in txn_disp.columns:
                                    txn_disp["Qty"] = txn_disp["Qty"].apply(
                                        lambda v: f"{int(float(v))}" if pd.notna(v) and float(v).is_integer() else (f"{float(v):.2f}" if pd.notna(v) else v)
                                    )
                                if "Strike" in txn_disp.columns:
                                    txn_disp["Strike"] = txn_disp["Strike"].apply(
                                        lambda v: "-" if pd.isna(v) or float(v) == 0 else (f"{int(float(v))}" if float(v).is_integer() else f"{float(v):.2f}")
                                    )
                                if "Price (₹)" in txn_disp.columns:
                                    txn_disp["Price (₹)"] = txn_disp["Price (₹)"].apply(
                                        lambda v: f"{float(v):,.2f}" if pd.notna(v) else v
                                    )
                                st.dataframe(txn_disp, width="stretch", hide_index=True)
                            elif txn_segment == "All":
                                all_col_map = [
                                    ("trade_date", "Date"),
                                    ("segment", "Segment"),
                                    ("trade_type", "Type"),
                                    ("symbol", "Symbol"),
                                    ("quantity", "Qty"),
                                    ("price", "Price (₹)"),
                                    ("exchange", "Exchange"),
                                    ("broker", "Broker"),
                                    ("remarks", "Remarks")
                                ]
                                base_cols = [c for c, _ in all_col_map if c in txn_df.columns]
                                disp_cols = [d for c, d in all_col_map if c in txn_df.columns]
                                txn_disp = txn_df[base_cols].copy()
                                txn_disp.columns = disp_cols
                                if "Qty" in txn_disp.columns:
                                    txn_disp["Qty"] = txn_disp["Qty"].apply(
                                        lambda v: f"{int(float(v))}" if pd.notna(v) and float(v).is_integer() else (f"{float(v):.2f}" if pd.notna(v) else v)
                                    )
                                if "Price (₹)" in txn_disp.columns:
                                    txn_disp["Price (₹)"] = txn_disp["Price (₹)"].apply(
                                        lambda v: f"{float(v):,.2f}" if pd.notna(v) else v
                                    )
                                st.dataframe(txn_disp, width="stretch", hide_index=True)
                            else:
                                base_cols = ["trade_date", "trade_type", "symbol", "quantity", "price", "exchange"]
                                disp_cols = ["Date", "Type", "Symbol", "Qty", "Price (₹)", "Exchange"]
                                for col, disp in [("left_qty", "Left Qty"), ("avg_price", "Avg Price"), ("realised_pl", "Realised P&L")]:
                                    if col in txn_df.columns:
                                        base_cols.append(col)
                                        disp_cols.append(disp)
                                if "remarks" in txn_df.columns:
                                    base_cols.append("remarks")
                                    disp_cols.append("Remarks")
                                txn_disp = txn_df[base_cols].copy()
                                txn_disp.columns = disp_cols
                                
                                st.dataframe(txn_disp, width="stretch", hide_index=True)
                            st.caption(f"📋 Transactions in {sel_fy_txn} ({txn_segment} segment) as of {fy_end_txn}")
                    else:
                        st.info(f"No transactions found in {sel_fy_txn} for {txn_segment} segment.")
                

                # ── Tab 4: P&L ─────────────────────────────────────────────────
                with tab4:
                    from pnl_dashboard_ui import render_pnl_dashboard_tab
                    render_pnl_dashboard_tab(
                        selected_user=selected_user,
                        uid=_uid
                    )

                # ── New Tab: F&O Position Tracking (Month-Wise Carry-Forward & P&L Matrix) ──
                with tab_fno_matrix:
                    from fno_tracking_matrix_ui import render_fno_tracking_matrix_tab
                    render_fno_tracking_matrix_tab(selected_user=selected_user, key_prefix="fno_matrix_main_")

                # ── Tab 5: F&O Positions & P&L ─────────────────────────────────
                with tab5:
                    from fno_positions_ui import render_fno_positions_tab
                    render_fno_positions_tab(
                        selected_user=selected_user,
                        uid=_uid
                    )

                # ── Tab 6: Tax Harvest ─────────────────────────────────────────
                with tab6:
                    st.subheader("🌾 Tax Harvesting Analysis")

                    # Dependency check
                    if not st.session_state.get("pnl_data") and not st.session_state.get("txn_data"):
                        st.info("ℹ️ For accurate results, load your transactions first (visit the **Transactions** tab).")

                    col1, col2 = st.columns(2)
                    start_date = col1.date_input("From", value=date.today().replace(month=3, day=1),  key="su_th_start")
                    end_date   = col2.date_input("To",   value=date.today().replace(month=3, day=31), key="su_th_end")

                    if "su_th_result" not in st.session_state:
                        st.session_state.su_th_result = None

                    if st.session_state.su_th_result is None:
                        with st.spinner("Analysing…"):
                            try:
                                st.session_state.su_th_result = run_harvest(
                                    selected_user["id"], str(start_date), str(end_date)
                                )
                            except Exception as e:
                                st.session_state.su_th_result = {"error": str(e)}

                    if st.button("▶ Run Harvest Analysis", type="primary", key="su_th_run"):
                        with st.spinner("Analysing…"):
                            try:
                                st.session_state.su_th_result = run_harvest(
                                    selected_user["id"], str(start_date), str(end_date)
                                )
                                st.session_state.pop("_harvest_price_map", None)
                                st.rerun()
                            except Exception as e:
                                st.session_state.su_th_result = {"error": str(e)}

                    render_harvest_ui(result=st.session_state.su_th_result, fetch_prices_fn=fetch_prices)

                # ── Tab 7: BE Graphs ───────────────────────────────────────────
                with tab7:
                    st.subheader("📉 Breakeven Strategy Visualiser")
                    st.caption("Select an underlying with open F&O positions to view payoff at expiry.")
                    
                    with st.expander("📖 Column Guide — Formulas & Terminology"):
                        st.markdown("""
| Term | Explanation & Formula |
|---|---|
| **Net Premium (Credit/Debit)** | The upfront cash collected or paid when opening the position.<br>`Sum of (-Quantity × Price) for all CE/PE legs`<br>*(Short legs add credit, Long legs add debit)* |
| **Intrinsic Payoff** | The raw value of the legs at expiry.<br>• **CE (Call):** `Max(0, Spot - Strike) × Quantity`<br>• **PE (Put):** `Max(0, Strike - Spot) × Quantity`<br>• **FUT:** `(Spot - Entry Price) × Quantity` |
| **Net P&L** | The final profit or loss line shown on the chart.<br>`Net Premium + Sum of Intrinsic Payoffs` |
| **Breakeven (BE)** | The exact Spot Price(s) where the `Net P&L` crosses `₹0`. |
| **Max Profit** | The absolute highest point of Net P&L. If you have overlapping short strikes, Max Profit may be less than Net Credit because some intrinsic loss is mathematically guaranteed. |
| **Max Loss** | The absolute lowest point of Net P&L (often unlimited for naked short positions). |
""")

                    # Dependency check
                    if not st.session_state.get("fno_pos_data") and not st.session_state.get("fno_pos_expired"):
                        st.info("ℹ️ Load F&O positions first — visit the **F&O (Positions & P&L)** tab.")

                    if st.button("🔄 Refresh Open Positions for BE", key="su_be_load"):
                        st.session_state.pop("be_positions", None)

                    positions = _lazy("be_positions", get_fno_positions, selected_user["id"])
                    if positions:
                        pos_df = pd.DataFrame(positions)
                        stock_legs = extract_legs_from_op_df(pos_df)
                        if stock_legs:
                            chosen_stock = st.selectbox("Select underlying", sorted(stock_legs.keys()), key="su_be_stock")
                            if chosen_stock:
                                legs = stock_legs[chosen_stock]
                                cmp_val = st.number_input("Current Market Price (₹)", min_value=0.0, value=0.0, step=1.0, key="su_be_cmp")
                                fig = build_be_figure(legs, chosen_stock, cmp=cmp_val)
                                st.plotly_chart(fig, width="stretch")
                        else:
                            st.info("No valid F&O legs found.")
                    else:
                        st.info("No open F&O positions found.")

                # ── Tab 8: Ledger ──────────────────────────────────────────────
                with tab8:
                    from ledger_ui import render_ledger_tab
                    render_ledger_tab(
                        user_id          = selected_user["id"],
                        upload_ledger_fn = upload_ledger,
                        get_ledger_fn    = get_ledger,
                    )
                # ── Tab 9: Master Reference ──
                with tab9:
                    st.header("📡 Master Reference Positions")
                    st.caption(
                        "Shows master account positions that are **not** covered calls there — "
                        "these are signals you can act on in your own account."
                    )

                    with st.expander("📐 Column Guide", expanded=False):
                        st.markdown("""
| Column | What it means |
|---|---|
| **Symbol** | NSE ticker (underlying stock) |
| **Position Type** | What the master account has open on this stock |
| **Inst.** | Instrument — PE / CE / FUT / EQ/FUT |
| **Strike** | Option strike price (— for FUT or equity) |
| **Expiry** | Contract expiry date (— for equity holding) |
| **Spot (₹)** | Current live market price of the underlying stock |
| **Your Status** | **NEW** = you have no matching position yet — opportunity to act · **PARTIAL** = you have a position on this stock but at a different strike · **TAKEN** = you already have the same/similar position open |
| **Suggestion** | Recommended action for your account based on master's position |
""")

                    _acct_id = st.session_state.get("current_account_id")

                    _ref_data = None
                    _is_master = False

                    if st.button("🔄 Refresh Reference Positions", key="master_ref_refresh"):
                        st.session_state.pop("master_ref_data", None)

                    if "master_ref_data" not in st.session_state or st.session_state.master_ref_data is None:
                        if _acct_id:
                            with st.spinner("Fetching master reference positions…"):
                                try:
                                    ref_resp = get_master_reference_positions(_acct_id)
                                    st.session_state.master_ref_data = ref_resp
                                except Exception as e:
                                    st.session_state.master_ref_data = {"status": "error", "message": str(e)}
                        else:
                            st.session_state.master_ref_data = {"status": "error", "message": "Account ID not found"}

                    _ref_resp = st.session_state.get("master_ref_data") or {}

                    if _ref_resp.get("status") == "error":
                        err_msg = _ref_resp.get("message", "Unknown error")
                        if "IS the master account" in err_msg:
                            st.info(
                                "ℹ️ **You are logged in as the master account (Account 1).** "
                                "The Master Reference tab is only relevant for child accounts. "
                                "Other accounts see your uncovered positions here as reference signals."
                            )
                            _is_master = True
                        else:
                            st.error(f"Could not load reference positions: {err_msg}")
                    else:
                        _ref_data = (_ref_resp.get("data") or {}).get("reference_positions", [])
                        _master_acct  = (_ref_resp.get("data") or {}).get("master_account_id")
                        _total        = (_ref_resp.get("data") or {}).get("total_reference_signals", 0)
                        _new_count    = (_ref_resp.get("data") or {}).get("new_signals", 0)

                        if _master_acct:
                            st.success(
                                f"Master Account (ID: {_master_acct}) — "
                                f"{_total} signal(s) found, **{_new_count} new** (not yet taken by you)"
                            )

                        if not _ref_data:
                            st.info("No reference signals available. The master account may have all positions covered or no open positions.")
                        else:
                            # Filter by Your Status
                            _status_filter = st.multiselect(
                                "Filter by Your Status",
                                options=["NEW", "PARTIAL", "TAKEN"],
                                default=["NEW", "PARTIAL"],
                                key="ref_status_filter"
                            )
                            filtered = [r for r in _ref_data if r.get("child_status", "NEW") in _status_filter]

                            if not filtered:
                                st.info("No signals match the selected status filter.")
                            else:
                                ref_df = pd.DataFrame(filtered)

                                col_map_ref = {
                                    "symbol":        "Symbol",
                                    "position_type": "Position Type",
                                    "instrument":    "Inst.",
                                    "strike":        "Strike",
                                    "expiry":        "Expiry",
                                    "spot":          "Spot (₹)",
                                    "child_status":  "Your Status",
                                    "suggestion":    "Suggestion",
                                }
                                existing_ref_cols = [c for c in col_map_ref if c in ref_df.columns]
                                ref_df_disp = ref_df[existing_ref_cols].rename(columns=col_map_ref)

                                def _status_color(val):
                                    return {
                                        "NEW":     "color:#6fcf97;font-weight:bold",
                                        "PARTIAL": "color:#ff9800;font-weight:bold",
                                        "TAKEN":   "color:#888",
                                    }.get(str(val), "")

                                def _pnl_color(val):
                                    try:
                                        n = float(val)
                                        if n > 0: return "color:#6fcf97"
                                        if n < 0: return "color:#f48fb1"
                                    except Exception:
                                        pass
                                    return ""

                                try:
                                    styled_ref = ref_df_disp.style
                                    if "Your Status" in ref_df_disp.columns:
                                        styled_ref = styled_ref.map(_status_color, subset=["Your Status"])
                                    if "Master P&L (₹)" in ref_df_disp.columns:
                                        styled_ref = styled_ref.map(_pnl_color, subset=["Master P&L (₹)"])
                                except AttributeError:
                                    styled_ref = ref_df_disp.style
                                    if "Your Status" in ref_df_disp.columns:
                                        styled_ref = styled_ref.applymap(_status_color, subset=["Your Status"])
                                    if "Master P&L (₹)" in ref_df_disp.columns:
                                        styled_ref = styled_ref.applymap(_pnl_color, subset=["Master P&L (₹)"])

                                st.dataframe(styled_ref, width="stretch")
                                st.caption(
                                    "**NEW** = act on it — you have no matching position yet  · "
                                    "**PARTIAL** = you have a position on same stock but different strike  · "
                                    "**TAKEN** = you already have the same/similar position open"
                                )

            else:
                st.info("Select a user from the sidebar or create a new one.")
                
                
# Force reload

# --- UPDATE PLACEHOLDERS AFTER ALL TABS RENDER ---
if hasattr(st.session_state, '_fno_unreal_metric_placeholder'):
    _f_val, _f_has = _fno_unrealized_total()
    if _f_has:
        _c = 'normal' if _f_val >= 0 else 'inverse'
        _d = 'Profit' if _f_val >= 0 else 'Loss'
        st.session_state._fno_unreal_metric_placeholder.metric(
            'F&O Unrealized P&L (Live)',
            fmt_inr(_f_val),
            delta=_d,
            delta_color=_c
        )
    elif st.session_state.get('fno_pos_data') is not None and len(st.session_state.get('fno_pos_data')) == 0:
        st.session_state._fno_unreal_metric_placeholder.metric('F&O Unrealized P&L (Live)', '₹0.00')
    elif st.session_state.get('fno_pos_data'):
        st.session_state._fno_unreal_metric_placeholder.metric('F&O Unrealized P&L (Live)', '-')

