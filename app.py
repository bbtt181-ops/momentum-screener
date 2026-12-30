"""
Momentum First-Leg Breakout Screener -- Streamlit Dashboard.

Run with:  streamlit run app.py

Layout:
  Sidebar   -> Universe + all configurable parameters (spec section 29), data provider selection, SCAN button
  Tab 1     -> Scanner: results table (section 22), click a row for Stock Detail (23) + Chart (24) + WHY (25)
  Tab 2     -> A+ Setups summary (section 33)
  Tab 3     -> Watchlist (READY): results whose Status is READY (approaching Resistance, not broken out
               yet). A REJECT grade is never READY (scoring/grade_rules.py), so this list only holds
               setups that pass the hard rules and the grade floor.
  Tab 4     -> Track record: forward returns of past A+/A/B results (track_record.py)
  Tab 5     -> מחשבון סוחר על PRO
  Tab 6     -> Methodology (section 30) -- the exact formulas/thresholds currently configured

The last scan (from this dashboard's own SCAN button, or from the local scheduled daily_scan.py run)
is cached to disk via scan_cache.py, so reopening the dashboard in a new tab/session shows that last
scan instead of an empty screen -- see main()'s startup block below.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections import Counter
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots

import data_guard
import notify
import scan_cache
import scanner
import track_record
from config import ScreenerConfig
from data import universe as universe_mod
from scanner import scan_universe
from scoring import grade_rules
from trading_calc_pro_tab import render_trading_calc_pro

st.set_page_config(page_title="Momentum First-Leg Screener", layout="wide")

STATUS_COLOR = {
    "BREAKOUT": "#16a34a",
    "READY": "#2563eb",
    "WATCH": "#a16207",
    "EXTENDED": "#ea580c",
    "REJECTED": "#6b7280",
}
GRADE_ORDER = {"A+": 0, "A": 1, "B": 2, "C": 3, "REJECT": 4}
ALL_GRADES = list(GRADE_ORDER)
IL_TZ = ZoneInfo("Asia/Jerusalem")
NY_TZ = ZoneInfo("America/New_York")
# Hebrew tab title: wrapped in a right-to-left isolate (U+2067 ... U+2069) so "PRO" stays
# at the end of the Hebrew text instead of jumping to the wrong side in the LTR tab bar.
CALC_TAB_TITLE = "\u2067מחשבון סוחר על PRO\u2069"

# Results table: the default view keeps only the columns needed to decide (fits a phone
# screen); everything else is one click away in "More columns".
DEFAULT_COLUMNS = ["Ticker", "Score", "Grade", "Status", "Price", "Dist %", "Risk %"]
EXTRA_COLUMNS = ["Resistance", "Ideal Entry", "Stop", "Cons. Days", "RS 3M %", "RS 6M %", "RS 12M %", "RS Score"]
UNIVERSE_SOURCES = ["S&P 500 + Nasdaq-100 + seed list", "Seed list only", "Paste tickers", "Upload CSV"]


# ---------------------------------------------------------------------------
# Sidebar -- configuration (spec section 29: nothing here is hard-coded)
# ---------------------------------------------------------------------------

def build_sidebar_config() -> ScreenerConfig:
    st.sidebar.title("⚙️ Configuration")

    cfg = ScreenerConfig()

    with st.sidebar.expander("Data Provider", expanded=True):
        cfg.data_provider = st.selectbox("Provider", ["yfinance", "eodhd"], index=0,
                                          help="yfinance = free/unofficial, good for prototyping. "
                                               "eodhd = paid, higher reliability, needs an API key.")
        if cfg.data_provider == "eodhd":
            cfg.eodhd_api_key = st.text_input("EODHD API key", type="password")

    with st.sidebar.expander("Universe (section 2)", expanded=True):
        cfg.min_price = st.number_input("MIN_PRICE ($)", value=cfg.min_price, step=1.0)
        cfg.min_market_cap = st.number_input("MIN_MARKET_CAP ($)", value=float(cfg.min_market_cap), step=50_000_000.0, format="%.0f")
        cfg.min_avg_volume = st.number_input("MIN_AVG_VOLUME", value=float(cfg.min_avg_volume), step=50_000.0, format="%.0f")

    with st.sidebar.expander("EMA Structure (section 5)"):
        cfg.ema_fast = st.number_input("EMA_FAST", value=cfg.ema_fast, min_value=2, max_value=50)
        cfg.ema_mid = st.number_input("EMA_MID", value=cfg.ema_mid, min_value=5, max_value=100)
        cfg.ema_slow = st.number_input("EMA_SLOW", value=cfg.ema_slow, min_value=10, max_value=200)
        cfg.weekly_ema_fast = st.number_input("WEEKLY_EMA_FAST", value=cfg.weekly_ema_fast, min_value=2, max_value=30)
        cfg.weekly_ema_slow = st.number_input("WEEKLY_EMA_SLOW", value=cfg.weekly_ema_slow, min_value=2, max_value=30)

    with st.sidebar.expander("Consolidation (sections 7-10)"):
        cfg.min_consolidation_days = st.number_input("MIN_CONSOLIDATION_DAYS", value=cfg.min_consolidation_days, min_value=3, max_value=60)
        cfg.ema_pullback_tolerance_pct = st.slider("EMA pullback tolerance %", 0.0, 5.0, cfg.ema_pullback_tolerance_pct * 100, 0.25) / 100
        cfg.ema20_close_violation_pct = st.slider("EMA20 'meaningful close' tolerance %", 0.0, 5.0, cfg.ema20_close_violation_pct * 100, 0.25) / 100
        cfg.ema20_max_violation_days = st.number_input("Max tolerated EMA20 violations (days)", value=cfg.ema20_max_violation_days, min_value=0, max_value=10)
        cfg.higher_low_min_gap_pct = st.slider("Higher Low min gap %", 0.0, 5.0, cfg.higher_low_min_gap_pct * 100, 0.25) / 100

    with st.sidebar.expander("Breakout (section 14)"):
        cfg.max_breakout_atr = st.slider("MAX_BREAKOUT_ATR", 0.5, 6.0, cfg.max_breakout_atr, 0.1)
        cfg.clv_threshold = st.slider("CLV_THRESHOLD", 0.0, 1.0, cfg.clv_threshold, 0.01)
        cfg.upper_wick_max_pct = st.slider("Max upper wick %", 0.0, 1.0, cfg.upper_wick_max_pct, 0.05)

    with st.sidebar.expander("Entry / Stop (sections 17-19)"):
        cfg.entry_buffer_pct = st.slider("ENTRY_BUFFER %", 0.0, 2.0, cfg.entry_buffer_pct * 100, 0.05) / 100
        cfg.max_extension_atr = st.slider("Max extension (ATR) before EXTENDED", 0.2, 5.0, cfg.max_extension_atr, 0.1)
        cfg.atr_stop_multiplier = st.slider("ATR_STOP_MULTIPLIER", 0.0, 2.0, cfg.atr_stop_multiplier, 0.1)
        cfg.max_stop_percent = st.slider("MAX_STOP_PERCENT", 1.0, 25.0, cfg.max_stop_percent, 0.5)

    with st.sidebar.expander("Setup Score weights (section 20)"):
        st.caption("Must relatively sum to 100 -- normalized automatically if they don't.")
        for key in list(cfg.setup_score_weights.keys()):
            cfg.setup_score_weights[key] = st.number_input(
                key, value=float(cfg.setup_score_weights[key]), min_value=0.0, max_value=100.0, step=0.1,
                format="%.1f", key=f"ssw_{key}")

    with st.sidebar.expander("Relative Strength vs SPY"):
        cfg.rs_hard_filter = st.checkbox("Hard filter: RS 6-month > 0", value=cfg.rs_hard_filter,
                                         help="On = a stock that lagged SPY over the last 6 months gets grade "
                                              "REJECT. Off (default) = RS only counts in the score.")

    with st.sidebar.expander("Data history"):
        cfg.daily_history_years = st.number_input("Daily history (years)", value=cfg.daily_history_years, min_value=1, max_value=10)

    with st.sidebar.expander("Email alerts"):
        cfg.enable_email_alerts = st.checkbox("Email me after SCAN if a matching grade is found",
                                               value=cfg.enable_email_alerts)
        cfg.email_alert_grades = st.multiselect("Alert on grades", ["A+", "A", "B", "C"],
                                                 default=cfg.email_alert_grades)
        if cfg.enable_email_alerts:
            try:
                _recipient = st.secrets["email"]["recipient_address"]
                _has_secrets = bool(st.secrets["email"]["sender_address"]) and \
                    bool(st.secrets["email"]["app_password"]) and bool(_recipient)
            except Exception:
                _has_secrets = False
                _recipient = None
            if _has_secrets:
                st.caption(f"✓ Email secrets configured -- alerts go to {_recipient}.")
            else:
                st.caption("⚠ No [email] secrets set yet -- see README 'Email alerts' section. "
                           "Alerts will silently no-op until configured.")

    return cfg


@st.cache_data(ttl=6 * 3600, show_spinner="Loading S&P 500 + Nasdaq-100 constituents...")
def _index_universe() -> tuple[list[str], dict]:
    return universe_mod.load_index_universe(include_seed=True)


def build_ticker_universe() -> list[str]:
    st.sidebar.divider()
    st.sidebar.subheader("Universe source")
    source = st.sidebar.radio("Tickers to scan", UNIVERSE_SOURCES, index=0)
    info = None

    if source == UNIVERSE_SOURCES[0]:
        tickers, info = _index_universe()
        parts = [f"{name} {v['count']}" for name, v in info["sources"].items()]
        st.sidebar.caption(f"**{len(tickers)} tickers** (deduplicated): " + " + ".join(parts) + ".")
        for name, err in info.get("errors", {}).items():
            st.sidebar.warning(f"{name} list could not be refreshed -- " + (
                "using the last saved copy." if name in info["sources"] else "skipped.") + f"\n\n{err[:200]}")
        if info.get("fallback_to_seed"):
            st.sidebar.warning("Both index lists failed -- scanning the seed list only.")
    elif source == UNIVERSE_SOURCES[1]:
        tickers = universe_mod.load_default_universe()
        st.sidebar.caption(f"{len(tickers)} seed tickers (a hand-picked list, not the full market).")
    elif source == "Paste tickers":
        text = st.sidebar.text_area("Tickers (comma or newline separated)", "AAPL, NVDA, MSFT")
        tickers = sorted(set(t.strip().upper() for t in text.replace("\n", ",").split(",") if t.strip()))
    else:
        file = st.sidebar.file_uploader("CSV with a 'ticker' column", type=["csv"])
        if file is not None:
            df = pd.read_csv(file)
            col = "ticker" if "ticker" in df.columns else df.columns[0]
            tickers = sorted(set(df[col].astype(str).str.strip().str.upper()))
        else:
            tickers = []

    st.session_state["universe_label"] = (f"{source} ({len(tickers)} tickers)")
    return tickers


# ---------------------------------------------------------------------------
# Chart (section 24)
# ---------------------------------------------------------------------------

def render_chart(result: dict):
    df = result["daily_df"].tail(180)
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.75, 0.25], vertical_spacing=0.03)

    fig.add_trace(go.Candlestick(x=df.index, open=df["Open"], high=df["High"], low=df["Low"], close=df["Close"],
                                  name="Price"), row=1, col=1)
    fig.add_trace(go.Scatter(x=df.index, y=df["EMA_fast"], line=dict(width=1, color="#2563eb"), name="EMA8"), row=1, col=1)
    fig.add_trace(go.Scatter(x=df.index, y=df["EMA_mid"], line=dict(width=1, color="#f59e0b"), name="EMA20"), row=1, col=1)
    fig.add_trace(go.Scatter(x=df.index, y=df["EMA_slow"], line=dict(width=1, color="#dc2626"), name="EMA50"), row=1, col=1)

    # Resistance and Ideal Entry are often only a fraction of a percent apart (Ideal Entry =
    # Resistance + small buffer), so their default right-edge labels land on top of each other and
    # become unreadable. Each line gets the price value in its label plus a distinct vertical pixel
    # offset (yshift) so the three labels always stack instead of overlapping, regardless of how
    # close the underlying prices are.
    if result.get("resistance"):
        fig.add_hline(y=result["resistance"], line=dict(color="#7c3aed", dash="dash"), row=1, col=1,
                       annotation_text=f"RESISTANCE ${result['resistance']:.2f}",
                       annotation_position="top right",
                       annotation_font_size=11, annotation_font_color="#7c3aed",
                       annotation_yshift=22)
    if result.get("ideal_entry"):
        fig.add_hline(y=result["ideal_entry"], line=dict(color="#16a34a", dash="dot"), row=1, col=1,
                       annotation_text=f"IDEAL ENTRY ${result['ideal_entry']:.2f}",
                       annotation_position="top right",
                       annotation_font_size=11, annotation_font_color="#16a34a",
                       annotation_yshift=4)
    if result.get("stop"):
        fig.add_hline(y=result["stop"], line=dict(color="#dc2626", dash="dot"), row=1, col=1,
                       annotation_text=f"STOP ${result['stop']:.2f}",
                       annotation_position="bottom right",
                       annotation_font_size=11, annotation_font_color="#dc2626",
                       annotation_yshift=-4)

    fl = result.get("first_leg", {})
    if fl.get("date") is not None and fl["date"] in df.index:
        fig.add_vline(x=fl["date"], line=dict(color="#2563eb", dash="dash"), row=1, col=1,
                       annotation_text="FIRST LEG")

    cons = result.get("consolidation", {})
    if cons.get("start_date") is not None and cons.get("end_date") is not None:
        fig.add_vrect(x0=cons["start_date"], x1=cons["end_date"], fillcolor="#fde68a", opacity=0.25,
                       line_width=0, row=1, col=1, annotation_text="CONSOLIDATION")
    if cons.get("higher_low_price") and cons.get("higher_low_date") in df.index:
        fig.add_trace(go.Scatter(x=[cons["higher_low_date"]], y=[cons["higher_low_price"]],
                                  mode="markers+text", marker=dict(color="#16a34a", size=10, symbol="triangle-up"),
                                  text=["Higher Low"], textposition="bottom center", name="Higher Low"), row=1, col=1)

    fig.add_trace(go.Bar(x=df.index, y=df["Volume"], name="Volume", marker_color="#94a3b8"), row=2, col=1)

    fig.update_layout(height=650, xaxis_rangeslider_visible=False, margin=dict(l=10, r=10, t=30, b=10),
                       legend=dict(orientation="h"))
    st.plotly_chart(fig, use_container_width=True)


# ---------------------------------------------------------------------------
# Stock detail (section 23) + WHY (section 25) + DO NOT CHASE (26)
# ---------------------------------------------------------------------------

def render_stock_detail(result: dict):
    st.subheader(f"{result['ticker']} -- {result['status']}  |  Setup Score {result['setup_score']} ({result['grade']})")

    if result["status"] == "EXTENDED":
        st.warning(f"**EXTENDED — DO NOT CHASE**  \nIdeal Entry: ${result['ideal_entry']:.2f}  |  "
                    f"Current Price: ${result['price']:.2f}  |  Distance: {result['distance_to_entry_pct']*100:+.2f}%")
    if result.get("stop_too_wide"):
        st.error(f"**DO NOT TRADE — STOP TOO WIDE**  \nStructural stop implies {result['stop_pct']:.1f}% risk, "
                  f"above MAX_STOP_PERCENT.")

    col1, col2, col3, col4 = st.columns(4)
    with col1:
        st.markdown("**Setup**")
        st.write(f"Setup Score: {result['setup_score']} ({result['grade']})")
        st.write(f"Status: {result['status']}")
        st.write(f"First Leg Date: {result['first_leg']['date']}")
        st.write(f"Consolidation Start: {result['consolidation']['start_date']}")
        st.write(f"Consolidation Days: {result['consolidation']['days']}")
    with col2:
        st.markdown("**Technical**")
        st.write(f"EMA8: {result['ema8']:.2f}")
        st.write(f"EMA20: {result['ema20']:.2f}")
        st.write(f"EMA50: {result['ema50']:.2f}")
        st.write(f"Weekly EMA8: {result['weekly_ema8']:.2f}" if result['weekly_ema8'] else "Weekly EMA8: n/a")
        st.write(f"Weekly EMA10: {result['weekly_ema10']:.2f}" if result['weekly_ema10'] else "Weekly EMA10: n/a")
        st.write(f"ATR20: {result['atr']:.2f}" if result['atr'] else "ATR20: n/a")
        st.write(f"ADR20: {result['adr']:.2f}%" if result['adr'] else "ADR20: n/a")
        st.write(f"Relative Volume: {result['volume']['RelativeVolume']:.2f}x")
    with col3:
        st.markdown("**Pattern**")
        st.write(f"First Leg Score: {result['first_leg']['score']:.0f}")
        st.write(f"EMA Expansion Score: {result['ema_expansion_score']:.0f}")
        st.write(f"CML Score: {result['cml_score']:.0f} ({'GREEN' if result['cml_green'] else 'NOT GREEN'})")
        st.write(f"VCP Score: {result['vcp']['VCPScore']:.0f}")
        st.write(f"Higher Low: {'YES' if result['consolidation']['higher_low'] else 'NO'}")
        st.write(f"Resistance: ${result['resistance']:.2f}" if result['resistance'] else "Resistance: n/a")
        st.write(f"Resistance Strength: {result['resistance_strength']}")
    with col4:
        st.markdown("**Trade Levels**")
        st.write(f"Ideal Entry: ${result['ideal_entry']:.2f}" if result['ideal_entry'] else "Ideal Entry: n/a")
        st.write(f"Recommended Stop: ${result['stop']:.2f}" if result['stop'] else "Stop: n/a")
        st.write(f"Stop %: {result['stop_pct']:.2f}%" if result['stop_pct'] else "Stop %: n/a")
        st.write(f"Risk/Share: ${result['risk_per_share']:.2f}" if result['risk_per_share'] else "Risk/Share: n/a")
        st.write(f"Stop Method: {result['stop_method']}")
        st.write(f"Entry Quality: {result['components']['entry_quality']:.0f}")

    render_chart(result)

    st.markdown("#### WHY " + ("THIS STOCK PASSED" if result["explanation"]["passed"] else "REJECTED"))
    for line in result["explanation"]["reasons"]:
        st.write(line)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def results_to_table(results: list[dict]) -> pd.DataFrame:
    """Scored stocks only (skipped tickers are listed separately with their reason)."""
    rows = []
    for r in results:
        if not r.get("ok"):
            continue
        rs = r.get("rs") or {}
        res = r.get("resistance")
        rows.append({
            "Ticker": r["ticker"], "Score": r["setup_score"], "Grade": r["grade"], "Status": r["status"],
            "Price": round(r["price"], 2),
            # distance from the current price to resistance: negative = still below it
            "Dist %": round((r["price"] / res - 1) * 100, 1) if res else None,
            "Risk %": round(r["stop_pct"], 1) if r.get("stop_pct") else None,
            "Resistance": round(res, 2) if res else None,
            "Ideal Entry": round(r["ideal_entry"], 2) if r.get("ideal_entry") else None,
            "Stop": round(r["stop"], 2) if r.get("stop") else None,
            "Cons. Days": r["consolidation"]["days"],
            "RS 3M %": rs.get("rs_3m"), "RS 6M %": rs.get("rs_6m"), "RS 12M %": rs.get("rs_12m"),
            "RS Score": rs.get("score"),
        })
    df = pd.DataFrame(rows, columns=DEFAULT_COLUMNS + EXTRA_COLUMNS)
    if not df.empty and "Grade" in df.columns:
        df["_grade_order"] = df["Grade"].map(GRADE_ORDER).fillna(9)
        df = df.sort_values(["_grade_order", "Score"], ascending=[True, False]).drop(columns="_grade_order")
    return df


SKIP_REASON_LABEL = {
    "filtered": "Below price / volume filter",
    "insufficient_history": "Not enough price history (new, renamed or delisted symbol)",
    "download_failed": "Download failed",
    "error": "Processing error",
}


def skipped_table(results: list[dict]) -> pd.DataFrame:
    rows = []
    for r in results:
        if r.get("ok"):
            continue
        reason = r.get("skip_reason") or ("insufficient_history" if "insufficient history" in str(r.get("error"))
                                          else "error")
        rows.append({"Ticker": r["ticker"], "Reason": SKIP_REASON_LABEL.get(reason, reason),
                     "Detail": str(r.get("error") or "").splitlines()[0][:120]})
    return pd.DataFrame(rows, columns=["Ticker", "Reason", "Detail"])


def to_il_time(value) -> dt.datetime | None:
    """Scan timestamps as Israel time. Old naive timestamps are read as the server's local time."""
    if not isinstance(value, dt.datetime):
        return None
    return (value if value.tzinfo else value.astimezone()).astimezone(IL_TZ)


