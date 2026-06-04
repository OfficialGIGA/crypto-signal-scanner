#!/usr/bin/env python3
"""
summarizer.py — On-demand market queries via Telegram + local Ollama.

Commands handled by the daemon:
    /summary          — AI-generated 3-paragraph market summary (includes pulse data)
    /check PAIR       — detailed indicator breakdown for one pair
    /top              — 3 pairs with most active signals right now
    /pulse            — BTC dominance + decorrelation state
    /help             — command reference

CLI usage:
    python3 summarizer.py                  # one-shot /summary to stdout
    python3 summarizer.py --daemon         # listen for Telegram commands
"""
from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml


BASE_DIR = Path(__file__).parent.resolve()
CONFIG_PATH = BASE_DIR / "config.yaml"
DB_PATH = BASE_DIR / "state.sqlite"
LOG_PATH = BASE_DIR / "logs" / "summarizer.log"
LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(LOG_PATH), logging.StreamHandler()],
)
log = logging.getLogger("summarizer")


SYSTEM_PROMPT = """You are a crypto market analyst. Given a JSON snapshot of technical indicators for multiple trading pairs PLUS market-wide context (BTC dominance, cross-pair correlations), produce a concise 3-paragraph market summary.

Rules:
- Describe what the indicators currently say, do NOT predict future prices.
- Paragraph 1: Macro picture using BTC dominance and correlations. Is this a BTC-led market (high dominance = risk-off) or alt season (low/falling dominance = risk-on)? Are pairs moving together or diverging?
- Paragraph 2: Notable individual pairs with extreme signals (oversold RSI, volume spikes, breakouts, decorrelation events).
- Paragraph 3: Risks to watch. Mention any pairs that look particularly vulnerable or unusual.
- Be factual and measured. Don't use hype words like "moon", "explode", "massive".
- Don't give trading recommendations. Describe, don't prescribe.
- Use plain language, no emojis.
- Keep it under 350 words total."""


def load_config() -> dict:
    with open(CONFIG_PATH) as f:
        return yaml.safe_load(f)


