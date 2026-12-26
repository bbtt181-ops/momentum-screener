"""
Watchlist Monitor -- an additive layer around the existing Momentum
Scanner. See docs/WATCHLIST_MONITOR.md for full documentation.

This package does not import anything from patterns/ or scoring/ directly,
and never recomputes First Leg / VCP / Higher Low / Resistance / Ideal
Entry / Stop / Setup Score / breakout logic -- it only reads those values
from scan result dicts already produced by scanner.py.
"""

# NOTE: run_monitor is intentionally NOT imported here. It pulls in the
# data providers (yfinance/requests), which pulls in a network-capable
# dependency chain that lifecycle/model/state-store unit tests should
# never need just to import the package. Import it explicitly where
# needed: `from watchlist_monitor.run_monitor import run_once, main`.
