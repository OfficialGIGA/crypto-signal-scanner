#!/usr/bin/env python3
"""
scanner.py — SignalScanner v1 core engine.

Polls Kraken every 5 minutes via ccxt, computes 15+ technical signals per pair,
runs a market-pulse cycle (BTC dominance + cross-pair correlations),
writes state to SQLite, and fires filtered alerts.

Usage:
    python3 scanner.py              # run forever
    python3 scanner.py --once       # single pass (useful for testing)
"""

from __future__ import annotations

import argparse
import logging
import signal
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import ccxt
import numpy as np
import pandas as pd
import yaml

from alerts import AlertManager
import market_pulse


# ─── Paths ─────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).parent.resolve()
CONFIG_PATH = BASE_DIR / "config.yaml"
DB_PATH = BASE_DIR / "state.sqlite"
LOG_PATH = BASE_DIR / "logs" / "scanner.log"
LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

# ─── Logging ───────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH),
        logging.StreamHandler(sys.stderr),
    ],
)
log = logging.getLogger("scanner")


def load_config() -> dict:
    with open(CONFIG_PATH) as f:
        return yaml.safe_load(f)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS signals (
    pair TEXT NOT NULL,
    timestamp_utc TEXT NOT NULL,
    close_price REAL,
    pct_change_24h REAL,
    rsi_1h REAL,
    rsi_4h REAL,
    rsi_1d REAL,
    ema_20 REAL,
    ema_50 REAL,
    ema_200 REAL,
    dist_from_ema200_pct REAL,
    ema_alignment TEXT,
    bb_position REAL,
    atr_pct REAL,
    atr_percentile REAL,
    volume_ratio_20 REAL,
    volume_spike_flag INTEGER,
    dollar_volume REAL,
    high_24h REAL,
    low_24h REAL,
    dist_from_high_24h_pct REAL,
    dist_from_low_24h_pct REAL,
    rank_24h INTEGER,
    rank_7d INTEGER,
    btc_correlation REAL,
    active_signal_count INTEGER,
    signal_tags TEXT,
    PRIMARY KEY (pair, timestamp_utc)
);

