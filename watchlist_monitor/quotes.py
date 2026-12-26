"""
Live quote fetching for the Watchlist Monitor.

Dispatches to the SAME data provider the scanner itself is configured to
use (`ScreenerConfig.data_provider`) via the new, purely-additive
`fetch_live_quotes_batch()` functions added to data/provider_yfinance.py
and data/provider_eodhd.py -- no independent/duplicate market-data
integration is introduced here.
"""

from __future__ import annotations

from data import provider_yfinance, provider_eodhd


def fetch_quotes(tickers: list[str], scanner_cfg) -> dict[str, float | None]:
    """Returns {ticker: last_price_or_None}. Never raises -- see the two provider functions."""
    if not tickers:
        return {}
    if getattr(scanner_cfg, "data_provider", "yfinance") == "eodhd":
        return provider_eodhd.fetch_live_quotes_batch(tickers, scanner_cfg)
    return provider_yfinance.fetch_live_quotes_batch(tickers)