def freshness_line(results: list[dict], scan_time) -> str | None:
    """'Prices as of ...' -- the most common last price bar, and whether it is a final close."""
    bars = [r.get("last_bar_date") for r in results if r.get("ok") and r.get("last_bar_date")]
    if not bars:
        return None
    latest = Counter(bars).most_common(1)[0][0]
    when = to_il_time(scan_time)
    if when is None:
        return f"Prices as of {latest} close"
    ny = pd.Timestamp(when).tz_convert("America/New_York")
    frac = data_guard.session_fraction(ny)
    if frac is not None and latest == ny.date():
        return (f"Prices as of {latest} intraday -- scan ran at {ny:%H:%M} New York, "
                f"{frac:.0%} into the session (today's bar is not closed yet)")
    if latest < ny.date():
        if data_guard.is_trading_day(ny.date()) and (ny.hour, ny.minute) < (9, 30):
            return (f"Prices as of {latest} close -- the scan ran before the US open, "
                    f"so these are the previous session's closing prices")
        return f"Prices as of {latest} close"
    return f"Prices as of {latest} close"


@st.cache_data(ttl=3600, show_spinner="Downloading price history for the track record...")
def _evaluated_track_record(log_csv: str) -> pd.DataFrame:
    import io
    log = pd.read_csv(io.StringIO(log_csv), dtype={"scan_date": str, "ticker": str})
    return track_record.evaluate(log)