CREATE TABLE IF NOT EXISTS alerts_fired (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp_utc TEXT NOT NULL,
    pair TEXT NOT NULL,
    alert_type TEXT NOT NULL,
    severity TEXT NOT NULL,
    message TEXT NOT NULL,
    telegram_sent INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS scanner_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    start_utc TEXT NOT NULL,
    end_utc TEXT,
    pairs_scanned INTEGER,
    alerts_fired INTEGER,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_signals_pair_ts ON signals(pair, timestamp_utc DESC);
CREATE INDEX IF NOT EXISTS idx_alerts_ts ON alerts_fired(timestamp_utc DESC);
"""


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.executescript(SCHEMA_SQL)
    # Add market_pulse table
    market_pulse.init_pulse_db(DB_PATH)
    log.info(f"Database ready at {DB_PATH}")


def make_exchange() -> ccxt.Exchange:
    ex = ccxt.kraken({
        "enableRateLimit": True,
        "timeout": 30000,
    })
    ex.load_markets()
    return ex


# ─── Indicators ────────────────────────────────────────────────────────
def compute_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.where(delta > 0, 0).rolling(period).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(period).mean()
    rs = gain / loss.replace(0, 1e-9)
    return 100 - (100 / (1 + rs))


def compute_ema(close: pd.Series, period: int) -> pd.Series:
    return close.ewm(span=period, adjust=False).mean()


def compute_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high, low, close = df["high"], df["low"], df["close"]
    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)
    return tr.rolling(period).mean()


def compute_bollinger_position(close: pd.Series, period: int = 20, std_mult: float = 2.0):
    mid = close.rolling(period).mean()
    std = close.rolling(period).std()
    upper = mid + std_mult * std
    lower = mid - std_mult * std
    band_width = (upper - lower).replace(0, 1e-9)
    return (close - lower) / band_width


# ─── Per-pair signals ──────────────────────────────────────────────────
def fetch_candles(ex: ccxt.Exchange, pair: str, timeframe: str, limit: int = 300) -> pd.DataFrame:
    ohlcv = ex.fetch_ohlcv(pair, timeframe=timeframe, limit=limit)
    df = pd.DataFrame(ohlcv, columns=["timestamp", "open", "high", "low", "close", "volume"])
    df["date"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
    return df


def compute_pair_signals(ex: ccxt.Exchange, pair: str, cfg: dict) -> Optional[dict]:
    try:
        df_1h = fetch_candles(ex, pair, "1h", limit=300)
        df_4h = fetch_candles(ex, pair, "4h", limit=300)
        df_1d = fetch_candles(ex, pair, "1d", limit=250)
    except Exception as e:
        log.error(f"{pair}: fetch failed — {e}")
        return None

    if len(df_1h) < 50 or len(df_1d) < 50:
        log.warning(f"{pair}: insufficient candle data")
        return None

    close_1h = df_1h["close"]
    close_4h = df_4h["close"]
    close_1d = df_1d["close"]

    rsi_1h = compute_rsi(close_1h, cfg["signals"]["rsi_period"]).iloc[-1]
    rsi_4h = compute_rsi(close_4h, cfg["signals"]["rsi_period"]).iloc[-1]
    rsi_1d = compute_rsi(close_1d, cfg["signals"]["rsi_period"]).iloc[-1]

    ema_20 = compute_ema(close_1d, 20).iloc[-1]
    ema_50 = compute_ema(close_1d, 50).iloc[-1]
    ema_200 = compute_ema(close_1d, 200).iloc[-1]

    current = close_1h.iloc[-1]
    dist_ema200 = (current - ema_200) / ema_200 * 100

    if ema_20 > ema_50 > ema_200 and current > ema_20:
        alignment = "bullish"
    elif ema_20 < ema_50 < ema_200 and current < ema_20:
        alignment = "bearish"
    else:
        alignment = "mixed"

    bb_pos = compute_bollinger_position(
        close_1h, cfg["signals"]["bbands_period"], cfg["signals"]["bbands_std"]
    ).iloc[-1]

    atr_series = compute_atr(df_1h, cfg["signals"]["atr_period"])
    atr_pct = (atr_series.iloc[-1] / current) * 100
    atr_percentile = (atr_series.iloc[-1] > atr_series).mean() * 100

    vol_lookback = cfg["signals"]["volume_lookback"]
    vol_1h = df_1h["volume"]
    vol_avg = vol_1h.rolling(vol_lookback).mean().iloc[-1]
    vol_ratio = vol_1h.iloc[-1] / vol_avg if vol_avg > 0 else 0
    dollar_volume = vol_1h.iloc[-1] * current
    vol_spike = int(vol_ratio > cfg["alerts"]["volume_spike_multiplier"])

    last_24h = df_1h.tail(24)
    high_24h = last_24h["high"].max()
    low_24h = last_24h["low"].min()
    pct_24h = (current / last_24h["close"].iloc[0] - 1) * 100
    dist_high_24h = (current - high_24h) / high_24h * 100
    dist_low_24h = (current - low_24h) / low_24h * 100

    active_signals = []
    if rsi_1h < cfg["alerts"]["rsi_extreme_low"]:
        active_signals.append(f"rsi_1h_oversold({rsi_1h:.0f})")
    if rsi_1h > cfg["alerts"]["rsi_extreme_high"]:
        active_signals.append(f"rsi_1h_overbought({rsi_1h:.0f})")
    if rsi_4h < 25:
        active_signals.append(f"rsi_4h_oversold({rsi_4h:.0f})")
    if rsi_4h > 75:
        active_signals.append(f"rsi_4h_overbought({rsi_4h:.0f})")
    if bb_pos < 0.05:
        active_signals.append("bb_lower")
    if bb_pos > 0.95:
        active_signals.append("bb_upper")
    if vol_spike:
        active_signals.append(f"vol_spike({vol_ratio:.1f}x)")
    if abs(pct_24h) > cfg["alerts"]["price_change_extreme_pct"]:
        direction = "pump" if pct_24h > 0 else "dump"
        active_signals.append(f"price_{direction}({pct_24h:+.1f}%)")
    if alignment == "bullish" and dist_ema200 > 10:
        active_signals.append("strong_uptrend")
    if alignment == "bearish" and dist_ema200 < -10:
        active_signals.append("strong_downtrend")
    if atr_percentile > 90:
        active_signals.append("vol_regime_high")
    if atr_percentile < 10:
        active_signals.append("vol_regime_low")

    return {
        "pair": pair,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "close_price": float(current),
        "pct_change_24h": float(pct_24h),
        "rsi_1h": float(rsi_1h) if not np.isnan(rsi_1h) else None,
        "rsi_4h": float(rsi_4h) if not np.isnan(rsi_4h) else None,
        "rsi_1d": float(rsi_1d) if not np.isnan(rsi_1d) else None,
        "ema_20": float(ema_20),
        "ema_50": float(ema_50),
        "ema_200": float(ema_200),
        "dist_from_ema200_pct": float(dist_ema200),
        "ema_alignment": alignment,
        "bb_position": float(bb_pos) if not np.isnan(bb_pos) else None,
        "atr_pct": float(atr_pct),
        "atr_percentile": float(atr_percentile),
        "volume_ratio_20": float(vol_ratio),
        "volume_spike_flag": vol_spike,
        "dollar_volume": float(dollar_volume),
        "high_24h": float(high_24h),
        "low_24h": float(low_24h),
        "dist_from_high_24h_pct": float(dist_high_24h),
        "dist_from_low_24h_pct": float(dist_low_24h),
        "active_signal_count": len(active_signals),
        "signal_tags": ",".join(active_signals),
    }


def compute_cross_pair_ranks(all_signals: list[dict], pulse_correlations: dict) -> None:
    """
    Fills rank_24h, rank_7d (placeholder), and btc_correlation for each signal.
    pulse_correlations is the dict from market_pulse with pair → {now, week_ago, delta}.
    """
    if not all_signals:
        return
    sorted_24h = sorted(all_signals, key=lambda s: s["pct_change_24h"], reverse=True)
    for rank, s in enumerate(sorted_24h, 1):
        s["rank_24h"] = rank
    for s in all_signals:
        s["rank_7d"] = 0  # placeholder; unused
        corr_data = pulse_correlations.get(s["pair"], {})
        s["btc_correlation"] = corr_data.get("now") if corr_data else 0.0
        if s["pair"] == "BTC/USDT":
            s["btc_correlation"] = 1.0


def save_signals(signals: list[dict]) -> None:
    if not signals:
        return
    cols = [
        "pair", "timestamp_utc", "close_price", "pct_change_24h",
        "rsi_1h", "rsi_4h", "rsi_1d",
        "ema_20", "ema_50", "ema_200", "dist_from_ema200_pct", "ema_alignment",
        "bb_position", "atr_pct", "atr_percentile",
        "volume_ratio_20", "volume_spike_flag", "dollar_volume",
        "high_24h", "low_24h", "dist_from_high_24h_pct", "dist_from_low_24h_pct",
        "rank_24h", "rank_7d", "btc_correlation",
        "active_signal_count", "signal_tags",
    ]
    placeholders = ",".join(["?"] * len(cols))
    sql = f"INSERT OR REPLACE INTO signals ({','.join(cols)}) VALUES ({placeholders})"
    rows = [tuple(s.get(c) for c in cols) for s in signals]
    with sqlite3.connect(DB_PATH) as conn:
        conn.executemany(sql, rows)


def record_run(start: datetime, end: datetime, pairs_n: int, alerts_n: int, error: str = ""):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO scanner_runs (start_utc, end_utc, pairs_scanned, alerts_fired, error) "
            "VALUES (?, ?, ?, ?, ?)",
            (start.isoformat(), end.isoformat(), pairs_n, alerts_n, error),
        )


def run_once(cfg: dict, ex: ccxt.Exchange, alert_manager: AlertManager) -> int:
    """Single scan pass. Returns total alerts fired (signals + pulse)."""
    start = datetime.now(timezone.utc)

    # Step 1: per-pair signals
    all_signals = []
    for pair in cfg["pairs"]:
        s = compute_pair_signals(ex, pair, cfg)
        if s is not None:
            all_signals.append(s)

    # Step 2: market pulse (BTC dominance + correlations). Never crashes scanner.
    pulse_result = {}
    try:
        pulse_result = market_pulse.run_pulse_cycle(ex, cfg["pairs"], DB_PATH)
    except Exception as e:
        log.error(f"market_pulse failed (non-fatal): {e}")
        pulse_result = {"correlations": {}, "decorrelation_events": []}

    # Step 3: ranks + correlations into signals, then persist
    compute_cross_pair_ranks(all_signals, pulse_result.get("correlations", {}))
    save_signals(all_signals)

    # Step 4: alerts (pair-level + pulse-level)
    alerts_n = alert_manager.evaluate(all_signals, cfg, pulse_result=pulse_result)

    end = datetime.now(timezone.utc)
    record_run(start, end, len(all_signals), alerts_n)
    log.info(
        f"Pass complete in {(end-start).total_seconds():.1f}s: "
        f"{len(all_signals)} pairs, {alerts_n} alerts"
    )
    return alerts_n


# ─── Main loop ─────────────────────────────────────────────────────────
_stop = False


def _handle_signal(signum, frame):
    global _stop
    log.info(f"Received signal {signum}, stopping after current pass...")
    _stop = True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="Run a single pass and exit")
    args = parser.parse_args()

    cfg = load_config()
    init_db()
    ex = make_exchange()
    alert_manager = AlertManager(cfg, DB_PATH)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    log.info("=" * 60)
    log.info(f"SignalScanner v1 starting — {len(cfg['pairs'])} pairs, "
             f"interval {cfg['scan_interval_seconds']}s")
    log.info("Market pulse enabled (BTC dominance + correlations)")
    log.info("=" * 60)

    if args.once:
        run_once(cfg, ex, alert_manager)
        return

    while not _stop:
        try:
            run_once(cfg, ex, alert_manager)
        except Exception as e:
            log.exception(f"Pass failed: {e}")
        for _ in range(cfg["scan_interval_seconds"]):
            if _stop:
                break
            time.sleep(1)

    log.info("Scanner stopped cleanly.")


if __name__ == "__main__":
    main()
