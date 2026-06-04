#!/usr/bin/env python3
"""
web_app.py — SignalScanner web dashboard (FastAPI, port 8082).

Read-only view. Shows:
    - Market Pulse banner: BTC dominance + trend + decorrelation count
    - Per-pair cards with full indicator state including BTC correlation
    - Recent alerts log
Auto-refreshes every 30 seconds.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

import yaml
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
import uvicorn


BASE_DIR = Path(__file__).parent.resolve()
CONFIG_PATH = BASE_DIR / "config.yaml"
DB_PATH = BASE_DIR / "state.sqlite"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("web_app")

with open(CONFIG_PATH) as f:
    CFG = yaml.safe_load(f)

app = FastAPI(title="SignalScanner v1")


def latest_snapshot() -> list[dict]:
    if not DB_PATH.exists():
        return []
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""
            SELECT s.*
            FROM signals s
            INNER JOIN (
                SELECT pair, MAX(timestamp_utc) AS max_ts
                FROM signals
                GROUP BY pair
            ) latest ON s.pair = latest.pair AND s.timestamp_utc = latest.max_ts
            ORDER BY s.rank_24h ASC
        """).fetchall()
        return [dict(r) for r in rows]


def recent_alerts(limit: int = 30) -> list[dict]:
    if not DB_PATH.exists():
        return []
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM alerts_fired ORDER BY timestamp_utc DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def last_run_info() -> dict:
    if not DB_PATH.exists():
        return {}
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM scanner_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else {}


def latest_pulse() -> dict:
    if not DB_PATH.exists():
        return {}
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM market_pulse ORDER BY timestamp_utc DESC LIMIT 1"
        ).fetchone()
        if not row:
            return {}
        out = dict(row)
        try:
            out["correlations"] = json.loads(out.get("correlations_json") or "{}")
        except Exception:
            out["correlations"] = {}
        try:
            out["decorrelation_events"] = json.loads(out.get("decorrelation_events_json") or "[]")
        except Exception:
            out["decorrelation_events"] = []
        return out


@app.get("/api/snapshot")
def api_snapshot():
    return JSONResponse({
        "signals": latest_snapshot(),
        "alerts": recent_alerts(30),
        "last_run": last_run_info(),
        "pulse": latest_pulse(),
    })


@app.get("/", response_class=HTMLResponse)
def index():
    return HTML_TEMPLATE