def render_track_record():
    st.caption("Forward tracking of every scan's A+ / A / B results -- for validating the Setup Score, "
               "not for automated trading. The score weights are subjective and **unproven** until this "
               "data accumulates over many weeks.")
    log = track_record.load_log(include_remote=True)
    if log.empty:
        st.info("No logged results yet. Every SCAN (and the cloud daily scan) logs its A+/A/B results here.")
        return
    st.write(f"{len(log)} logged signals from {log['scan_date'].min()} to {log['scan_date'].max()} "
             f"({log['ticker'].nunique()} tickers).")
    if not st.button("📊 Calculate forward returns", key="track_record_button"):
        st.dataframe(log.sort_values("scan_date", ascending=False), use_container_width=True, hide_index=True)
        return
    evaluated = _evaluated_track_record(log.to_csv(index=False))
    st.markdown("**By grade** -- forward return from the close of the scan date; "
                "'Entry reached' = price traded at the entry after the scan; "
                "'Stopped' = the stop was hit after the entry.")
    st.dataframe(track_record.summarize(evaluated), use_container_width=True, hide_index=True)
    cols = ["scan_date", "ticker", "grade", "score", "status", "entry", "stop", "sessions",
            "ret_5d", "ret_20d", "ret_60d", "outcome"]
    st.dataframe(evaluated[[c for c in cols if c in evaluated.columns]].sort_values("scan_date", ascending=False),
                 use_container_width=True, hide_index=True)


