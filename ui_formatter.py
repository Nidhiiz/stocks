"""
ui_formatter.py
===============
Tier 3: Presentation - The Action UI Adapter
Takes the unified 50-field JSON Analyst Report and formats it for specific UI views.
Reduces cognitive load on Streamlit tabs.
"""
import pandas as pd

def _format_dataframe(data: list, column_map: dict) -> pd.DataFrame:
    """Helper to convert list of dicts to a formatted DataFrame based on a column map."""
    if not data:
        return pd.DataFrame(columns=list(column_map.values()))
    
    df = pd.DataFrame(data)
    
    # Select only the columns present in both df and column_map
    available_cols = [col for col in column_map.keys() if col in df.columns]
    
    # If there are columns in column_map not in df, add them as empty
    for col in column_map.keys():
        if col not in df.columns:
            df[col] = None
            available_cols.append(col)
            
    # Filter and rename
    df = df[list(column_map.keys())].rename(columns=column_map)
    return df

def format_wishlist_view(data: list) -> pd.DataFrame:
    """
    Formats the Analyst Report for the Wishlist UI.
    """
    COLUMN_MAP = {
        'symbol': 'Symbol',
        'spot_price': 'Spot Price',
        'high_52w': '52W High',
        'pct_52w_high': '% 52W High',
        'signal': 'Signal',
        'reason': 'Reason / Why?'
    }
    return _format_dataframe(data, COLUMN_MAP)

def format_covered_call_view(data: list) -> pd.DataFrame:
    """
    Formats the Analyst Report for the Covered Call UI.
    """
    COLUMN_MAP = {
        'symbol': 'Symbol',
        'quantity': 'Qty',
        'avg_buy_price': 'Avg Price',
        'spot_price': 'Spot',
        'unrealized_pnl': 'P&L',
        'signal': 'Action',
        'reason': 'Reason',
        'ce_strike': 'Suggested CE',
        'ce_premium': 'Premium',
        'existing_ce': 'Existing CE'
    }
    return _format_dataframe(data, COLUMN_MAP)

def format_sell_pe_view(data: list) -> pd.DataFrame:
    """
    Formats the Analyst Report for the New Position PE UI.
    """
    COLUMN_MAP = {
        'symbol': 'Symbol',
        'spot_price': 'Spot / CMP',
        'signal': 'Signal',
        'reason': 'Reason',
        'pe_strike': 'Suggested Strike (PE)',
        'pe_premium': 'Premium',
        'nearest_expiry': 'Expiry',
        'pe_iv': 'IV',
        'confidence': 'Confidence'
    }
    # Filter data where signal is 'SELL_PE'
    filtered_data = [row for row in data if row.get("signal") == "SELL_PE"]
    return _format_dataframe(filtered_data, COLUMN_MAP)


def format_analyst_view(data: list) -> pd.DataFrame:
    """
    Formats the entire Analyst Report for deep dive.
    Returns almost all fields.
    """
    if not data:
        return pd.DataFrame()
    df = pd.DataFrame(data)
    return df