def fetch_snapshot() -> list[dict]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""
            SELECT s.*
            FROM signals s
            INNER JOIN (
                SELECT pair, MAX(timestamp_utc) AS max_ts
                FROM signals GROUP BY pair
            ) latest ON s.pair = latest.pair AND s.timestamp_utc = latest.max_ts
            ORDER BY s.rank_24h ASC
        """).fetchall()
        return [dict(r) for r in rows]


def fetch_one_pair(pair_query: str) -> dict | None:
    q = pair_query.upper().strip().replace("USDT", "").rstrip("/").strip()
    target = f"{q}/USDT"
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM signals WHERE pair = ? ORDER BY timestamp_utc DESC LIMIT 1",
            (target,),
        ).fetchone()
        return dict(row) if row else None


def fetch_pulse() -> dict:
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


def format_snapshot_for_llm(signals: list[dict], pulse: dict) -> str:
    if not signals:
        return "No signal data available."
    lines = [
        f"Market snapshot — {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
        f"Pairs analyzed: {len(signals)}",
        "",
        "=== MARKET PULSE ===",
    ]
    dom = pulse.get("btc_dominance_pct")
    if dom is not None:
        delta = pulse.get("btc_dominance_delta_24h")
        trend = pulse.get("btc_dominance_trend", "—")
        lines.append(
            f"BTC dominance: {dom:.2f}% "
            + (f"({delta:+.2f}pp 24h, {trend})" if delta is not None else f"({trend})")
        )
    events = pulse.get("decorrelation_events", [])
    if events:
        lines.append(f"Decorrelation events ({len(events)}):")
        for e in events:
            lines.append(
                f"  {e['pair']} {e['direction']} BTC: "
                f"corr {e['corr_week_ago']:.2f} → {e['corr_now']:.2f} "
                f"(Δ{e['delta']:+.2f})"
            )
    else:
        lines.append("Decorrelation events: none")

    lines.append("")
    lines.append("=== PER-PAIR INDICATORS ===")
    for s in signals:
        corr = s.get("btc_correlation")
        corr_str = f"corr_btc={corr:+.2f}, " if corr is not None else ""
        lines.append(
            f"{s['pair']}: "
            f"${s['close_price']:.4f} ({s['pct_change_24h']:+.2f}% 24h), "
            f"RSI 1h={s['rsi_1h']:.0f}/4h={s['rsi_4h']:.0f}/1d={s['rsi_1d']:.0f}, "
            f"{s['ema_alignment']} trend ({s['dist_from_ema200_pct']:+.1f}% from EMA200), "
            f"{corr_str}"
            f"BB={s['bb_position']*100:.0f}%, vol={s['volume_ratio_20']:.1f}x, "
            f"{s['active_signal_count']} signals"
            + (f" ({s['signal_tags']})" if s['signal_tags'] else "")
        )
    return "\n".join(lines)


def format_pair_detail(s: dict) -> str:
    chg = s["pct_change_24h"]
    chg_icon = "📈" if chg >= 0 else "📉"
    dist = s["dist_from_ema200_pct"]
    ts = datetime.fromisoformat(s["timestamp_utc"].replace("Z", "+00:00"))
    corr = s.get("btc_correlation")

    lines = [
        f"{chg_icon} {s['pair']} @ ${s['close_price']:,.4f}",
        f"24h change: {chg:+.2f}%  |  Rank: #{s['rank_24h']}",
        f"As of: {ts.strftime('%H:%M:%S UTC')}",
        "",
        "━━━ Momentum ━━━",
        f"RSI 1h: {s['rsi_1h']:.0f}  |  4h: {s['rsi_4h']:.0f}  |  1d: {s['rsi_1d']:.0f}",
        "",
        "━━━ Trend ━━━",
        f"EMA alignment: {s['ema_alignment']}",
        f"vs EMA200: {dist:+.1f}%",
        f"EMA20/50/200: ${s['ema_20']:.2f} / ${s['ema_50']:.2f} / ${s['ema_200']:.2f}",
        "",
        "━━━ Volatility ━━━",
        f"Bollinger position: {s['bb_position']*100:.0f}% (0=lower, 100=upper)",
        f"ATR: {s['atr_pct']:.2f}% of price",
        f"ATR percentile: {s['atr_percentile']:.0f}% (rank vs history)",
        "",
        "━━━ Volume ━━━",
        f"Ratio: {s['volume_ratio_20']:.2f}x 20-period avg",
        f"Dollar volume: ${s['dollar_volume']:,.0f}",
        f"Spike flag: {'YES' if s['volume_spike_flag'] else 'no'}",
        "",
        "━━━ Correlation ━━━",
        f"BTC (30d): {corr:+.2f}" if corr is not None else "BTC: n/a",
        "",
        "━━━ Structure ━━━",
        f"24h high: ${s['high_24h']:,.4f} ({s['dist_from_high_24h_pct']:+.2f}% from current)",
        f"24h low:  ${s['low_24h']:,.4f} ({s['dist_from_low_24h_pct']:+.2f}% from current)",
        "",
        f"Active signals: {s['active_signal_count']}",
    ]
    if s["signal_tags"]:
        lines.append(f"Tags: {s['signal_tags']}")
    return "\n".join(lines)


def format_top_movers() -> str:
    signals = fetch_snapshot()
    if not signals:
        return "Scanner has no data yet."
    ranked = sorted(
        signals,
        key=lambda s: (-s["active_signal_count"], -abs(s["pct_change_24h"])),
    )
    top = ranked[:3]
    lines = ["🎯 Top 3 pairs with most active signals:", ""]
    for i, s in enumerate(top, 1):
        chg = s["pct_change_24h"]
        chg_icon = "📈" if chg >= 0 else "📉"
        lines.append(
            f"{i}. {chg_icon} {s['pair']} — {s['active_signal_count']} signals\n"
            f"   Price: ${s['close_price']:,.4f} ({chg:+.2f}% 24h)\n"
            f"   Trend: {s['ema_alignment']} ({s['dist_from_ema200_pct']:+.1f}% vs EMA200)\n"
            f"   RSI 1h/4h/1d: {s['rsi_1h']:.0f}/{s['rsi_4h']:.0f}/{s['rsi_1d']:.0f}"
            + (f"\n   Tags: {s['signal_tags']}" if s["signal_tags"] else "")
        )
        lines.append("")
    return "\n".join(lines).strip()


def format_pulse() -> str:
    pulse = fetch_pulse()
    if not pulse:
        return "No pulse data yet. Wait for first scan cycle."
    dom = pulse.get("btc_dominance_pct")
    delta = pulse.get("btc_dominance_delta_24h")
    trend = pulse.get("btc_dominance_trend", "—")
    correlations = pulse.get("correlations", {})
    events = pulse.get("decorrelation_events", [])

    lines = ["🌐 Market Pulse:", ""]
    if dom is not None:
        lines.append(f"BTC dominance: {dom:.2f}%")
        if delta is not None:
            direction = "rising" if delta > 0 else "falling" if delta < 0 else "flat"
            lines.append(f"24h change: {delta:+.2f}pp ({direction})")
        lines.append(f"Trend: {trend}")
        if trend == "rising":
            lines.append("  → Money flowing to BTC (risk-off)")
        elif trend == "falling":
            lines.append("  → Money flowing to alts (risk-on)")
    else:
        lines.append("BTC dominance: data not yet available")

    lines.append("")
    lines.append("━━━ Correlations (30d) ━━━")
    if correlations:
        corr_list = [(p, d.get("now"), d.get("delta")) for p, d in correlations.items() if d.get("now") is not None]
        corr_list.sort(key=lambda x: x[1] or 0, reverse=True)
        for pair, now, delta in corr_list:
            delta_str = f" (Δ {delta:+.2f})" if delta is not None else ""
            lines.append(f"  {pair}: {now:+.2f}{delta_str}")
    else:
        lines.append("  (not yet available)")

    lines.append("")
    if events:
        lines.append(f"⚠️  Decorrelation events: {len(events)}")
        for e in events:
            lines.append(
                f"  {e['pair']} {e['direction']} BTC: "
                f"{e['corr_week_ago']:+.2f} → {e['corr_now']:+.2f}"
            )
    else:
        lines.append("Decorrelation events: none (pairs moving with BTC normally)")

    return "\n".join(lines)


def help_text() -> str:
    return (
        "SignalScanner v1 — Commands:\n"
        "/summary        - AI market summary (~15-30s)\n"
        "/check PAIR     - detailed view of one pair (e.g. /check BTC)\n"
        "/top            - pairs with most active signals right now\n"
        "/pulse          - BTC dominance + correlations\n"
        "/help           - this message\n\n"
        "Automated alerts fire on:\n"
        "• 3+ signals converging on one pair\n"
        "• RSI extremes (<20 or >80)\n"
        "• Volume spikes (>4x average)\n"
        "• 24h moves >7%\n"
        "• Trend changes (mixed↔bullish↔bearish)\n"
        "• BTC dominance flips (rising↔falling)\n"
        "• Correlation breaks (pair decorrelates from BTC)"
    )


def query_ollama(prompt: str, cfg: dict) -> str:
    ai_cfg = cfg["ai_summary"]
    r = requests.post(
        f"{ai_cfg['ollama_url']}/api/chat",
        json={
            "model": ai_cfg["ollama_model"],
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "stream": False,
            "options": {"temperature": ai_cfg.get("temperature", 0.3)},
        },
        timeout=ai_cfg.get("timeout_seconds", 30),
    )
    r.raise_for_status()
    return r.json().get("message", {}).get("content", "").strip()


def generate_summary(cfg: dict) -> str:
    signals = fetch_snapshot()
    pulse = fetch_pulse()
    if not signals:
        return "Scanner has no data yet. Wait for first scan cycle."
    snapshot_text = format_snapshot_for_llm(signals, pulse)
    log.info(f"Asking Ollama for summary of {len(signals)} pairs + pulse...")
    t0 = time.time()
    try:
        summary = query_ollama(snapshot_text, cfg)
        log.info(f"Summary in {time.time()-t0:.1f}s, {len(summary)} chars")
        return summary
    except requests.exceptions.ConnectionError:
        return "Ollama is not running. Start it with: ollama serve"
    except Exception as e:
        log.error(f"Summary failed: {e}")
        return f"Summary failed: {e}"


def send_telegram(cfg: dict, text: str) -> bool:
    tg = cfg["telegram"]
    if not tg.get("token") or not tg.get("chat_id"):
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{tg['token']}/sendMessage",
            json={"chat_id": tg["chat_id"], "text": text},
            timeout=10,
        )
        return r.status_code == 200
    except Exception as e:
        log.error(f"TG send failed: {e}")
        return False


def handle_command(cfg: dict, text: str) -> None:
    parts = text.strip().split(None, 1)
    if not parts:
        return
    cmd = parts[0].lower().split("@")[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd == "/summary":
        log.info("Received /summary")
        send_telegram(cfg, "Generating market summary (local LLM, ~15-30s)...")
        send_telegram(cfg, generate_summary(cfg))

    elif cmd == "/check":
        log.info(f"Received /check {arg}")
        if not arg:
            send_telegram(cfg, "Usage: /check PAIR\nExample: /check BTC")
            return
        row = fetch_one_pair(arg)
        if row is None:
            send_telegram(
                cfg,
                f"No data for '{arg}'. Valid pairs: "
                + ", ".join(p.replace("/USDT", "") for p in cfg["pairs"]),
            )
        else:
            send_telegram(cfg, format_pair_detail(row))

    elif cmd == "/top":
        log.info("Received /top")
        send_telegram(cfg, format_top_movers())

    elif cmd == "/pulse":
        log.info("Received /pulse")
        send_telegram(cfg, format_pulse())

    elif cmd in ("/start", "/help"):
        send_telegram(cfg, help_text())

    else:
        log.debug(f"Ignored unknown command: {cmd}")


def daemon_loop(cfg: dict):
    tg = cfg["telegram"]
    token = tg["token"]
    last_update_id = 0
    log.info("Summarizer daemon started. Listening for Telegram commands...")

    while True:
        try:
            r = requests.get(
                f"https://api.telegram.org/bot{token}/getUpdates",
                params={"offset": last_update_id + 1, "timeout": 30},
                timeout=35,
            )
            if r.status_code != 200:
                time.sleep(5)
                continue
            for update in r.json().get("result", []):
                last_update_id = update["update_id"]
                msg = update.get("message", {})
                text = msg.get("text", "").strip()
                chat_id = msg.get("chat", {}).get("id")
                if not text or not chat_id:
                    continue
                if str(chat_id) != str(tg["chat_id"]):
                    log.warning(f"Ignoring message from unauthorized chat {chat_id}")
                    continue
                handle_command(cfg, text)
        except requests.exceptions.Timeout:
            continue
        except Exception as e:
            log.error(f"Daemon loop error: {e}")
            time.sleep(5)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--daemon", action="store_true",
                        help="Listen for /summary, /check, /top, /pulse commands via Telegram")
    args = parser.parse_args()
    cfg = load_config()
    if args.daemon:
        daemon_loop(cfg)
    else:
        print(generate_summary(cfg))


if __name__ == "__main__":
    main()