HTML_TEMPLATE = """<!DOCTYPE html>
<html>
<head>
<title>SignalScanner v1</title>
<meta charset="utf-8">
<style>
  body { background: #0f1419; color: #c5d1de; font-family: 'SF Mono', Menlo, monospace; font-size: 13px; padding: 20px; margin: 0; }
  h1 { color: #e6e6e6; margin: 0 0 8px 0; font-size: 20px; }
  .status { color: #65737e; margin-bottom: 20px; font-size: 12px; }

  .pulse-banner {
    background: #1a1f2e;
    border: 1px solid #3a4863;
    border-radius: 6px;
    padding: 12px 16px;
    margin-bottom: 16px;
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 16px;
  }
  .pulse-item { display: flex; flex-direction: column; min-width: 120px; }
  .pulse-label { color: #65737e; font-size: 11px; text-transform: uppercase; letter-spacing: 0.5px; }
  .pulse-value { color: #e6e6e6; font-size: 15px; font-weight: bold; margin-top: 2px; }
  .trend-rising { color: #d69f3a; }
  .trend-falling { color: #4ec974; }
  .trend-flat { color: #65737e; }

  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 12px; }
  .card { background: #1a1f2e; border: 1px solid #2a3142; border-radius: 6px; padding: 12px; }
  .card.hot { border-color: #d69f3a; }
  .card.extreme { border-color: #c74e48; }
  .pair { font-size: 16px; color: #e6e6e6; font-weight: bold; margin-bottom: 8px; }
  .price { font-size: 15px; color: #fff; }
  .change-pos { color: #4ec974; }
  .change-neg { color: #c74e48; }
  .row { display: flex; justify-content: space-between; font-size: 12px; margin: 3px 0; }
  .label { color: #65737e; }
  .value { color: #c5d1de; }
  .tags { margin-top: 8px; font-size: 11px; color: #d69f3a; word-wrap: break-word; }

  .section { background: #1a1f2e; border: 1px solid #2a3142; border-radius: 6px; padding: 16px; margin-top: 20px; }
  .section h2 { font-size: 14px; color: #e6e6e6; margin: 0 0 12px 0; }
  .alert { border-left: 3px solid #65737e; padding: 6px 10px; margin: 6px 0; font-size: 11px; color: #c5d1de; background: #131722; }
  .alert.high { border-left-color: #c74e48; }
  .alert.medium { border-left-color: #d69f3a; }
  .alert-time { color: #65737e; font-size: 10px; }

  .decorrel-item { padding: 4px 0; font-size: 11px; color: #d69f3a; }
</style>
</head>
<body>
  <h1>SignalScanner v1</h1>
  <div class="status" id="status">Loading…</div>

  <div class="pulse-banner" id="pulse-banner">
    <div class="pulse-item"><span class="pulse-label">BTC Dominance</span><span class="pulse-value" id="pulse-dom">—</span></div>
    <div class="pulse-item"><span class="pulse-label">24h Change</span><span class="pulse-value" id="pulse-delta">—</span></div>
    <div class="pulse-item"><span class="pulse-label">Trend</span><span class="pulse-value" id="pulse-trend">—</span></div>
    <div class="pulse-item"><span class="pulse-label">Decorrelation Events</span><span class="pulse-value" id="pulse-decorrel">0</span></div>
  </div>

  <div class="grid" id="grid"></div>
  <div class="section">
    <h2>Recent alerts</h2>
    <div id="alerts"></div>
  </div>

<script>
function renderPairCard(s) {
  const chgClass = s.pct_change_24h >= 0 ? 'change-pos' : 'change-neg';
  let cardClass = 'card';
  if (s.active_signal_count >= 3) cardClass += ' extreme';
  else if (s.active_signal_count >= 1) cardClass += ' hot';

  const corr = (s.btc_correlation !== null && s.btc_correlation !== undefined)
    ? s.btc_correlation.toFixed(2) : '-';

  return `
    <div class="${cardClass}">
      <div class="pair">${s.pair} <span class="${chgClass}">${s.pct_change_24h >= 0 ? '+' : ''}${s.pct_change_24h.toFixed(2)}%</span></div>
      <div class="price">$${Number(s.close_price).toLocaleString(undefined, {maximumFractionDigits: 4})}</div>
      <div class="row"><span class="label">RSI 1h/4h/1d</span><span class="value">${s.rsi_1h?.toFixed(0) ?? '-'}/${s.rsi_4h?.toFixed(0) ?? '-'}/${s.rsi_1d?.toFixed(0) ?? '-'}</span></div>
      <div class="row"><span class="label">vs EMA200</span><span class="value">${s.dist_from_ema200_pct >= 0 ? '+' : ''}${s.dist_from_ema200_pct.toFixed(1)}% (${s.ema_alignment})</span></div>
      <div class="row"><span class="label">BB position</span><span class="value">${(s.bb_position * 100).toFixed(0)}%</span></div>
      <div class="row"><span class="label">Volume</span><span class="value">${s.volume_ratio_20.toFixed(1)}x avg</span></div>
      <div class="row"><span class="label">ATR pctile</span><span class="value">${s.atr_percentile.toFixed(0)}%</span></div>
      <div class="row"><span class="label">BTC correl (30d)</span><span class="value">${corr}</span></div>
      <div class="row"><span class="label">Rank 24h</span><span class="value">#${s.rank_24h}</span></div>
      <div class="row"><span class="label">Active signals</span><span class="value">${s.active_signal_count}</span></div>
      ${s.signal_tags ? `<div class="tags">${s.signal_tags.split(',').join(' · ')}</div>` : ''}
    </div>`;
}

function renderAlert(a) {
  const date = new Date(a.timestamp_utc);
  return `
    <div class="alert ${a.severity}">
      <span class="alert-time">${date.toLocaleString()}</span> · <strong>${a.pair}</strong> · ${a.alert_type}
      ${a.telegram_sent ? '· ✈' : ''}
      <div style="white-space: pre-wrap; margin-top: 4px;">${a.message}</div>
    </div>`;
}

function renderPulse(pulse) {
  const dom = pulse.btc_dominance_pct;
  const delta = pulse.btc_dominance_delta_24h;
  const trend = pulse.btc_dominance_trend || '—';
  const events = pulse.decorrelation_events || [];

  document.getElementById('pulse-dom').textContent = dom !== null && dom !== undefined ? `${dom.toFixed(2)}%` : '—';
  const deltaEl = document.getElementById('pulse-delta');
  if (delta !== null && delta !== undefined) {
    deltaEl.textContent = `${delta >= 0 ? '+' : ''}${delta.toFixed(2)}pp`;
    deltaEl.className = 'pulse-value ' + (delta > 0.1 ? 'trend-rising' : delta < -0.1 ? 'trend-falling' : 'trend-flat');
  } else {
    deltaEl.textContent = '—';
    deltaEl.className = 'pulse-value';
  }
  const trendEl = document.getElementById('pulse-trend');
  trendEl.textContent = trend;
  trendEl.className = 'pulse-value trend-' + trend;

  const decorrelEl = document.getElementById('pulse-decorrel');
  decorrelEl.textContent = events.length;
  decorrelEl.className = 'pulse-value ' + (events.length > 0 ? 'trend-rising' : 'trend-flat');
}

async function refresh() {
  try {
    const r = await fetch('/api/snapshot');
    const data = await r.json();
    const signals = data.signals || [];
    const alerts = data.alerts || [];
    const lastRun = data.last_run || {};
    const pulse = data.pulse || {};

    renderPulse(pulse);
    document.getElementById('grid').innerHTML = signals.map(renderPairCard).join('');
    document.getElementById('alerts').innerHTML = alerts.length
      ? alerts.map(renderAlert).join('')
      : '<div style="color: #65737e; font-size: 12px;">No alerts yet.</div>';

    const runTime = lastRun.end_utc ? new Date(lastRun.end_utc).toLocaleString() : 'never';
    document.getElementById('status').textContent =
      `Last scan: ${runTime} · ${signals.length} pairs · ${alerts.length} recent alerts · refresh 30s`;
  } catch (e) {
    document.getElementById('status').textContent = 'Scanner not running yet (state.sqlite missing or empty)';
  }
}

refresh();
setInterval(refresh, 30000);
</script>
</body>
</html>
"""


if __name__ == "__main__":
    port = CFG.get("web_port", 8082)
    log.info(f"Starting SignalScanner web dashboard on port {port}")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
