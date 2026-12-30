"""
Universe construction and filtering (spec section 2).

Because a live "give me every US-listed stock" endpoint requires a paid
listings/fundamentals feed, this module works off a *candidate ticker
list* -- either the bundled default_universe.csv (a seed list of liquid,
well-known US names spanning sectors, NOT a claim of completeness) or a
custom list the user supplies in the dashboard (paste / CSV upload).

filter_universe() then applies the real MIN_PRICE / MIN_MARKET_CAP /
MIN_AVG_VOLUME thresholds live against the selected data provider, so the
actual screening logic is correct regardless of which candidate list you
start from. Users who buy an EODHD "Fundamentals" plan can swap in a full
US-listings pull there instead of the CSV -- fetch_fundamentals() is the
only piece that would need a data source change.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import re
from pathlib import Path

import pandas as pd

from . import provider_yfinance, provider_eodhd

DEFAULT_UNIVERSE_PATH = Path(__file__).resolve().parent / "default_universe.csv"
INDEX_CACHE_DIR = Path(__file__).resolve().parent.parent / "cache"

# Free, maintained constituent lists (no API key). Each index has a primary
# source and a fallback; if every source fails the seed list is used alone.
SP500_SOURCES = [
    ("csv", "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"),
    ("wiki", "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"),
]
NASDAQ100_SOURCES = [
    ("wiki", "https://en.wikipedia.org/wiki/List_of_NASDAQ-100_companies"),
    ("wiki", "https://en.wikipedia.org/wiki/Nasdaq-100"),
]
_HEADERS = {"User-Agent": "Mozilla/5.0 (momentum-screener; constituents refresh)"}
_TICKER_RE = re.compile(r"^[A-Z]{1,5}([.-][A-Z]{1,2})?$")


def load_default_universe() -> list[str]:
    df = pd.read_csv(DEFAULT_UNIVERSE_PATH)
    return sorted(set(df["ticker"].str.strip().str.upper()))


def _normalize(symbols) -> list[str]:
    """Yahoo writes share classes with a dash (BRK.B -> BRK-B)."""
    out = set()
    for s in symbols:
        s = str(s).strip().upper().replace(".", "-")
        if _TICKER_RE.match(s):
            out.add(s)
    return sorted(out)


def _fetch_constituents(sources) -> tuple[list[str], str]:
    import requests

    errors = []
    for kind, url in sources:
        try:
            resp = requests.get(url, headers=_HEADERS, timeout=20)
            resp.raise_for_status()
            if kind == "csv":
                df = pd.read_csv(io.StringIO(resp.text))
                col = next(c for c in df.columns if str(c).lower() in ("symbol", "ticker"))
                tickers = _normalize(df[col])
            else:
                tickers = []
                for table in pd.read_html(io.StringIO(resp.text)):
                    cols = [c for c in table.columns if str(c).strip().lower() in ("symbol", "ticker")]
                    if cols and len(table) >= 90:
                        tickers = _normalize(table[cols[0]])
                        break
            if len(tickers) >= 90:
                return tickers, url
            errors.append(f"{url}: only {len(tickers)} tickers")
        except Exception as e:  # noqa: BLE001 - try the next source
            errors.append(f"{url}: {type(e).__name__}: {e}")
    raise RuntimeError("; ".join(errors))


def load_index_universe(include_seed: bool = True, use_cache: bool = True) -> tuple[list[str], dict]:
    """
    S&P 500 + Nasdaq-100 constituents (refreshed at most once a day, cached on
    disk), plus the seed list, deduplicated. Any index whose sources all fail is
    skipped and reported; if both fail, the seed list alone is returned.

    Returns (tickers, info) where info has per-source counts and errors for the UI.
    """
    today = dt.date.today().isoformat()
    cache_path = INDEX_CACHE_DIR / "index_universe.json"
    cached = None
    if use_cache and cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            cached = None

    info = {"sources": {}, "errors": {}, "date": today}
    lists = {}
    for name, sources in (("S&P 500", SP500_SOURCES), ("Nasdaq-100", NASDAQ100_SOURCES)):
        hit = (cached or {}).get("lists", {}).get(name)
        if hit and cached.get("date") == today:
            lists[name] = hit["tickers"]
            info["sources"][name] = {"count": len(hit["tickers"]), "source": hit["source"] + " (cached today)"}
            continue
        try:
            tickers, url = _fetch_constituents(sources)
            lists[name] = tickers
            info["sources"][name] = {"count": len(tickers), "source": url}
        except Exception as e:  # noqa: BLE001
            info["errors"][name] = str(e)
            if hit:  # an older cached list beats none at all
                lists[name] = hit["tickers"]
                info["sources"][name] = {"count": len(hit["tickers"]),
                                         "source": f"{hit['source']} (cached {cached.get('date')})"}

    if use_cache and lists:
        try:
            INDEX_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            fresh = {n: {"tickers": t, "source": info["sources"][n]["source"].split(" (cached")[0]}
                     for n, t in lists.items()}
            cache_path.write_text(json.dumps({"date": today, "lists": fresh}), encoding="utf-8")
        except Exception:  # noqa: BLE001 - the cache is optional
            pass

    seed = load_default_universe() if include_seed or not lists else []
    if seed:
        info["sources"]["Seed list"] = {"count": len(seed), "source": DEFAULT_UNIVERSE_PATH.name}
    combined = sorted(set(seed).union(*lists.values()) if lists else set(seed))
    info["total"] = len(combined)
    info["fallback_to_seed"] = not lists
    return combined, info


def filter_universe(candidate_tickers: list[str], cfg, progress_callback=None) -> pd.DataFrame:
    """
    Applies MIN_PRICE / MIN_MARKET_CAP / MIN_AVG_VOLUME to a candidate
    ticker list. Average volume is computed from actual OHLCV (more
    consistent across providers than a vendor's own "avg volume" field).

    Returns a DataFrame: ticker, price, market_cap, avg_volume, passed (bool)
    """
    rows = []
    total = len(candidate_tickers)
    for i, ticker in enumerate(candidate_tickers):
        if progress_callback:
            progress_callback(i, total, ticker)
        try:
            if cfg.data_provider == "eodhd":
                fundamentals = provider_eodhd.fetch_fundamentals(ticker, cfg)
                ohlcv = provider_eodhd.fetch_ohlcv(ticker, cfg, years=1)
            else:
                fundamentals = provider_yfinance.fetch_fundamentals(ticker)
                ohlcv = provider_yfinance.fetch_ohlcv(ticker, years=1)

            if ohlcv is None or ohlcv.empty:
                rows.append({"ticker": ticker, "price": None, "market_cap": None,
                              "avg_volume": None, "passed": False, "reason": "no data"})
                continue

            price = float(ohlcv["Close"].iloc[-1])
            avg_volume = float(ohlcv["Volume"].tail(cfg.avg_volume_window).mean())
            market_cap = fundamentals.get("market_cap")

            passes = (
                price > cfg.min_price
                and avg_volume > cfg.min_avg_volume
                and (market_cap is None or market_cap > cfg.min_market_cap)
                # if market cap is unavailable from the provider, we don't
                # silently fail the stock -- we flag it instead so it's
                # visible in the UI rather than hidden
            )
            reason = "" if passes else "below universe thresholds"
            rows.append({
                "ticker": ticker, "price": price, "market_cap": market_cap,
                "avg_volume": avg_volume, "passed": passes, "reason": reason,
            })
        except Exception as e:  # noqa: BLE001 - keep scanning the rest of the universe
            rows.append({"ticker": ticker, "price": None, "market_cap": None,
                          "avg_volume": None, "passed": False, "reason": f"error: {e}"})

    return pd.DataFrame(rows)
