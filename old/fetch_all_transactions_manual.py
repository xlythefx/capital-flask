#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Manual Fetch All Transactions from Capital.com API
GUI tool to manually fetch ALL transaction types for all accounts and save to .txt file.
Uses the transactions API endpoint - supports up to 7 days date range.

This is a manual tool - does not modify the automated fetch_transactions.py script.
"""

import os
import sys
import logging
import json
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
from datetime import datetime, timedelta
from typing import Dict, Any, List
import tkinter as tk
from tkinter import ttk, messagebox

# Try to use dateutil, fallback to manual parsing
def parse_date_simple(date_str):
    """Simple date parser for YYYY-MM-DDTHH:MM:SS format"""
    try:
        return datetime.strptime(date_str, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        try:
            return datetime.strptime(date_str, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return datetime.strptime(date_str, "%Y-%m-%d")

try:
    from dateutil import parser as date_parser
    parse_date_func = date_parser.parse
except ImportError:
    parse_date_func = parse_date_simple

import requests
from src.capital_api import CapitalComAPI

try:
    from src.config import API_BASE_URL
except ImportError:
    API_BASE_URL = "http://localhost/sinegu-api"

# Get the script's directory (project root)
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(SCRIPT_DIR, "transactions-text")
SQL_OUTPUT_DIR = os.path.join(OUTPUT_DIR, "sql")
LOG_FILE = os.path.join(SCRIPT_DIR, "trades-log.txt")

# Ensure directories exist
os.makedirs(OUTPUT_DIR, exist_ok=True)
os.makedirs(SQL_OUTPUT_DIR, exist_ok=True)

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - [%(name)s] %(message)s',
    handlers=[
        logging.FileHandler(LOG_FILE, encoding='utf-8'),
        logging.StreamHandler()
    ]
)

logger = logging.getLogger("fetch_all_transactions_manual")


def load_accounts_from_api() -> Dict[str, Dict[str, Any]]:
    """
    Load all accounts from the database via PHP API.
    Returns a dictionary mapping account_name to account config.
    """
    url = f"{API_BASE_URL}/flask/fetch_accounts.php"
    try:
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        logger.critical(f"❌ Unable to load accounts from API ({url}): {exc}")
        return {}

    accounts = {}
    for user in payload.get("users", []):
        name = user.get("name")
        if not name:
            continue
        accounts[name] = {
            "id": user.get("id"),
            "api_key": user.get("api_key"),
            "identifier": user.get("email"),
            "password": user.get("password"),
            "demo": bool(user.get("demo")),
            "enabled": bool(user.get("enabled", 1)),
            "broker_accountID": user.get("broker_accountID"),
            "uni_id": user.get("uni_id"),
        }

    if not accounts:
        logger.warning("⚠️ No accounts returned by API")
        return {}

    logger.info(f"✅ Loaded {len(accounts)} accounts from API")
    return accounts


def fetch_all_transactions(api: CapitalComAPI, from_date: str, to_date: str, account_name: str) -> List[Dict[str, Any]]:
    """
    Fetch ALL transaction types from Capital.com API (SWAP excluded).
    Uses the transactions endpoint without type filter to get all transactions.
    
    Args:
        api: CapitalComAPI instance (must be logged in)
        from_date: Start date in format YYYY-MM-DDTHH:MM:SS
        to_date: End date in format YYYY-MM-DDTHH:MM:SS
        account_name: Account name for logging
    
    Returns:
        List of all transaction records (SWAP transactions excluded)
    """
    try:
        # Build URL with query parameters
        # No type filter - fetch ALL transaction types
        url = f"{api.base_url}/api/v1/history/transactions"
        params = {
            "from": from_date,
            "to": to_date
            # Note: Not specifying 'type' parameter fetches ALL transaction types
        }
        
        headers = api._auth_headers()
        
        logger.info(f"[{account_name}] Fetching transactions (SWAP, DEPOSIT, WITHDRAWAL excluded) from {from_date} to {to_date}")
        resp = requests.get(url, params=params, headers=headers, timeout=30)
        
        if resp.status_code == 401:
            logger.error(f"[{account_name}] ❌ Authentication failed - login may have expired")
            return []
        
        if resp.status_code != 200:
            logger.error(f"[{account_name}] ❌ Failed to fetch transactions: {resp.status_code} {resp.text}")
            return []
        
        data = resp.json()
        
        # The API returns transactions in a specific format
        # Response can be: {"transactions": [...]} or just a list
        if isinstance(data, list):
            transactions = data
        else:
            transactions = data.get("transactions", [])
        
        if not transactions:
            logger.info(f"[{account_name}] ⚠️ No transactions found in date range")
            return []
        
        # Filter out SWAP, DEPOSIT, and WITHDRAWAL transactions
        # Check both 'type' and 'transactionType' fields (API might use either)
        filtered_transactions = []
        excluded_counts = {'SWAP': 0, 'DEPOSIT': 0, 'WITHDRAWAL': 0}
        
        for tx in transactions:
            tx_type = tx.get('type') or tx.get('transactionType', '')
            tx_type_upper = tx_type.upper()
            
            # Exclude SWAP, DEPOSIT, and WITHDRAWAL
            if tx_type_upper in ['SWAP', 'DEPOSIT', 'WITHDRAWAL']:
                excluded_counts[tx_type_upper] = excluded_counts.get(tx_type_upper, 0) + 1
                continue
            
            filtered_transactions.append(tx)
        
        excluded_summary = ", ".join([f"{k}: {v}" for k, v in excluded_counts.items() if v > 0])
        if excluded_summary:
            logger.info(f"[{account_name}] ✅ Fetched {len(transactions)} transactions, excluded ({excluded_summary})")
        else:
            logger.info(f"[{account_name}] ✅ Fetched {len(filtered_transactions)} transactions (SWAP, DEPOSIT, WITHDRAWAL excluded)")
        
        return filtered_transactions
        
    except Exception as exc:
        logger.error(f"[{account_name}] ❌ Error fetching transactions: {exc}", exc_info=True)
        return []


def format_transaction_for_file(transactions: List[Dict[str, Any]], account_name: str, account_info: Dict[str, Any]) -> str:
    """
    Format transaction data as a readable text string.
    Handles ALL transaction types.
    """
    lines = []
    lines.append("=" * 80)
    lines.append(f"Account: {account_name}")
    lines.append(f"Email: {account_info.get('identifier', 'N/A')}")
    lines.append(f"Account ID: {account_info.get('id', 'N/A')}")
    lines.append(f"Demo: {'Yes' if account_info.get('demo') else 'No'}")
    
    # Count by type (check both 'type' and 'transactionType' fields)
    type_counts = {}
    for tx in transactions:
        tx_type = tx.get('type') or tx.get('transactionType', 'UNKNOWN')
        type_counts[tx_type] = type_counts.get(tx_type, 0) + 1
    
    lines.append(f"Total Transactions: {len(transactions)}")
    for tx_type, count in sorted(type_counts.items()):
        lines.append(f"  - {tx_type}: {count}")
    lines.append("=" * 80)
    lines.append("")
    
    for idx, transaction in enumerate(transactions, 1):
        # Get transaction type (check both fields)
        trans_type = transaction.get('type') or transaction.get('transactionType', 'UNKNOWN')
        
        lines.append(f"--- {trans_type} Transaction #{idx} ---")
        lines.append(f"Date: {transaction.get('date', 'N/A')}")
        lines.append(f"Date UTC: {transaction.get('dateUTC') or transaction.get('dateUtc', 'N/A')}")
        lines.append(f"Reference: {transaction.get('reference', 'N/A')}")
        lines.append(f"Type: {trans_type}")
        
        # Amount information - check multiple possible field names
        amount = transaction.get('amount')
        if amount is None:
            amount = transaction.get('transactionAmount')
        if amount is None:
            amount = transaction.get('cashTransaction', {}).get('amount') if isinstance(transaction.get('cashTransaction'), dict) else None
        
        # For TRADE transactions, use 'size' as PnL if available
        profit_loss = None
        if trans_type == 'TRADE':
            # Check 'size' field first for trades (this is the PnL)
            profit_loss = transaction.get('size')
            if profit_loss is None:
                profit_loss = transaction.get('profitLoss')
            if profit_loss is None:
                profit_loss = transaction.get('profitAndLoss')
            if profit_loss is None:
                profit_loss = transaction.get('pnl')
        else:
            # For non-trades, check standard PnL fields
            profit_loss = transaction.get('profitLoss')
            if profit_loss is None:
                profit_loss = transaction.get('profitAndLoss')
            if profit_loss is None:
                profit_loss = transaction.get('pnl')
        
        currency = transaction.get('currency', 'USD')
        if currency == 'USD' and transaction.get('cashTransaction'):
            cash_tx = transaction.get('cashTransaction')
            if isinstance(cash_tx, dict):
                currency = cash_tx.get('currency', currency)
        
        # Always show amount if available
        if amount is not None:
            try:
                amount_float = float(amount)
                lines.append(f"*** Amount: {amount_float} {currency} ***")
            except (ValueError, TypeError):
                lines.append(f"Amount: {amount} {currency}")
        
        # Show PnL (for trades, 'size' is used as PnL)
        if profit_loss is not None:
            try:
                pnl_float = float(profit_loss)
                if trans_type == 'TRADE':
                    lines.append(f"*** PnL (size): {pnl_float} {currency} ***")
                else:
                    lines.append(f"*** Profit/Loss: {pnl_float} {currency} ***")
            except (ValueError, TypeError):
                if trans_type == 'TRADE':
                    lines.append(f"PnL (size): {profit_loss} {currency}")
                else:
                    lines.append(f"Profit/Loss: {profit_loss} {currency}")
        
        # If no amount or profit_loss found, show warning
        if amount is None and profit_loss is None:
            lines.append("⚠️ Warning: Amount/ProfitLoss not found in transaction data")
        
        # Trade-specific details
        if trans_type == 'TRADE' or trans_type == 'TRADE_COMMISSION':
            if transaction.get('instrumentName'):
                lines.append(f"Instrument: {transaction.get('instrumentName')}")
            if transaction.get('instrumentType'):
                lines.append(f"Instrument Type: {transaction.get('instrumentType')}")
            if transaction.get('instrumentEpic'):
                lines.append(f"Epic: {transaction.get('instrumentEpic')}")
            
            # Opening price and time
            open_level = transaction.get('openLevel')
            if open_level is not None:
                try:
                    open_price = float(open_level)
                    lines.append(f"*** Opening Price: {open_price} ***")
                except (ValueError, TypeError):
                    lines.append(f"Opening Price: {open_level}")
            if transaction.get('openTimeUtc'):
                lines.append(f"Open Time UTC: {transaction.get('openTimeUtc')}")
            
            if transaction.get('closeTimeUtc'):
                lines.append(f"Close Time UTC: {transaction.get('closeTimeUtc')}")
            
            # Size (PnL)
            if transaction.get('size'):
                size_val = transaction.get('size')
                try:
                    size_float = float(size_val)
                    lines.append(f"Size (PnL): {size_float} {currency}")
                except (ValueError, TypeError):
                    lines.append(f"Size (PnL): {size_val} {currency}")
            
            if transaction.get('direction'):
                lines.append(f"Direction: {transaction.get('direction')}")
            if transaction.get('stopLevel'):
                lines.append(f"Stop Level: {transaction.get('stopLevel')}")
            if transaction.get('limitLevel'):
                lines.append(f"Limit Level: {transaction.get('limitLevel')}")
            if transaction.get('commission'):
                commission_val = transaction.get('commission')
                try:
                    commission_float = float(commission_val)
                    lines.append(f"Commission: {commission_float} {currency}")
                except (ValueError, TypeError):
                    lines.append(f"Commission: {commission_val} {currency}")
        
        # Deposit/Withdrawal specific details
        if trans_type in ['DEPOSIT', 'WITHDRAWAL'] or 'WITHDRAWAL' in trans_type or 'DEPOSIT' in trans_type:
            if transaction.get('method'):
                lines.append(f"Method: {transaction.get('method')}")
            if transaction.get('status'):
                lines.append(f"Status: {transaction.get('status')}")
        
        # Balance information (available for all types)
        if transaction.get('balance'):
            lines.append(f"Balance After: {transaction.get('balance')} {currency}")
        
        # Additional fields that might be present
        if transaction.get('description'):
            lines.append(f"Description: {transaction.get('description')}")
        if transaction.get('channel'):
            lines.append(f"Channel: {transaction.get('channel')}")
        if transaction.get('cashTransaction'):
            lines.append(f"Cash Transaction: {transaction.get('cashTransaction')}")
        
        # Show all other fields that might be present
        known_fields = {
            'date', 'dateUTC', 'dateUtc', 'reference', 'type', 'transactionType', 
            'amount', 'transactionAmount', 'profitLoss', 'profitAndLoss', 'pnl', 'currency',
            'balance', 'description', 'channel', 'cashTransaction', 'instrumentName',
            'instrumentType', 'instrumentEpic', 'openTimeUtc', 'closeTimeUtc',
            'openLevel', 'size', 'direction', 'stopLevel', 'limitLevel', 'commission', 
            'method', 'status', 'note'
        }
        for key, value in transaction.items():
            if key not in known_fields and value is not None:
                # Skip nested dicts/objects (they're handled separately)
                if not isinstance(value, (dict, list)):
                    lines.append(f"{key}: {value}")
        
        lines.append("")
    
    return "\n".join(lines)


def save_to_file(content: str, account_name: str, from_date: str, to_date: str) -> str:
    """
    Save content to a text file.
    Returns the file path.
    """
    # Create filename with account name and date range
    safe_account_name = "".join(c for c in account_name if c.isalnum() or c in (' ', '-', '_')).strip()
    safe_from = from_date.replace(':', '-').replace('T', '_')
    safe_to = to_date.replace(':', '-').replace('T', '_')
    
    filename = f"{safe_account_name}_ALL_TRANSACTIONS_{safe_from}_to_{safe_to}.txt"
    filepath = os.path.join(OUTPUT_DIR, filename)
    
    try:
        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(content)
        logger.info(f"✅ Saved to: {filepath}")
        return filepath
    except Exception as exc:
        logger.error(f"❌ Failed to save file {filepath}: {exc}")
        return ""


def generate_trades_sql(transactions: List[Dict[str, Any]], account_id: int, account_name: str, from_date: str, to_date: str) -> str:
    """
    Generate SQL INSERT statements for trades table.
    Groups trades by account_id, ticker, and date_closed.
    
    Rules:
    - account_id, ticker from transaction
    - price = NULL
    - pnl = sum of all trades within that day (same date_closed)
    - closed_positions = count of all trades within the same ticker and date
    """
    # Filter only TRADE transactions
    trade_transactions = []
    for tx in transactions:
        tx_type = tx.get('type') or tx.get('transactionType', '')
        if tx_type.upper() == 'TRADE':
            trade_transactions.append(tx)
    
    if not trade_transactions:
        return ""
    
    # Group trades by account_id, ticker (epic), and date_closed
    # Use date from transaction (extract date part)
    grouped_trades = {}
    
    for tx in trade_transactions:
        # Get ticker/epic
        ticker = tx.get('instrumentEpic') or tx.get('epic') or tx.get('instrumentName', '')
        if not ticker:
            continue
        
        # Get date_closed from transaction date
        tx_date = tx.get('date') or tx.get('dateUTC') or tx.get('dateUtc', '')
        if not tx_date:
            continue
        
        # Extract date part (YYYY-MM-DD)
        try:
            if 'T' in tx_date:
                date_closed = tx_date.split('T')[0]
            elif len(tx_date) >= 10:
                date_closed = tx_date[:10]  # First 10 chars should be date
            else:
                continue
        except:
            continue
        
        # Get PnL (size field for trades)
        pnl = tx.get('size')
        if pnl is None:
            pnl = tx.get('profitLoss') or tx.get('profitAndLoss') or tx.get('pnl') or tx.get('amount', 0)
        
        try:
            pnl_float = float(pnl) if pnl is not None else 0.0
        except (ValueError, TypeError):
            pnl_float = 0.0
        
        # Create grouping key: (account_id, ticker, date_closed)
        group_key = (account_id, ticker, date_closed)
        
        if group_key not in grouped_trades:
            grouped_trades[group_key] = {
                'account_id': account_id,
                'ticker': ticker,
                'date_closed': date_closed,
                'pnl_sum': 0.0,
                'count': 0
            }
        
        grouped_trades[group_key]['pnl_sum'] += pnl_float
        grouped_trades[group_key]['count'] += 1
    
    if not grouped_trades:
        return ""
    
    # Generate SQL INSERT statements
    sql_lines = []
    sql_lines.append("-- SQL INSERT statements for trades table")
    sql_lines.append(f"-- Account: {account_name} (ID: {account_id})")
    sql_lines.append(f"-- Date Range: {from_date} to {to_date}")
    sql_lines.append(f"-- Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    sql_lines.append("")
    sql_lines.append("-- Rules:")
    sql_lines.append("--   price = NULL (not provided by API)")
    sql_lines.append("--   pnl = sum of all trades within that day (same date_closed)")
    sql_lines.append("--   closed_positions = count of all trades within the same ticker and date")
    sql_lines.append("")
    
    for group_key, data in sorted(grouped_trades.items()):
        account_id_val = data['account_id']
        ticker_val = data['ticker'].replace("'", "''")  # Escape single quotes for SQL
        date_closed_val = data['date_closed']
        pnl_sum = data['pnl_sum']
        closed_positions = data['count']
        
        # Use 00:00:00 as default time_closed
        time_closed = "00:00:00"
        
        sql_lines.append(
            f"INSERT INTO trades (account_id, ticker, price, pnl, pnl_percentage, closed_positions, date_closed, time_closed, created_at) "
            f"VALUES ({account_id_val}, '{ticker_val}', NULL, {pnl_sum:.2f}, NULL, {closed_positions}, '{date_closed_val}', '{time_closed}', NOW());"
        )
    
    return "\n".join(sql_lines)


def save_sql_file(sql_content: str, account_name: str, from_date: str, to_date: str, combined_sql: List[str] = None) -> str:
    """
    Save SQL content to a file in user-specific folder.
    Also appends to combined SQL if provided.
    Returns the file path.
    """
    if not sql_content:
        return ""
    
    # Create safe account name for folder and filename
    safe_account_name = "".join(c for c in account_name if c.isalnum() or c in (' ', '-', '_')).strip()
    
    # Extract date from from_date for filename
    try:
        if 'T' in from_date:
            date_part = from_date.split('T')[0]
        else:
            date_part = from_date[:10]
    except:
        date_part = from_date.replace(':', '-').replace('T', '_')[:10]
    
    # Create user-specific folder
    user_sql_dir = os.path.join(SQL_OUTPUT_DIR, safe_account_name)
    os.makedirs(user_sql_dir, exist_ok=True)
    
    # Save individual SQL file in user folder
    filename = f"{safe_account_name}_{date_part}.sql"
    filepath = os.path.join(user_sql_dir, filename)
    
    try:
        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(sql_content)
        logger.info(f"✅ Saved SQL to: {filepath}")
        
        # Append to combined SQL if provided
        if combined_sql is not None:
            combined_sql.append("")
            combined_sql.append(f"-- ========================================")
            combined_sql.append(f"-- Account: {account_name}")
            combined_sql.append(f"-- ========================================")
            combined_sql.append("")
            combined_sql.append(sql_content)
        
        return filepath
    except Exception as exc:
        logger.error(f"❌ Failed to save SQL file {filepath}: {exc}")
        return ""


class AllTransactionsFetcherGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("Fetch All Transactions (Manual)")
        self.root.geometry("650x550")
        self.root.resizable(False, False)
        
        # Date variables for pickers
        self.from_year = tk.IntVar()
        self.from_month = tk.IntVar()
        self.from_day = tk.IntVar()
        self.from_hour = tk.IntVar()
        self.from_minute = tk.IntVar()
        self.from_second = tk.IntVar()
        
        self.to_year = tk.IntVar()
        self.to_month = tk.IntVar()
        self.to_day = tk.IntVar()
        self.to_hour = tk.IntVar()
        self.to_minute = tk.IntVar()
        self.to_second = tk.IntVar()
        
        # Formatted date strings (read-only display)
        self.from_date_var = tk.StringVar()
        self.to_date_var = tk.StringVar()
        
        # Set default dates (today, 7 days range)
        now = datetime.now()
        week_ago = now - timedelta(days=7)
        
        self.set_from_date(week_ago)
        self.set_to_date(now)
        
        self.setup_ui()
        self.update_formatted_dates()
        
    def set_from_date(self, dt: datetime):
        """Set from date components."""
        self.from_year.set(dt.year)
        self.from_month.set(dt.month)
        self.from_day.set(dt.day)
        self.from_hour.set(dt.hour)
        self.from_minute.set(dt.minute)
        self.from_second.set(dt.second)
        
    def set_to_date(self, dt: datetime):
        """Set to date components."""
        self.to_year.set(dt.year)
        self.to_month.set(dt.month)
        self.to_day.set(dt.day)
        self.to_hour.set(dt.hour)
        self.to_minute.set(dt.minute)
        self.to_second.set(dt.second)
        
    def get_from_datetime(self) -> datetime:
        """Get from date as datetime object."""
        try:
            return datetime(
                self.from_year.get(),
                self.from_month.get(),
                self.from_day.get(),
                self.from_hour.get(),
                self.from_minute.get(),
                self.from_second.get()
            )
        except ValueError:
            return datetime.now()
    
    def get_to_datetime(self) -> datetime:
        """Get to date as datetime object."""
        try:
            return datetime(
                self.to_year.get(),
                self.to_month.get(),
                self.to_day.get(),
                self.to_hour.get(),
                self.to_minute.get(),
                self.to_second.get()
            )
        except ValueError:
            return datetime.now()
    
    def update_formatted_dates(self, *args):
        """Update formatted date strings when pickers change."""
        try:
            from_dt = self.get_from_datetime()
            to_dt = self.get_to_datetime()
            
            self.from_date_var.set(from_dt.strftime("%Y-%m-%dT%H:%M:%S"))
            self.to_date_var.set(to_dt.strftime("%Y-%m-%dT%H:%M:%S"))
            
            # Validate and show range info
            self.validate_range()
        except:
            pass
    
    def validate_range(self):
        """Validate date range and update info label."""
        try:
            from_dt = self.get_from_datetime()
            to_dt = self.get_to_datetime()
            
            diff = to_dt - from_dt
            diff_seconds = diff.total_seconds()
            diff_days = diff_seconds / 86400
            
            if diff_seconds < 0:
                self.range_info_var.set("⚠️ To date must be after From date")
                self.range_info_label.config(foreground="red")
            elif diff_days > 7:  # More than 7 days
                self.range_info_var.set(f"⚠️ Range exceeds 7 day limit ({diff_days:.1f} days)")
                self.range_info_label.config(foreground="red")
            else:
                self.range_info_var.set(f"✓ Valid range: {diff_days:.2f} days (Max: 7 days)")
                self.range_info_label.config(foreground="green")
        except:
            self.range_info_var.set("⚠️ Invalid date values")
            self.range_info_label.config(foreground="red")
    
    def create_date_picker(self, parent, row, label_text, year_var, month_var, day_var, hour_var, minute_var, second_var):
        """Create a date/time picker row."""
        # Label
        ttk.Label(parent, text=label_text, font=("Arial", 10, "bold")).grid(
            row=row, column=0, sticky=tk.W, pady=5
        )
        
        # Date picker frame
        picker_frame = ttk.Frame(parent)
        picker_frame.grid(row=row, column=1, sticky=tk.W, padx=10, pady=5)
        
        # Year
        ttk.Label(picker_frame, text="Year:").grid(row=0, column=0, padx=2)
        year_spin = tk.Spinbox(picker_frame, from_=2020, to=2030, width=6, textvariable=year_var, command=self.update_formatted_dates)
        year_spin.grid(row=0, column=1, padx=2)
        
        # Month
        ttk.Label(picker_frame, text="Month:").grid(row=0, column=2, padx=2)
        month_spin = tk.Spinbox(picker_frame, from_=1, to=12, width=4, textvariable=month_var, command=self.update_formatted_dates)
        month_spin.grid(row=0, column=3, padx=2)
        
        # Day
        ttk.Label(picker_frame, text="Day:").grid(row=0, column=4, padx=2)
        day_spin = tk.Spinbox(picker_frame, from_=1, to=31, width=4, textvariable=day_var, command=self.update_formatted_dates)
        day_spin.grid(row=0, column=5, padx=2)
        
        # Hour
        ttk.Label(picker_frame, text="Hour:").grid(row=1, column=0, padx=2, pady=(5, 0))
        hour_spin = tk.Spinbox(picker_frame, from_=0, to=23, width=4, textvariable=hour_var, command=self.update_formatted_dates)
        hour_spin.grid(row=1, column=1, padx=2, pady=(5, 0))
        
        # Minute
        ttk.Label(picker_frame, text="Min:").grid(row=1, column=2, padx=2, pady=(5, 0))
        minute_spin = tk.Spinbox(picker_frame, from_=0, to=59, width=4, textvariable=minute_var, command=self.update_formatted_dates)
        minute_spin.grid(row=1, column=3, padx=2, pady=(5, 0))
        
        # Second
        ttk.Label(picker_frame, text="Sec:").grid(row=1, column=4, padx=2, pady=(5, 0))
        second_spin = tk.Spinbox(picker_frame, from_=0, to=59, width=4, textvariable=second_var, command=self.update_formatted_dates)
        second_spin.grid(row=1, column=5, padx=2, pady=(5, 0))
        
        # Bind changes
        def update_wrapper(*args):
            self.update_formatted_dates()
        
        for var in [year_var, month_var, day_var, hour_var, minute_var, second_var]:
            try:
                # Python 3.7+
                var.trace_add("write", update_wrapper)
            except AttributeError:
                # Python 3.6 and earlier
                var.trace("w", update_wrapper)
        
        return picker_frame
        
    def setup_ui(self):
        # Main frame
        main_frame = ttk.Frame(self.root, padding="20")
        main_frame.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))
        
        # Title
        title_label = ttk.Label(main_frame, text="Fetch All Transactions (Manual)", font=("Arial", 14, "bold"))
        title_label.grid(row=0, column=0, columnspan=2, pady=(0, 20))
        
        # From date picker
        self.create_date_picker(
            main_frame, 1, "From Date & Time:",
            self.from_year, self.from_month, self.from_day,
            self.from_hour, self.from_minute, self.from_second
        )
        
        # From date formatted display (read-only)
        ttk.Label(main_frame, text="Formatted:").grid(row=2, column=0, sticky=tk.W, pady=2)
        from_formatted = ttk.Entry(main_frame, textvariable=self.from_date_var, width=30, state="readonly")
        from_formatted.grid(row=2, column=1, sticky=tk.W, padx=10, pady=2)
        
        # To date picker
        self.create_date_picker(
            main_frame, 3, "To Date & Time:",
            self.to_year, self.to_month, self.to_day,
            self.to_hour, self.to_minute, self.to_second
        )
        
        # To date formatted display (read-only)
        ttk.Label(main_frame, text="Formatted:").grid(row=4, column=0, sticky=tk.W, pady=2)
        to_formatted = ttk.Entry(main_frame, textvariable=self.to_date_var, width=30, state="readonly")
        to_formatted.grid(row=4, column=1, sticky=tk.W, padx=10, pady=2)
        
        # Range validation info
        self.range_info_var = tk.StringVar()
        self.range_info_var.set("Select dates to see range validation")
        self.range_info_label = ttk.Label(
            main_frame,
            textvariable=self.range_info_var,
            font=("Arial", 9)
        )
        self.range_info_label.grid(row=5, column=0, columnspan=2, pady=10)
        
        # API limit info
        limit_info = ttk.Label(
            main_frame,
            text="API Limit: Maximum date range is 7 days\nFetches ALL transaction types (SWAP, DEPOSIT, WITHDRAWAL excluded)\nTRADE, COMMISSION, BONUS, ADJUSTMENT, etc.",
            font=("Arial", 9),
            foreground="gray",
            justify=tk.CENTER
        )
        limit_info.grid(row=6, column=0, columnspan=2, pady=5)
        
        # Buttons frame
        button_frame = ttk.Frame(main_frame)
        button_frame.grid(row=7, column=0, columnspan=2, pady=20)
        
        # Fetch button
        self.fetch_button = ttk.Button(button_frame, text="Fetch All Transactions", command=self.fetch_data, width=15)
        self.fetch_button.pack(side=tk.LEFT, padx=5)
        
        # OK/Close button
        ok_button = ttk.Button(button_frame, text="OK", command=self.close_app, width=15)
        ok_button.pack(side=tk.LEFT, padx=5)
        
    def validate_dates(self) -> bool:
        """Validate date inputs and enforce 7-day limit."""
        try:
            from_dt = self.get_from_datetime()
            to_dt = self.get_to_datetime()
            
            if to_dt < from_dt:
                messagebox.showerror("Error", "To date must be after From date")
                return False
            
            # Check date range (max 7 days = 604800 seconds)
            diff_seconds = (to_dt - from_dt).total_seconds()
            diff_days = diff_seconds / 86400
            
            if diff_days > 7:  # More than 7 days
                # Auto-adjust to exactly 7 days from from_date
                to_dt = from_dt + timedelta(days=7)
                self.set_to_date(to_dt)
                self.update_formatted_dates()
                messagebox.showwarning(
                    "Date Range Adjusted",
                    f"Date range exceeded 7 day limit.\n"
                    f"Automatically adjusted to:\n"
                    f"From: {from_dt.strftime('%Y-%m-%dT%H:%M:%S')}\n"
                    f"To: {to_dt.strftime('%Y-%m-%dT%H:%M:%S')}"
                )
            
            return True
            
        except ValueError as exc:
            messagebox.showerror("Error", f"Invalid date values: {exc}")
            return False
        except Exception as exc:
            messagebox.showerror("Error", f"Error validating dates: {exc}")
            return False
    
    def fetch_data(self):
        """Fetch all transactions for all accounts."""
        if not self.validate_dates():
            return
        
        from_date_str = self.from_date_var.get().strip()
        to_date_str = self.to_date_var.get().strip()
        
        # Disable fetch button during operation
        self.fetch_button.config(state="disabled")
        
        try:
            print("\n" + "=" * 80)
            print("Starting All Transactions Fetch (Manual)")
            print("=" * 80)
            print(f"Date Range: {from_date_str} to {to_date_str}")
            print("")
            
            # Load accounts
            print("Loading accounts from API...")
            accounts = load_accounts_from_api()
            
            if not accounts:
                print("❌ No accounts found")
                messagebox.showerror("Error", "No accounts found")
                return
            
            print(f"✅ Loaded {len(accounts)} accounts")
            print("")
            
            successful = 0
            failed = 0
            combined_sql_lines = []
            combined_sql_lines.append("-- Combined SQL INSERT statements for trades table")
            combined_sql_lines.append(f"-- Date Range: {from_date_str} to {to_date_str}")
            combined_sql_lines.append(f"-- Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
            combined_sql_lines.append("")
            combined_sql_lines.append("-- Rules:")
            combined_sql_lines.append("--   price = NULL (not provided by API)")
            combined_sql_lines.append("--   pnl = sum of all trades within that day (same date_closed)")
            combined_sql_lines.append("--   closed_positions = count of all trades within the same ticker and date")
            combined_sql_lines.append("")
            
            # Process each account
            for account_name, account_config in accounts.items():
                if not account_config.get("enabled", True):
                    print(f"[{account_name}] ⏭️ Account disabled, skipping")
                    continue
                
                print(f"[{account_name}] Processing...")
                
                try:
                    # Create API instance and login
                    api = CapitalComAPI(
                        account_config["api_key"],
                        account_config["identifier"],
                        account_config["password"],
                        account_config.get("demo", False),
                        account_name=account_name
                    )
                    
                    if not api.login():
                        print(f"[{account_name}] ❌ Login failed")
                        failed += 1
                        continue
                    
                    # Fetch all transactions (no type filter)
                    transactions = fetch_all_transactions(api, from_date_str, to_date_str, account_name)
                    
                    if transactions:
                        # Format and save to file
                        content = format_transaction_for_file(transactions, account_name, account_config)
                        filepath = save_to_file(content, account_name, from_date_str, to_date_str)
                        
                        if filepath:
                            # Count by type (check both 'type' and 'transactionType' fields)
                            type_counts = {}
                            for tx in transactions:
                                tx_type = tx.get('type') or tx.get('transactionType', 'UNKNOWN')
                                type_counts[tx_type] = type_counts.get(tx_type, 0) + 1
                            
                            type_summary = ", ".join([f"{k}: {v}" for k, v in sorted(type_counts.items())])
                            print(f"[{account_name}] ✅ Success - Saved {len(transactions)} transactions ({type_summary})")
                            
                            # Generate and save SQL for trades
                            account_id = account_config.get('id')
                            if account_id:
                                sql_content = generate_trades_sql(transactions, account_id, account_name, from_date_str, to_date_str)
                                if sql_content:
                                    sql_filepath = save_sql_file(sql_content, account_name, from_date_str, to_date_str, combined_sql_lines)
                                    if sql_filepath:
                                        print(f"[{account_name}] ✅ SQL file generated: {sql_filepath}")
                            
                            successful += 1
                        else:
                            print(f"[{account_name}] ❌ Failed to save file")
                            failed += 1
                    else:
                        print(f"[{account_name}] ⚠️ No transactions found")
                        successful += 1  # Not a failure, just no data
                    
                except Exception as exc:
                    print(f"[{account_name}] ❌ Error: {exc}")
                    failed += 1
                
                print("")
            
            # Save combined SQL file
            if combined_sql_lines and len(combined_sql_lines) > 10:  # More than just header
                try:
                    # Extract date from from_date for combined filename
                    try:
                        if 'T' in from_date_str:
                            date_part = from_date_str.split('T')[0]
                        else:
                            date_part = from_date_str[:10]
                    except:
                        date_part = from_date_str.replace(':', '-').replace('T', '_')[:10]
                    
                    combined_filename = f"COMBINED_ALL_ACCOUNTS_{date_part}.sql"
                    combined_filepath = os.path.join(SQL_OUTPUT_DIR, combined_filename)
                    
                    with open(combined_filepath, 'w', encoding='utf-8') as f:
                        f.write("\n".join(combined_sql_lines))
                    logger.info(f"✅ Saved combined SQL to: {combined_filepath}")
                    print(f"✅ Combined SQL file generated: {combined_filepath}")
                except Exception as exc:
                    logger.error(f"❌ Failed to save combined SQL file: {exc}")
                    print(f"⚠️ Failed to save combined SQL file: {exc}")
            
            # Summary
            print("=" * 80)
            print(f"Summary: {successful} successful, {failed} failed")
            print(f"Output directory: {OUTPUT_DIR}")
            print(f"SQL directory: {SQL_OUTPUT_DIR}")
            print("=" * 80)
            print("")
            
            messagebox.showinfo(
                "Complete",
                f"Fetch complete!\n\nSuccessful: {successful}\nFailed: {failed}\n\nFiles saved to:\n{OUTPUT_DIR}\n\nSQL files saved to:\n{SQL_OUTPUT_DIR}"
            )
            
        except Exception as exc:
            print(f"❌ Fatal error: {exc}")
            logger.exception("Fatal error in fetch_data")
            messagebox.showerror("Error", f"Fatal error: {exc}")
        
        finally:
            # Re-enable fetch button
            self.fetch_button.config(state="normal")
    
    def close_app(self):
        """Close the application."""
        self.root.quit()
        self.root.destroy()


def main():
    """Main entry point."""
    root = tk.Tk()
    app = AllTransactionsFetcherGUI(root)
    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        logger.critical(f"💥 Fatal error: {exc}", exc_info=True)
        print(f"💥 Fatal error: {exc}")
        sys.exit(1)
