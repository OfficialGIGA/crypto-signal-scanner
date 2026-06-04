#!/usr/bin/env python3
"""
market_pulse.py — Macro-level market signals complementing scanner.py.

Computes two cross-market signals each scan cycle:

    A. Per-pair BTC correlation (30-day rolling on daily closes)
       Uses spot OHLCV data already fetched by scanner — no extra Kraken calls.

    B. BTC market cap dominance (from CoinGecko public /global endpoint)
       One extra HTTP call per scan (~5 min cadence = well within rate limits).

Writes one row per scan to market_pulse table. Alerts fire on:
    - Correlation break: |corr_30d_now - corr_30d_7d_ago| > 0.4
    - Dominance flip: direction change in 7-day trend

Module is defensive: failures here should NEVER crash the scanner.
Returns None / empty dict on error; scanner should handle gracefully.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import ccxt
import numpy as np
import pandas as pd
import requests


log = logging.getLogger("market_pulse")


PULSE_SCHEMA = """
CREATE TABLE IF NOT EXISTS market_pulse (
    timestamp_utc TEXT PRIMARY KEY,
    btc_dominance_pct REAL,
    btc_dominance_delta_24h REAL,
    btc_dominance_trend TEXT,
    correlations_json TEXT,
    decorrelation_events_json TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_pulse_ts ON market_pulse(timestamp_utc DESC);
"""


def init_pulse_db(db_path: Path) -> None:
    """Add market_pulse table if missing. Called once at scanner startup."""
    with sqlite3.connect(db_path) as conn:
        conn.executescript(PULSE_SCHEMA)


# ─── BTC dominance via CoinGecko ───────────────────────────────
COINGECKO_GLOBAL_URL = "https://api.coingecko.com/api/v3/global"


def fetch_btc_dominance() -> Optional[float]:
    """Return current BTC dominance as percentage (e.g. 52.3). None on failure."""
    try:
        r = requests.get(COINGECKO_GLOBAL_URL, timeout=10)
        r.raise_for_status()
        data = r.json().get("data", {})
        pct = data.get("market_cap_percentage", {}).get("btc")
        if pct is None:
            log.warning("CoinGecko returned no btc dominance field")
            return None
        return float(pct)
    except Exception as e:
        log.error(f"fetch_btc_dominance failed: {e}")
        return None


def get_recent_dominance_history(db_path: Path, hours: int = 24) -> list[float]:
    """Pull dominance values from the last N hours."""
    with sqlite3.connect(db_path) as conn:
        cutoff = (datetime.now(timezone.utc).timestamp() - hours * 3600)
        cutoff_iso = datetime.fromtimestamp(cutoff, tz=timezone.utc).isoformat()
        rows = conn.execute(
            "SELECT btc_dominance_pct FROM market_pulse "
            "WHERE timestamp_utc > ? AND btc_dominance_pct IS NOT NULL "
            "ORDER BY timestamp_utc ASC",
            (cutoff_iso,),
        ).fetchall()
        return [r[0] for r in rows if r[0] is not None]


def dominance_context(current: float, db_path: Path) -> dict:
    """Return delta vs 24h ago and qualitative trend label."""
    history = get_recent_dominance_history(db_path, hours=24)
    if len(history) < 2:
        return {"delta_24h": 0.0, "trend": "insufficient_history"}
    # Compare to oldest value in window
    delta = current - history[0]
    if abs(delta) < 0.2:
        trend = "flat"
    elif delta > 0:
        trend = "rising"  # money flowing TO BTC (risk-off)
    else:
        trend = "falling"  # money flowing to alts (risk-on)
    return {"delta_24h": round(delta, 3), "trend": trend}


# ─── Correlation via existing spot data ────────────────────────
def fetch_daily_closes(ex: ccxt.Exchange, pairs: list[str], lookback: int = 35) -> pd.DataFrame:
    """Fetch last N days of daily closes for each pair. Returns DataFrame with pair columns."""
    closes = {}
    for pair in pairs:
        try:
            ohlcv = ex.fetch_ohlcv(pair, timeframe="1d", limit=lookback + 5)
            df = pd.DataFrame(ohlcv, columns=["ts", "o", "h", "l", "c", "v"])
            df["date"] = pd.to_datetime(df["ts"], unit="ms", utc=True).dt.normalize()
            df = df.drop_duplicates("date").set_index("date")
            closes[pair] = df["c"]
        except Exception as e:
            log.warning(f"fetch_daily_closes failed for {pair}: {e}")
    if not closes:
        return pd.DataFrame()
    return pd.DataFrame(closes)


def compute_correlations(closes_df: pd.DataFrame, window: int = 30) -> dict:
    """
    Compute rolling 30-day correlation of each non-BTC pair against BTC.

    Returns dict mapping pair → {now: float, week_ago: float, delta: float}
    All correlation values in [-1, 1].
    """
    if closes_df.empty:
        return {}
    if "BTC/USDT" not in closes_df.columns:
        log.warning("compute_correlations: BTC/USDT not in data")
        return {}

    # Log returns for cleaner correlation
    returns = np.log(closes_df / closes_df.shift(1)).dropna()
    if len(returns) < window + 7:
        log.warning(f"Not enough return data for {window}d correlation: {len(returns)}")
        return {}

    btc_returns = returns["BTC/USDT"]
    out = {}
    for pair in closes_df.columns:
        if pair == "BTC/USDT":
            continue
        pair_returns = returns[pair]
        # Most recent 30d correlation
        corr_now = pair_returns.tail(window).corr(btc_returns.tail(window))
        # 7-day ago 30d correlation (shift back 7 days)
        if len(pair_returns) >= window + 7:
            pair_7d = pair_returns.iloc[-(window + 7):-7]
            btc_7d = btc_returns.iloc[-(window + 7):-7]
            corr_7d_ago = pair_7d.corr(btc_7d)
        else:
            corr_7d_ago = None
        out[pair] = {
            "now": round(corr_now, 3) if not np.isnan(corr_now) else None,
            "week_ago": round(corr_7d_ago, 3) if corr_7d_ago is not None and not np.isnan(corr_7d_ago) else None,
            "delta": (
                round(corr_now - corr_7d_ago, 3)
                if corr_now is not None and corr_7d_ago is not None
                and not np.isnan(corr_now) and not np.isnan(corr_7d_ago)
                else None
            ),
        }
    return out


def detect_decorrelation_events(correlations: dict, threshold: float = 0.4) -> list[dict]:
    """Identify pairs whose correlation shifted by more than threshold."""
    events = []
    for pair, data in correlations.items():
        delta = data.get("delta")
        if delta is None:
            continue
        if abs(delta) >= threshold:
            events.append({
                "pair": pair,
                "corr_now": data["now"],
                "corr_week_ago": data["week_ago"],
                "delta": delta,
                "direction": "diverging" if delta < 0 else "converging",
            })
    return events


# ─── Orchestrator ──────────────────────────────────────────────
def run_pulse_cycle(ex: ccxt.Exchange, pairs: list[str], db_path: Path) -> dict:
    """
    One full market-pulse cycle. Writes to DB, returns summary dict.
    Always returns a dict; populates error field on failure.
    """
    now = datetime.now(timezone.utc)
    result = {
        "timestamp_utc": now.isoformat(),
        "btc_dominance_pct": None,
        "btc_dominance_delta_24h": None,
        "btc_dominance_trend": None,
        "correlations": {},
        "decorrelation_events": [],
        "error": "",
    }

    # Dominance
    try:
        dom = fetch_btc_dominance()
        if dom is not None:
            result["btc_dominance_pct"] = round(dom, 3)
            ctx = dominance_context(dom, db_path)
            result["btc_dominance_delta_24h"] = ctx["delta_24h"]
            result["btc_dominance_trend"] = ctx["trend"]
    except Exception as e:
        log.error(f"dominance step failed: {e}")
        result["error"] += f"dominance:{e};"

    # Correlations
    try:
        closes = fetch_daily_closes(ex, pairs, lookback=40)
        correlations = compute_correlations(closes, window=30)
        result["correlations"] = correlations
        result["decorrelation_events"] = detect_decorrelation_events(correlations, threshold=0.4)
    except Exception as e:
        log.error(f"correlation step failed: {e}")
        result["error"] += f"correlation:{e};"

    # Persist
    try:
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO market_pulse "
                "(timestamp_utc, btc_dominance_pct, btc_dominance_delta_24h, "
                "btc_dominance_trend, correlations_json, decorrelation_events_json, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    result["timestamp_utc"],
                    result["btc_dominance_pct"],
                    result["btc_dominance_delta_24h"],
                    result["btc_dominance_trend"],
                    json.dumps(result["correlations"]),
                    json.dumps(result["decorrelation_events"]),
                    result["error"] or None,
                ),
            )
    except Exception as e:
        log.error(f"pulse persistence failed: {e}")

    log.info(
        f"Pulse: BTC dom={result['btc_dominance_pct']}% "
        f"({result['btc_dominance_trend']}, Δ24h={result['btc_dominance_delta_24h']}), "
        f"{len(result['decorrelation_events'])} decorrelation events"
    )
    return result


# ─── Alert generation (called by alerts.py) ─────────────────────
def pulse_candidate_alerts(result: dict, previous_trend: Optional[str]) -> list[dict]:
    """
    Return candidate alerts derived from pulse data.
    Caller (alerts.py) applies dedupe/rate-limit filtering.
    """
    alerts = []
    now = datetime.now(timezone.utc).isoformat()

    # Alert: BTC dominance trend flip
    if (
        previous_trend is not None
        and result["btc_dominance_trend"] in ("rising", "falling")
        and previous_trend in ("rising", "falling")
        and result["btc_dominance_trend"] != previous_trend
    ):
        direction = result["btc_dominance_trend"]
        icon = "🔴" if direction == "rising" else "🟢"  # rising dom = risk_off
        alerts.append({
            "timestamp_utc": now,
            "pair": "MARKET",
            "alert_type": f"dominance_flip_{previous_trend}_to_{direction}",
            "severity": "medium",
            "message": (
                f"{icon} BTC DOMINANCE FLIP: {previous_trend} → {direction}\n"
                f"Dominance now: {result['btc_dominance_pct']}% "
                f"(Δ24h: {result['btc_dominance_delta_24h']:+.2f})\n"
                f"{'Money flowing to BTC (risk-off)' if direction == 'rising' else 'Money flowing to alts (risk-on)'}"
            ),
        })

    # Alert: decorrelation events
    for event in result.get("decorrelation_events", []):
        direction_word = "diverging from" if event["direction"] == "diverging" else "converging with"
        alerts.append({
            "timestamp_utc": now,
            "pair": event["pair"],
            "alert_type": f"correlation_break_{event['direction']}",
            "severity": "medium",
            "message": (
                f"📊 {event['pair']} CORRELATION BREAK\n"
                f"{event['pair']} is {direction_word} BTC\n"
                f"30d correlation: {event['corr_week_ago']:.2f} → {event['corr_now']:.2f} "
                f"(Δ{event['delta']:+.2f})"
            ),
        })

    return alerts


def latest_previous_trend(db_path: Path) -> Optional[str]:
    """Fetch the second-most-recent dominance trend for comparison."""
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT btc_dominance_trend FROM market_pulse "
            "WHERE btc_dominance_trend IS NOT NULL "
            "ORDER BY timestamp_utc DESC LIMIT 2"
        ).fetchall()
        return rows[1][0] if len(rows) >= 2 else None


def latest_pulse_snapshot(db_path: Path) -> dict:
    """Return the most recent pulse row (for dashboards)."""
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM market_pulse ORDER BY timestamp_utc DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return {}
        out = dict(row)
        # Parse JSON columns
        try:
            out["correlations"] = json.loads(out.get("correlations_json") or "{}")
        except Exception:
            out["correlations"] = {}
        try:
            out["decorrelation_events"] = json.loads(out.get("decorrelation_events_json") or "[]")
        except Exception:
            out["decorrelation_events"] = []
        return out
