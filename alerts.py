#!/usr/bin/env python3
"""
alerts.py — Alert filtering, deduplication, rate-limiting, Telegram sending.

Handles two alert sources:
    1. Per-pair signals (RSI extremes, volume, price moves, trend changes, convergence)
    2. Market pulse (dominance flips, correlation breaks) — via market_pulse module

All alerts share the same dedupe/rate-limit pipeline.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

import market_pulse


log = logging.getLogger("alerts")


class AlertManager:
    def __init__(self, cfg: dict, db_path: Path):
        self.cfg = cfg
        self.db_path = db_path
        self.tg_cfg = cfg.get("telegram", {})
        self.alert_cfg = cfg.get("alerts", {})

    def evaluate(self, all_signals: list[dict], cfg: dict, pulse_result: dict | None = None) -> int:
        """Evaluate current signals + pulse, fire alerts that pass filters."""
        # Pair-level: trend-change detection
        prev_trends = self._load_previous_trends([s["pair"] for s in all_signals])

        candidate_alerts = []
        for sig in all_signals:
            candidate_alerts.extend(self._candidates_for_pair(sig, prev_trends))

        # Pulse-level: dominance flips + decorrelation events
        if pulse_result:
            prev_dom_trend = market_pulse.latest_previous_trend(self.db_path)
            candidate_alerts.extend(
                market_pulse.pulse_candidate_alerts(pulse_result, prev_dom_trend)
            )

        fired = 0
        for alert in candidate_alerts:
            if self._should_fire(alert):
                if self._send_telegram(alert):
                    self._record(alert, sent=True)
                    fired += 1
                else:
                    self._record(alert, sent=False)
        return fired

    def _load_previous_trends(self, pairs: list[str]) -> dict:
        if not pairs:
            return {}
        prev = {}
        with sqlite3.connect(self.db_path) as conn:
            for pair in pairs:
                rows = conn.execute(
                    "SELECT ema_alignment FROM signals "
                    "WHERE pair = ? "
                    "ORDER BY timestamp_utc DESC LIMIT 2",
                    (pair,),
                ).fetchall()
                prev[pair] = rows[1][0] if len(rows) >= 2 else None
        return prev

    def _candidates_for_pair(self, sig: dict, prev_trends: dict) -> list[dict]:
        pair = sig["pair"]
        now = datetime.now(timezone.utc)
        out = []

        if sig["active_signal_count"] >= self.alert_cfg["convergence_min_signals"]:
            out.append({
                "timestamp_utc": now.isoformat(),
                "pair": pair,
                "alert_type": "convergence",
                "severity": "high",
                "message": (
                    f"🎯 {pair} CONVERGENCE ({sig['active_signal_count']} signals active)\n"
                    f"Price: ${sig['close_price']:,.4f} ({sig['pct_change_24h']:+.2f}% 24h)\n"
                    f"Tags: {sig['signal_tags']}\n"
                    f"RSI 1h/4h/1d: {sig['rsi_1h']:.0f}/{sig['rsi_4h']:.0f}/{sig['rsi_1d']:.0f}\n"
                    f"Distance from EMA200: {sig['dist_from_ema200_pct']:+.1f}%"
                ),
            })

        if sig["rsi_1h"] is not None:
            if sig["rsi_1h"] < self.alert_cfg["rsi_extreme_low"]:
                out.append({
                    "timestamp_utc": now.isoformat(),
                    "pair": pair,
                    "alert_type": "rsi_extreme_oversold",
                    "severity": "medium",
                    "message": (
                        f"📉 {pair} RSI oversold ({sig['rsi_1h']:.0f})\n"
                        f"Price: ${sig['close_price']:,.4f} ({sig['pct_change_24h']:+.2f}% 24h)\n"
                        f"Volume: {sig['volume_ratio_20']:.1f}x average"
                    ),
                })
            elif sig["rsi_1h"] > self.alert_cfg["rsi_extreme_high"]:
                out.append({
                    "timestamp_utc": now.isoformat(),
                    "pair": pair,
                    "alert_type": "rsi_extreme_overbought",
                    "severity": "medium",
                    "message": (
                        f"📈 {pair} RSI overbought ({sig['rsi_1h']:.0f})\n"
                        f"Price: ${sig['close_price']:,.4f} ({sig['pct_change_24h']:+.2f}% 24h)\n"
                        f"Volume: {sig['volume_ratio_20']:.1f}x average"
                    ),
                })

        if sig["volume_ratio_20"] > self.alert_cfg["volume_spike_multiplier"]:
            out.append({
                "timestamp_utc": now.isoformat(),
                "pair": pair,
                "alert_type": "volume_spike",
                "severity": "medium",
                "message": (
                    f"📊 {pair} VOLUME SPIKE ({sig['volume_ratio_20']:.1f}x avg)\n"
                    f"Price: ${sig['close_price']:,.4f} ({sig['pct_change_24h']:+.2f}% 24h)\n"
                    f"Dollar volume: ${sig['dollar_volume']:,.0f}"
                ),
            })

        if abs(sig["pct_change_24h"]) > self.alert_cfg["price_change_extreme_pct"]:
            direction = "PUMP" if sig["pct_change_24h"] > 0 else "DUMP"
            out.append({
                "timestamp_utc": now.isoformat(),
                "pair": pair,
                "alert_type": f"price_{direction.lower()}",
                "severity": "high" if abs(sig["pct_change_24h"]) > 10 else "medium",
                "message": (
                    f"🚨 {pair} {direction} ({sig['pct_change_24h']:+.2f}% 24h)\n"
                    f"Price: ${sig['close_price']:,.4f}\n"
                    f"Volume: {sig['volume_ratio_20']:.1f}x average"
                ),
            })

        prev_trend = prev_trends.get(pair)
        curr_trend = sig["ema_alignment"]
        if prev_trend is not None and curr_trend != prev_trend:
            is_reversal = (
                (prev_trend == "bullish" and curr_trend == "bearish")
                or (prev_trend == "bearish" and curr_trend == "bullish")
            )
            severity = "high" if is_reversal else "medium"
            icon = {"bullish": "🟢", "bearish": "🔴", "mixed": "🟡"}.get(curr_trend, "⚪")
            out.append({
                "timestamp_utc": now.isoformat(),
                "pair": pair,
                "alert_type": f"trend_change_{prev_trend}_to_{curr_trend}",
                "severity": severity,
                "message": (
                    f"{icon} {pair} TREND CHANGE: {prev_trend} → {curr_trend}"
                    + (" (REVERSAL)" if is_reversal else "")
                    + f"\nPrice: ${sig['close_price']:,.4f} ({sig['pct_change_24h']:+.2f}% 24h)"
                    + f"\nvs EMA200: {sig['dist_from_ema200_pct']:+.1f}%"
                    + f"\nRSI 1h/4h/1d: {sig['rsi_1h']:.0f}/{sig['rsi_4h']:.0f}/{sig['rsi_1d']:.0f}"
                ),
            })

        return out

    def _should_fire(self, alert: dict) -> bool:
        dedupe_minutes = self.alert_cfg["dedupe_minutes"]
        cutoff_dedupe = (
            datetime.now(timezone.utc) - timedelta(minutes=dedupe_minutes)
        ).isoformat()

        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute(
                "SELECT 1 FROM alerts_fired "
                "WHERE pair = ? AND alert_type = ? AND timestamp_utc > ? "
                "AND telegram_sent = 1 LIMIT 1",
                (alert["pair"], alert["alert_type"], cutoff_dedupe),
            )
            if cur.fetchone():
                return False

            cutoff_hour = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
            (hour_count,) = conn.execute(
                "SELECT COUNT(*) FROM alerts_fired "
                "WHERE timestamp_utc > ? AND telegram_sent = 1",
                (cutoff_hour,),
            ).fetchone()
            if hour_count >= self.alert_cfg["max_per_hour"]:
                return False

            cutoff_day = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
            (day_count,) = conn.execute(
                "SELECT COUNT(*) FROM alerts_fired "
                "WHERE timestamp_utc > ? AND telegram_sent = 1",
                (cutoff_day,),
            ).fetchone()
            if day_count >= self.alert_cfg["max_per_day"]:
                return False
        return True

    def _send_telegram(self, alert: dict) -> bool:
        if not self.tg_cfg.get("enabled"):
            log.info(f"TG disabled, would have sent: {alert['alert_type']} {alert['pair']}")
            return False

        token = self.tg_cfg.get("token")
        chat_id = self.tg_cfg.get("chat_id")
        if not token or not chat_id:
            log.warning("Telegram token/chat_id not configured")
            return False

        try:
            r = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": alert["message"]},
                timeout=10,
            )
            if r.status_code == 200:
                log.info(f"Sent: {alert['alert_type']} {alert['pair']}")
                return True
            log.error(f"TG send failed {r.status_code}: {r.text[:200]}")
            return False
        except Exception as e:
            log.error(f"TG send exception: {e}")
            return False

    def _record(self, alert: dict, sent: bool):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO alerts_fired "
                "(timestamp_utc, pair, alert_type, severity, message, telegram_sent) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    alert["timestamp_utc"],
                    alert["pair"],
                    alert["alert_type"],
                    alert["severity"],
                    alert["message"],
                    1 if sent else 0,
                ),
            )