def main():
    st.title("📈 Momentum First-Leg Breakout Screener")
    st.caption("Fresh New Trend → First Leg → EMA Expansion → First Valid Consolidation → Breakout. "
               "Screener only -- no backtesting, no automated trading.")

    # Floating "Scan" quick-action button, pinned to the top-left corner of the MAIN content area
    # (i.e. just to the right of the sidebar) so it's always one click away without scrolling back
    # up to the sidebar. Pure CSS + a normal st.button -- no extra dependency. The trick: the
    # invisible anchor div below sits in its own element container; ":has()" finds that container,
    # and "+" selects the very next element container (the actual button's wrapper) to pin -- so
    # only THIS button is repositioned, nothing else on the page. Both "stElementContainer" (current
    # Streamlit) and "element-container" (older Streamlit) test-ids are targeted since this
    # attribute name has changed between versions -- Streamlit Cloud is on "stElementContainer" as
    # of 2026-08, verified live in the browser after the first version (targeting only
    # "element-container") silently failed to match and the button rendered inline instead of
    # floating. "position: fixed" here is relative to the actual browser viewport (not just the
    # main content column), so "left" has to clear the sidebar's width -- Streamlit's default
    # sidebar is 300px wide, so "left" is offset past that (plus a small gap) rather than a plain
    # "2rem" from the true left edge, which sat UNDER the sidebar and was invisible (verified live:
    # position/left computed correctly, but elementFromPoint at that spot returned a sidebar div,
    # not the button -- confirmed by a screenshot showing nothing there). If the user drags the
    # sidebar wider than ~300px this offset would need bumping up to match. Needs a modern
    # Chromium-based browser for :has() (true for Streamlit Cloud's viewers in practice); on an
    # older browser the button still works, it just renders inline instead of floating.
    #
    # Corner history (2026-08-27): briefly moved to top-RIGHT per user request, then moved back
    # here to top-LEFT the same day because the right-side placement sat on top of the chart area
    # and got in the way of reading it. Left it is.
    #
    # Mobile fix (2026-08-27, later): the desktop "left: calc(300px + 1.5rem)" offset assumes the
    # sidebar is always reserving 300px of layout width -- true on desktop, but on a narrow/mobile
    # viewport Streamlit collapses the sidebar into a hidden off-canvas drawer that reserves NO
    # width at all. On a phone-width screen that pushed the button almost all the way to the right
    # edge instead of the left (reported by the user: screenshot showed it top-right on a narrow/
    # dark-themed view). Fixed with a max-width media query that drops back to a small flat offset
    # from the true left edge once the sidebar is collapsed (Streamlit's own mobile breakpoint is
    # 640px, matched here so the two rules hand off at the same point the sidebar itself collapses).
    st.markdown("""
        <style>
        div[data-testid="stElementContainer"]:has(#floating-scan-anchor)
            + div[data-testid="stElementContainer"],
        div[data-testid="element-container"]:has(#floating-scan-anchor)
            + div[data-testid="element-container"] {
            position: fixed !important;
            top: 4.2rem !important;
            left: calc(300px + 1.5rem) !important;
            z-index: 9999 !important;
            width: auto !important;
        }
        div[data-testid="stElementContainer"]:has(#floating-scan-anchor)
            + div[data-testid="stElementContainer"] button,
        div[data-testid="element-container"]:has(#floating-scan-anchor)
            + div[data-testid="element-container"] button {
            border-radius: 999px;
            box-shadow: 0 4px 14px rgba(0, 0, 0, 0.35);
        }
        @media (max-width: 640px) {
        /* narrower side padding on phones so the default results columns fit without scrolling */
        div[data-testid="stMainBlockContainer"], .block-container {
            padding-left: 0.6rem !important;
            padding-right: 0.6rem !important;
        }
        div[data-testid="stElementContainer"]:has(#floating-scan-anchor)
            + div[data-testid="stElementContainer"],
        div[data-testid="element-container"]:has(#floating-scan-anchor)
            + div[data-testid="element-container"] {
            left: 1rem !important;
        }
        }
        </style>
        <div id="floating-scan-anchor"></div>
    """, unsafe_allow_html=True)
    floating_scan_clicked = st.button("🔍 Scan", key="floating_scan_button", type="primary")

    # Restore the last scan from disk on a brand-new session (new tab, page refresh, or the app
    # waking back up) -- without this, st.session_state starts empty every time and the dashboard
    # shows an empty "click SCAN" screen even though a scan was already run recently (here, or by
    # the scheduled daily_scan.py run). Runs once per session: a scan_clicked run below always
    # overwrites "results" with a fresh one anyway, and later reruns of this same session already
    # have "results" set, so this never clobbers a live in-session scan.
    if "results" not in st.session_state:
        cached = scan_cache.load_last_scan()
        if cached:
            # A scan saved by an older version may predate the status/grade rules -- apply them so
            # the Watchlist and A+ list are consistent with a fresh scan.
            for r in cached["results"]:
                grade_rules.apply_rules(r, ScreenerConfig())
            st.session_state["results"] = cached["results"]
            st.session_state["scan_time"] = cached["scan_time"]
            st.session_state["results_source"] = cached.get("source", "unknown")
            st.session_state["results_is_cached"] = True

    cfg = build_sidebar_config()
    tickers = build_ticker_universe()

    scan_clicked = st.sidebar.button("🔍 SCAN", type="primary", use_container_width=True)
    scan_clicked = scan_clicked or floating_scan_clicked

    if scan_clicked:
        if not tickers:
            st.sidebar.error("No tickers to scan -- pick a universe source first.")
        else:
            progress = st.progress(0.0, text="Downloading prices...")

            def _download(n, total, chunk):
                progress.progress(min(0.3, 0.3 * n / max(1, total)),
                                  text=f"Downloading prices (batch {n + 1}/{total}, {len(chunk)} tickers)")

            def _progress(i, total, ticker):
                progress.progress(0.3 + 0.7 * min(1.0, (i + 1) / total), text=f"Scanning {ticker} ({i+1}/{total})")

            results = scan_universe(tickers, cfg, progress_callback=_progress, download_callback=_download)
            progress.empty()
            scan_time = dt.datetime.now(IL_TZ)
            st.session_state["scan_stats"] = dict(scanner.LAST_SCAN_STATS)
            track_record.log_scan(results, scan_time, source="manual")
            st.session_state["results"] = results
            st.session_state["scan_time"] = scan_time
            st.session_state["results_source"] = "manual"
            st.session_state["results_is_cached"] = False
            scan_cache.save_last_scan(results, scan_time, source="manual")

            if cfg.enable_email_alerts:
                qualifying = [r for r in results if r.get("ok") and r.get("grade") in cfg.email_alert_grades]
                ready_watchlist = [r for r in results if r.get("ok") and r.get("status") == "READY"]
                ready_watchlist.sort(key=lambda r: r.get("distance_to_entry_pct") if r.get("distance_to_entry_pct") is not None else -1,
                                      reverse=True)
                # A READY hit is, on its own, also worth emailing about -- not just A+/A grades --
                # since the point is to get a heads-up before the breakout happens, not just after.
                if qualifying or ready_watchlist:
                    try:
                        _sender = st.secrets["email"]["sender_address"]
                        _password = st.secrets["email"]["app_password"]
                        _recipient = st.secrets["email"]["recipient_address"]
                    except Exception:
                        _sender = _password = _recipient = None
                    if _sender and _password and _recipient:
                        sent, msg = notify.send_grade_alert_email(_sender, _password, _recipient, qualifying,
                                                                    watchlist_results=ready_watchlist)
                        if sent:
                            st.sidebar.success(f"📧 {msg}")
                        else:
                            st.sidebar.warning(f"📧 {msg}")
                    else:
                        st.sidebar.warning("📧 Email alerts are on but [email] secrets aren't configured -- "
                                            "see README 'Email alerts' section.")

    tab_scan, tab_top, tab_watchlist, tab_track, tab_calc_pro, tab_methodology = st.tabs(
        ["Scanner", "A+ Setups (SCAN output)", "Watchlist (READY)", "Track record", CALC_TAB_TITLE, "Methodology"])

    results = st.session_state.get("results")

    with tab_scan:
        if results is None:
            st.info("Configure your universe and parameters in the sidebar, then click **SCAN**.")
        else:
            ok_results = [r for r in results if r.get("ok")]
            errored = [r for r in results if not r.get("ok")]
            source = st.session_state.get("results_source")
            source_label = {"manual": "manual SCAN", "daily": "automated daily scan"}.get(source, source or "")
            scan_time = st.session_state.get("scan_time")
            il_time = to_il_time(scan_time)
            time_txt = f"{il_time:%Y-%m-%d %H:%M} Asia/Jerusalem" if il_time else "unknown"
            stats = st.session_state.get("scan_stats") or {}
            took = f" in {stats['seconds']:.0f}s" if stats.get("seconds") and not st.session_state.get("results_is_cached") else ""
            cached_note = ""
            if st.session_state.get("results_is_cached"):
                cached_note = f" -- 📦 showing the last saved scan ({source_label}). Click **SCAN** for a fresh one."
            fresh = freshness_line(results, scan_time)
            if fresh:
                st.markdown(f"🕒 **{fresh}**")
            st.caption(f"Universe {len(results)} tickers -- {len(ok_results)} graded, {len(errored)} skipped. "
                       f"Last scan: {time_txt}{took}{cached_note}")

            table = results_to_table(results)

            skipped = skipped_table(results)
            if not skipped.empty:
                counts = skipped["Reason"].value_counts()
                summary = ", ".join(f"{n} {reason.lower()}" for reason, n in counts.items())
                with st.expander(f"Skipped tickers: {len(skipped)} ({summary})", expanded=False):
                    st.dataframe(skipped, use_container_width=True, hide_index=True)

            statuses = sorted(table["Status"].dropna().unique().tolist())
            colf1, colf2 = st.columns(2)
            default_statuses = [s for s in statuses if s != "REJECTED"] or statuses
            status_filter = colf1.multiselect("Filter by Status", statuses, default=default_statuses)
            # every grade is offered and selected by default, also ones absent from this scan
            grade_filter = colf2.multiselect("Filter by Grade", ALL_GRADES, default=ALL_GRADES)
            extra_cols = st.multiselect("More columns", EXTRA_COLUMNS, default=[], key="extra_columns",
                                        help="The default view shows the columns needed to decide; add more here.")

            filtered = table[table["Status"].isin(status_filter) & table["Grade"].isin(grade_filter)]
            shown = filtered[DEFAULT_COLUMNS + [c for c in EXTRA_COLUMNS if c in extra_cols]]

            col_cfg = {
                "Ticker": st.column_config.TextColumn("Ticker", width=48),
                "Score": st.column_config.NumberColumn("Score", format="%.0f", width=38),
                "Grade": st.column_config.TextColumn("Grade", width=38),
                "Status": st.column_config.TextColumn("Status", width=66),
                "Price": st.column_config.NumberColumn("Price", format="%.2f", width=52),
                "Dist %": st.column_config.NumberColumn("Dist %", format="%.1f", width=42,
                                                        help="Price vs resistance (negative = below it)"),
                "Risk %": st.column_config.NumberColumn("Risk %", format="%.1f", width=42,
                                                        help="Distance from entry to the stop"),
            }
            event = st.dataframe(
                shown, use_container_width=True, hide_index=True, column_config=col_cfg,
                on_select="rerun", selection_mode="single-row", key="results_table",
            )
            st.download_button("⬇️ Download CSV (all columns, current filters)",
                               filtered.to_csv(index=False).encode("utf-8"),
                               file_name=f"momentum_scan_{(il_time or dt.datetime.now(IL_TZ)):%Y-%m-%d_%H%M}.csv",
                               mime="text/csv")

            selected_ticker = None
            if event and event.selection and event.selection.get("rows"):
                sel_idx = event.selection["rows"][0]
                selected_ticker = shown.iloc[sel_idx]["Ticker"]

            if selected_ticker:
                match = next((r for r in ok_results if r["ticker"] == selected_ticker), None)
                if match:
                    st.divider()
                    render_stock_detail(match)

    with tab_top:
        if results is None:
            st.info("Run a SCAN to see the A+/A setup summary.")
        else:
            top = [r for r in results if r.get("ok") and r.get("grade") in ("A+", "A")]
            top.sort(key=lambda r: r["setup_score"], reverse=True)
            if not top:
                st.write("No A+/A setups in the current scan.")
            for i, r in enumerate(top, start=1):
                entry = f"${r['ideal_entry']:.2f}" if r.get("ideal_entry") else "n/a"
                stop = f"${r['stop']:.2f}" if r.get("stop") else "n/a"
                risk = f"{r['stop_pct']:.2f}%" if r.get("stop_pct") else "n/a"
                st.markdown(f"**{i}. {r['ticker']}**  \n"
                            f"Score: {r['setup_score']} ({r['grade']}) | Status: {r['status']}  \n"
                            f"Ideal Entry: {entry} | Stop: {stop} | Risk: {risk}")
                st.divider()

    with tab_watchlist:
        if results is None:
            st.info("Run a SCAN to see the Watchlist.")
        else:
            watch = [r for r in results if r.get("ok") and r["status"] == "READY" and r.get("grade") != "REJECT"]
            watch.sort(key=lambda r: r.get("distance_to_entry_pct") if r.get("distance_to_entry_pct") is not None else -1,
                       reverse=True)
            st.caption("Stocks in a valid consolidation that are approaching Resistance but haven't broken out "
                       "yet -- a heads-up before the breakout. Only grades A to C appear: a stock that fails a "
                       "hard rule or scores below the grade floor is REJECTED, never READY. A pre-breakout "
                       "setup is capped at grade A; A+ needs the breakout itself (see Methodology).")
            if not watch:
                st.write("No READY setups in the current scan.")
            for i, r in enumerate(watch, start=1):
                dist_pct = r.get("distance_to_entry_pct")
                dist_str = f"{dist_pct * 100:+.2f}%" if dist_pct is not None else "n/a"
                resistance_str = f"${r['resistance']:.2f}" if r.get("resistance") else "n/a"
                ideal_entry_str = f"${r['ideal_entry']:.2f}" if r.get("ideal_entry") else "n/a"
                tv_url = f"https://il.tradingview.com/chart/?symbol={r['ticker']}&interval=D"
                st.markdown(f"**{i}.** <a href=\"{tv_url}\" target=\"_blank\" rel=\"noopener\" "
                            f"style=\"font-weight:700;font-size:1.05em;text-decoration:none;\">{r['ticker']}</a>  \n"
                            f"Score: {r['setup_score']} ({r['grade']}) | Price: ${r['price']:.2f}  \n"
                            f"Resistance: {resistance_str} | Ideal Entry: {ideal_entry_str} | "
                            f"Distance to Entry: {dist_str}", unsafe_allow_html=True)
                st.divider()

    with tab_track:
        render_track_record()

    with tab_calc_pro:
        render_trading_calc_pro()

    with tab_methodology:
        render_methodology(cfg)


