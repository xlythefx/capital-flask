"""Shared helpers for Capital.com → DB position snapshots (sync_positions.php)."""

from typing import Any, Dict, List


def positions_by_asset_to_sync_rows(positions_by_asset: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Flatten positions_by_asset (per-ticker counts + parallel lists) into rows for sync_positions.php.

    Each row: ticker, deal_id (str, may be ""), price, unrealized_pnl.
    """
    rows: List[Dict[str, Any]] = []
    for ticker, position_data in positions_by_asset.items():
        ticker_key = str(ticker).strip().upper()
        if not ticker_key:
            continue

        if isinstance(position_data, int):
            count = position_data
            prices = [0.0] * count
            pnls = [0.0] * count
            deal_ids: list = [None] * count
        elif isinstance(position_data, dict):
            count = int(position_data.get("count", 0) or 0)
            prices = list(position_data.get("prices") or [0.0] * count)
            pnls = list(position_data.get("pnls") or [0.0] * count)
            deal_ids = list(position_data.get("deal_ids") or [])
            while len(prices) < count:
                prices.append(0.0)
            while len(pnls) < count:
                pnls.append(0.0)
            while len(deal_ids) < count:
                deal_ids.append(None)
        else:
            continue

        for i in range(count):
            entry_price = float(prices[i] if i < len(prices) else 0.0)
            position_pnl = float(pnls[i] if i < len(pnls) else 0.0)
            did = deal_ids[i] if i < len(deal_ids) else None
            if isinstance(did, str):
                did = did.strip() or ""
            elif did is not None:
                did = str(did).strip()
            else:
                did = ""
            rows.append(
                {
                    "ticker": ticker_key,
                    "deal_id": did,
                    "price": entry_price,
                    "unrealized_pnl": position_pnl,
                }
            )
    return rows
