from collections import defaultdict

def enrich_transactions_with_fifo(transactions: list[dict]) -> list[dict]:
    """
    Takes a list of transaction dictionaries (sorted ASC by trade_date, id)
    and enriches them with 'left_qty', 'avg_price', and 'realised_pl'.
    
    It replicates the exact intraday netting and FIFO logic used in engine.py
    so that the metrics match the actual holding and PNL tables.
    """
    # Group by symbol
    txns_by_symbol = defaultdict(list)
    for txn in transactions:
        txns_by_symbol[txn.get('symbol')].append(txn)
        
    enriched_transactions = []
    
    for symbol, sym_txns in txns_by_symbol.items():
        # Group by trade_date to handle intraday netting
        txns_by_date = defaultdict(list)
        for txn in sym_txns:
            date_str = str(txn.get('trade_date'))[:10]
            txns_by_date[date_str].append(txn)
            
        sorted_dates = sorted(txns_by_date.keys())
        
        buy_lots = []
        
        for t_date in sorted_dates:
            date_txns = txns_by_date[t_date]
            
            buys = []
            sells = []
            
            for txn in date_txns:
                tt = txn.get('trade_type', '')
                if tt in ("BUY", "TRANSFER_IN", "BONUS", "DEMERGER_IN"):
                    buys.append(txn)
                elif tt in ("SELL", "TRANSFER_OUT", "MERGER_OUT"):
                    sells.append(txn)
                    
            total_buy_qty = sum(float(b.get('quantity', 0)) for b in buys)
            total_sell_qty = sum(float(s.get('quantity', 0)) for s in sells)
            
            # Intraday Netting
            intraday_qty = min(total_buy_qty, total_sell_qty)
            day_gross_pnl = 0.0
            
            day_avg_sell_price = 0.0
            if total_sell_qty > 0:
                day_avg_sell_price = sum(float(s.get('quantity', 0)) * float(s.get('price', 0)) for s in sells) / total_sell_qty
                
            if intraday_qty > 0:
                day_avg_buy_price = 0.0
                if total_buy_qty > 0:
                    day_avg_buy_price = sum(float(b.get('quantity', 0)) * (0.0 if b.get('trade_type') in ('BONUS', 'DEMERGER_IN') else float(b.get('price', 0))) for b in buys) / total_buy_qty
                
                day_gross_pnl = (day_avg_sell_price - day_avg_buy_price) * intraday_qty
                
            delivery_pnl = 0.0
            
            # Delivery Additions
            if total_buy_qty > total_sell_qty:
                rem_buy_qty = total_buy_qty - total_sell_qty
                for b in buys:
                    if rem_buy_qty <= 0:
                        break
                    b_qty = float(b.get('quantity', 0))
                    allocated = min(rem_buy_qty, b_qty)
                    price = 0.0 if b.get('trade_type') in ("BONUS", "DEMERGER_IN") else float(b.get('price', 0))
                    buy_lots.append({'qty': allocated, 'price': price})
                    rem_buy_qty -= allocated
                    
            # Delivery Sales
            elif total_sell_qty > total_buy_qty:
                rem_sell_qty = total_sell_qty - total_buy_qty
                while rem_sell_qty > 0 and buy_lots:
                    lot = buy_lots[0]
                    take = min(lot['qty'], rem_sell_qty)
                    delivery_pnl += (day_avg_sell_price - lot['price']) * take
                    lot['qty'] -= take
                    rem_sell_qty -= take
                    if lot['qty'] <= 1e-5:
                        buy_lots.pop(0)
                        
                if rem_sell_qty > 0:
                    pass  # no buy lot: no P&L booked (matches engine.recalculate_derived)
                    
            # Calculate EOD state
            current_qty = sum(l['qty'] for l in buy_lots)
            total_invested = sum(l['qty'] * l['price'] for l in buy_lots)
            current_avg_price = total_invested / current_qty if current_qty > 0 else 0.0
            
            total_day_pnl = day_gross_pnl + delivery_pnl
            
            # Format Left Qty with breakdown
            if current_qty > 0:
                lots_strs = [f"{l['qty']:g}" for l in buy_lots]
                breakdown = " + ".join(lots_strs)
                left_qty_display = f"{current_qty:g} ({breakdown})" if len(lots_strs) > 1 else f"{current_qty:g} ({lots_strs[0]})"
            else:
                left_qty_display = "0"
            
            # Annotate transactions for the day
            for txn in date_txns:
                txn['left_qty'] = left_qty_display
                txn['avg_price'] = round(current_avg_price, 4)
                
                tt = txn.get('trade_type', '')
                if tt in ("SELL", "TRANSFER_OUT", "MERGER_OUT") and total_sell_qty > 0:
                    # Distribute day's total PNL proportionally among the day's sell transactions
                    qty = float(txn.get('quantity', 0))
                    txn['realised_pl'] = round(total_day_pnl * (qty / total_sell_qty), 2)
                else:
                    txn['realised_pl'] = 0.0
                    
                enriched_transactions.append(txn)
                
    return enriched_transactions