def render_methodology(cfg: ScreenerConfig):
    st.header("מתודולוגיה")
    st.warning("First Leg, First Valid Consolidation, VCP, CML, Higher Low ו-Resistance הם **לא** "
               "מושגים חד-משמעיים. כל ציון להלן הוא אפרוקסימציה שקופה וניתנת לקונפיגורציה -- "
               "לא טענה לדיוק של 100% (סעיף 30 במפרט).")

    st.markdown(f"""
**First Leg Score** = שילוב משוקלל של Price-vs-EMA50, שיפוע EMA50, מבנה Higher-High/Higher-Low,
Momentum, ו-Weekly Alignment. משקלים נוכחיים: `{cfg.first_leg_weights}`. ה-First Leg מאושר כאשר הציון >=
`{cfg.first_leg_score_threshold}`.

**First Valid Consolidation** = החלון הראשון אחרי ה-First Leg (>= `{cfg.min_consolidation_days}`
ימי מסחר) שנוגע ב-EMA{cfg.ema_fast}/EMA{cfg.ema_mid} (טולרנס `{cfg.ema_pullback_tolerance_pct:.2%}`)
בלי close "משמעותי" מתחת ל-EMA{cfg.ema_mid} (טולרנס `{cfg.ema20_close_violation_pct:.2%}`,
עד `{cfg.ema20_max_violation_days}` ימי חריגה מותרים). ברגע שנמצאה קונסולידציה כזו, לא ממשיכים
לחפש קונסולידציות מאוחרות יותר לאותו Leg; אם היא שוברת את השפל שלפני ה-Leg -- היא נפסלת ולא מוחלפת.

**VCP Score** = שילוב משוקלל של התכווצות ATR/Range/Swing, tightening (סטיית תקן), והתכווצות נפח
בתוך חלון הקונסולידציה. משקלים: `{cfg.vcp_weights}`.

**Resistance** = אשכול ה-Pivot High (טולרנס `{cfg.resistance_cluster_tolerance_pct:.2%}`) עם הכי הרבה
מגעים בתוך חלון הקונסולידציה -- לא High ישן ולא רלוונטי.

**Breakout** נדרש, באותו יום (ללא מידע עתידי): Close > Resistance, גוף הנר גדול מזה של אתמול,
טווח הפריצה <= `{cfg.max_breakout_atr}` × ATR20, CLV >= `{cfg.clv_threshold}`, ו-Upper Wick
<= `{cfg.upper_wick_max_pct:.0%}` מטווח היום.

**Ideal Entry** = Resistance × (1 + `{cfg.entry_buffer_pct:.2%}`). מעבר ל-`{cfg.max_extension_atr}` × ATR20
מעל הרמה הזו, הסטטוס הופך ל-EXTENDED — DO NOT CHASE.

**Recommended Stop** = Higher Low (מועדף) → Consolidation Low → fallback מבוסס Resistance, פחות buffer
של ATR (`{cfg.atr_stop_multiplier}` × ATR20). הסטופ לעולם לא מוזז קרוב יותר למחיר כדי "להתאים" לעסקה.
אם הסיכון שנובע מכך עולה על `{cfg.max_stop_percent}`%, הסטאפ מסומן כ-DO NOT TRADE — STOP TOO WIDE
במקום להדק את הסטופ באופן מלאכותי.

**Relative Strength (RS) מול {cfg.rs_benchmark_symbol}** = לכל תקופה (3 / 6 / 12 חודשים = 63 / 126 / 252 ימי מסחר):
RS = (1 + תשואת המניה) / (1 + תשואת {cfg.rs_benchmark_symbol}) − 1, על אותם תאריכים. ציון הרכיב (0-100) מחושב
מממוצע משוקלל של התקופות (40% 3M, 30% 6M, 30% 12M): ‎0%‎ → 50, ‎+20%‎ ומעלה → 100, ‎−20%‎ ומטה → 0.
סינון קשיח אופציונלי (כבוי כברירת מחדל): RS 6M חייב להיות גדול מ-0, אחרת הדירוג REJECT.
כרגע: `{"פעיל" if cfg.rs_hard_filter else "כבוי"}`.

**Setup Score** = שילוב משוקלל של כל הרכיבים לעיל. משקלים: `{cfg.setup_score_weights}`.
ב-30.12.2026 נוסף רכיב relative_strength במשקל 10, ושאר 13 המשקלים הוכפלו ב-0.9 (באופן יחסי) כך שהסכום נשאר 100.
דירוגים ({cfg.grading_version}): A+ >= {(cfg.grade_bands_v2 if cfg.grading_version == 'v2' else cfg.grade_bands)['A+']}, A >= {(cfg.grade_bands_v2 if cfg.grading_version == 'v2' else cfg.grade_bands)['A']}, B >= {(cfg.grade_bands_v2 if cfg.grading_version == 'v2' else cfg.grade_bands)['B']},
C >= {(cfg.grade_bands_v2 if cfg.grading_version == 'v2' else cfg.grade_bands)['C']}, אחרת REJECT. ב-v2 רכיבי המומנטום (weekly / EMA expansion / CML) הם תנאי סף ולא חלק מהממוצע,
וסטאפים בסטטוס READY/WATCH מדורגים ללא breakout quality ו-volume (ראו config.py, V2 GRADING).

**כללי דירוג וסטטוס (מיושמים על כל תוצאה, בכל המסכים, ב-CSV ובמייל היומי):**
1. **A+ רק בפריצה בפועל:** A+ ניתן רק כשהסטטוס הוא BREAKOUT (פריצה היום). בכל סטטוס אחר הדירוג מוגבל ל-A.
   אחרי יום הפריצה (PASSED / EXTENDED) הדירוג מוגבל ל-B.
2. **REJECT אף פעם לא READY:** מניה שנכשלת בכלל קשיח (First Leg, בסיס שנפסל, סטופ רחב מ-{cfg.max_stop_percent}%,
   או RS אם הסינון פעיל) או שהציון שלה מתחת לרצפת הדירוג מקבלת REJECT, והסטטוס שלה READY / WATCH הופך ל-REJECTED.
   לכן היא לא מופיעה ב-Watchlist.
3. **פריצה בלי ווליום:** פריצה עם ווליום יחסי מתחת ל-{cfg.breakout_min_rel_volume}x מקבלת לכל היותר B.

**Universe** = רשימות S&P 500 ו-Nasdaq-100 העדכניות (מקורות חינמיים, מתרעננות פעם ביום) יחד עם רשימת ה-seed, בלי כפילויות.
אם המקורות לא זמינים, נסרקת רשימת ה-seed בלבד. אפשר גם להדביק טיקרים או להעלות CSV.

**הסתייגות:** המשקלים והספים הם הערכה סובייקטיבית שלא הוכחה. לשונית Track record עוקבת אחרי התשואות בפועל
של תוצאות A+/A/B, וזה המדד לבדיקה שלהם לאורך זמן.
""")

    with st.expander("הערות על מקור הנתונים וה-Universe"):
        st.write(
            "ספק ברירת המחדל הוא yfinance (חינמי, לא רשמי). המחירים יורדים במנות (batch) ונשמרים "
            "בזיכרון לאותו יום, כך שסריקה חוזרת באותו יום מהירה. ברירת המחדל של ה-Universe היא "
            "S&P 500 + Nasdaq-100 + רשימת ה-seed. זה עדיין לא כל השוק האמריקאי: מניות קטנות מחוץ למדדים "
            "לא נסרקות, אלא אם מדביקים אותן או מעלים CSV."
        )


if __name__ == "__main__":
    main()
