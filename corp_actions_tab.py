import streamlit as st
import pandas as pd
from datetime import datetime
import re
import sys
import os

# Ensure we can import from backend
current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(current_dir)
if parent_dir not in sys.path:
    sys.path.append(parent_dir)

from services.corp_actions_service import fetch_nse_corp_actions, fetch_nse_upcoming_for_symbol

def render_corp_actions_tab(scrip_code, nse_symbol, matched_name):
    """
    Renders Corporate Actions & Announcements using NSE API data & Database feeds.
    """
    clean_sym = str(nse_symbol).strip().upper()
    st.markdown(f"### 📅 Corporate Actions & Announcements: {matched_name}")
    
    with st.spinner("Fetching corporate actions & announcements from NSE..."):
        try:
            # 1. Fetch from NSE Corporate Actions API (Dividends, Splits, Bonus, Rights)
            corp_actions = fetch_nse_corp_actions(clean_sym) or []
            
            # 2. Fetch live board meetings, earnings & corporate disclosures for symbol
            live_events = []
            try:
                live_events = fetch_nse_upcoming_for_symbol(clean_sym) or []
            except Exception:
                live_events = []
                
            # 3. Pull from upcoming_corporate_events database table
            try:
                from database import SessionLocal
                from sqlalchemy import text
                db = SessionLocal()
                db_evs = db.execute(
                    text("""
                        SELECT event_date, event_type, purpose, description, source
                        FROM upcoming_corporate_events
                        WHERE symbol = :sym
                        ORDER BY event_date DESC
                    """),
                    {"sym": clean_sym}
                ).fetchall()
                for row in db_evs:
                    live_events.append({
                        "event_date": str(row[0])[:10],
                        "event_type": str(row[1] or ""),
                        "purpose": str(row[2] or ""),
                        "description": str(row[3] or ""),
                        "source": str(row[4] or "")
                    })
                db.close()
            except Exception:
                pass

            if not corp_actions and not live_events:
                st.info("No corporate actions or announcements found or error connecting to NSE.")
                return

            col1, col2 = st.columns(2)
            
            # --- Parse Actions ---
            dividends = []
            splits = []
            earnings_and_announcements = []
            seen_earnings = set()

            # Process live events & announcements (most recent & forward/backward looking)
            for ev in live_events:
                e_date = str(ev.get("event_date") or "")[:10]
                if not e_date:
                    continue
                etype = str(ev.get("event_type") or "").upper()
                purpose = str(ev.get("purpose") or ev.get("subject") or "").strip()
                if not purpose:
                    continue
                p_lower = purpose.lower()
                
                # Classify label
                if any(k in p_lower for k in ("financial result", "quarterly result", "audited", "unaudited", "results", "earning")):
                    label = f"📊 Financial Results — {purpose}"
                elif any(k in p_lower for k in ("board meeting", "meeting")):
                    label = f"🗓️ Board Meeting — {purpose}"
                elif any(k in p_lower for k in ("agm", "annual general meeting")):
                    label = f"👥 AGM — {purpose}"
                elif any(k in p_lower for k in ("egm", "extra-ordinary")):
                    label = f"👥 EGM — {purpose}"
                elif any(k in p_lower for k in ("presentation", "investor", "concall")):
                    label = f"📑 Investor Presentation / Concall — {purpose}"
                elif etype in ("RESULTS", "MEETING", "ANNOUNCEMENT"):
                    label = f"📢 {purpose}"
                elif etype == "DIVIDEND":
                    dividends.append({'Ex-Date': e_date, 'Amount (₹)': purpose})
                    continue
                elif etype in ("SPLIT", "BONUS"):
                    splits.append({'Date': e_date, 'Detail': purpose})
                    continue
                else:
                    label = f"📢 {purpose}"

                dedup_key = (e_date, purpose[:60].lower())
                if dedup_key not in seen_earnings:
                    seen_earnings.add(dedup_key)
                    earnings_and_announcements.append({'Date': e_date, 'Subject': label})

            # Process corporate actions feed
            for ca in corp_actions:
                subject = str(ca.get('subject') or ca.get('purpose') or '').strip()
                ex_date = str(ca.get('exDate') or ca.get('exdate') or '-').strip()
                s_lower = subject.lower()
                
                # Check for dividends
                if 'dividend' in s_lower:
                    match = re.search(r'rs\.?\s*([\d\.]+)', s_lower)
                    if match:
                        dividends.append({'Ex-Date': ex_date, 'Amount (₹)': float(match.group(1))})
                    else:
                        dividends.append({'Ex-Date': ex_date, 'Amount (₹)': subject})
                        
                # Check for splits / bonus / rights
                elif any(k in s_lower for k in ('split', 'face value', 'bonus', 'rights')):
                    splits.append({'Date': ex_date, 'Detail': subject})
                    
                # Check for earnings/AGM/Board meetings
                elif any(k in s_lower for k in ('financial results', 'board meeting', 'agm', 'meeting', 'announcement')):
                    label = f"👥 AGM / Book Closure — {subject}" if 'agm' in s_lower else f"📢 {subject}"
                    dedup_key = (ex_date, subject[:60].lower())
                    if dedup_key not in seen_earnings:
                        seen_earnings.add(dedup_key)
                        earnings_and_announcements.append({'Date': ex_date, 'Subject': label})
            
            with col1:
                st.markdown("#### 📣 Upcoming & Recent Meetings, Results & Announcements")
                if earnings_and_announcements:
                    earn_df = pd.DataFrame(earnings_and_announcements)
                    try:
                        earn_df['SortDate'] = pd.to_datetime(earn_df['Date'], errors='coerce')
                        earn_df = earn_df.sort_values('SortDate', ascending=False).drop(columns=['SortDate'])
                    except Exception:
                        pass
                    st.table(earn_df.head(10).set_index('Date'))
                else:
                    st.info("No recent board meetings or announcements found.")
                    
                st.markdown("---")
                
                st.markdown("#### ✂️ Stock Splits, Bonus & Rights")
                if splits:
                    split_df = pd.DataFrame(splits)
                    try:
                        split_df['SortDate'] = pd.to_datetime(split_df['Date'], errors='coerce')
                        split_df = split_df.sort_values('SortDate', ascending=False).drop(columns=['SortDate'])
                    except Exception:
                        pass
                    st.table(split_df.head(5).set_index('Date'))
                else:
                    st.info("No stock splits, bonuses, or rights found.")
                    
            with col2:
                st.markdown("#### 💰 Recent Dividends & Distributions")
                if dividends:
                    div_df = pd.DataFrame(dividends)
                    try:
                        div_df['SortDate'] = pd.to_datetime(div_df['Ex-Date'], errors='coerce')
                        div_df = div_df.sort_values('SortDate', ascending=False).drop(columns=['SortDate'])
                    except Exception:
                        pass
                    
                    def fmt_amt(x):
                        if isinstance(x, float): return f"₹{x:.2f}"
                        return str(x)
                        
                    div_df['Amount (₹)'] = div_df['Amount (₹)'].apply(fmt_amt)
                    # Deduplicate dividends
                    div_df = div_df.drop_duplicates(subset=['Ex-Date', 'Amount (₹)'])
                    st.table(div_df.head(10).set_index('Ex-Date'))
                else:
                    st.info("No dividends found.")
                    
        except Exception as e:
            st.error(f"Error processing corporate actions: {str(e)}")
