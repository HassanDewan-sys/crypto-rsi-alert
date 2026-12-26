#!/usr/bin/env python3
"""
Crypto Daily RSI(14) Alert System (Wilder's Method)
- Primary data source: KuCoin public API (live price + 1day candles)
- Fallback data source: Binance public data API (data-api.binance.vision)
- Email: Gmail SMTP (secrets strictly from environment variables)
"""

from __future__ import annotations

import json
import os
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

# Config
COINS_FILE = Path(__file__).parent / "coins.json"
RSI_PERIOD = 14
RSI_THRESHOLD = 30.0
MIN_CANDLES = 200
CANDLE_DAYS_FETCH = 260  # Fetch extra days to guarantee >= 200 daily candles
REQUEST_TIMEOUT = 20
PKT = timezone(timedelta(hours=5), name="PKT")

KUCOIN_BASE = "https://api.kucoin.com"
BINANCE_DATA_BASE = "https://data-api.binance.vision"

USER_AGENT = "crypto-rsi-alert-bot/1.0"


class KuCoinBlockedError(RuntimeError):
    """Raised when KuCoin blocks the request (e.g. code 400302 or HTTP 403/451)."""


def http_get_json(url: str, timeout: int = REQUEST_TIMEOUT) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    return json.loads(raw)


def load_coins() -> list[str]:
    if not COINS_FILE.exists():
        raise FileNotFoundError(f"Coins file not found: {COINS_FILE}")
    data = json.loads(COINS_FILE.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not data:
        raise ValueError("coins.json must be a non-empty JSON array of coin symbols.")
    return [str(c).strip().upper() for c in data if str(c).strip()]


def fetch_kucoin_candles_and_price(coin: str) -> tuple[list[float], float]:
    """
    Fetch daily (1day) candles and live price from KuCoin.
    KuCoin returns candles NEWEST-FIRST -> we reverse to OLDEST-FIRST.
    Candle format: [time, open, close, high, low, volume, turnover]
    """
    symbol = f"{coin}-USDT"
    now_sec = int(time.time())
    start_sec = now_sec - (CANDLE_DAYS_FETCH * 86400)

    kline_url = (
        f"{KUCOIN_BASE}/api/v1/market/candles"
        f"?type=1day&symbol={urllib.parse.quote(symbol)}"
        f"&startAt={start_sec}&endAt={now_sec}"
    )
    ticker_url = (
        f"{KUCOIN_BASE}/api/v1/market/orderbook/level1"
        f"?symbol={urllib.parse.quote(symbol)}"
    )

    try:
        kline_resp = http_get_json(kline_url)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        if exc.code in (403, 451) or "400302" in body:
            raise KuCoinBlockedError(f"KuCoin HTTP {exc.code} for {symbol}: {body[:200]}") from exc
        raise RuntimeError(f"KuCoin HTTP error {exc.code} for {symbol}: {body[:200]}") from exc

    code = str(kline_resp.get("code", ""))
    if code == "400302":
        raise KuCoinBlockedError(f"KuCoin blocked (400302) for {symbol}: {kline_resp.get('msg', '')}")
    if code != "200000":
        raise RuntimeError(f"KuCoin API error {code} for {symbol}: {kline_resp.get('msg', '')}")

    candles = kline_resp.get("data")
    if not isinstance(candles, list) or len(candles) < MIN_CANDLES:
        raise RuntimeError(
            f"KuCoin returned insufficient candles for {symbol}: "
            f"{len(candles) if isinstance(candles, list) else 0} (need >= {MIN_CANDLES})"
        )

    # KuCoin returns newest-first -> reverse to oldest-first
    candles_oldest_first = list(reversed(candles))
    closes = [float(c[2]) for c in candles_oldest_first]

    # Fetch live ticker price and ensure current candle reflects it
    try:
        ticker_resp = http_get_json(ticker_url)
        t_code = str(ticker_resp.get("code", ""))
        if t_code == "400302":
            raise KuCoinBlockedError(f"KuCoin ticker blocked (400302) for {symbol}")
        if t_code == "200000" and ticker_resp.get("data") and ticker_resp["data"].get("price") is not None:
            live_price = float(ticker_resp["data"]["price"])
            closes[-1] = live_price
        else:
            live_price = closes[-1]
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        if exc.code in (403, 451) or "400302" in body:
            raise KuCoinBlockedError(f"KuCoin ticker HTTP {exc.code} for {symbol}") from exc
        live_price = closes[-1]

    return closes, live_price


def fetch_binance_candles_and_price(coin: str) -> tuple[list[float], float]:
    """
    Fallback: Fetch daily (1d) candles and live price from Binance public data API.
    Binance returns candles OLDEST-FIRST.
    Candle format: [open_time, open, high, low, close, volume, ...]
    """
    symbol = f"{coin}USDT"
    kline_url = (
        f"{BINANCE_DATA_BASE}/api/v3/klines"
        f"?symbol={urllib.parse.quote(symbol)}&interval=1d&limit={CANDLE_DAYS_FETCH}"
    )
    ticker_url = (
        f"{BINANCE_DATA_BASE}/api/v3/ticker/price"
        f"?symbol={urllib.parse.quote(symbol)}"
    )

    candles = http_get_json(kline_url)
    if not isinstance(candles, list) or len(candles) < MIN_CANDLES:
        raise RuntimeError(
            f"Binance returned insufficient candles for {symbol}: "
            f"{len(candles) if isinstance(candles, list) else 0} (need >= {MIN_CANDLES})"
        )

    closes = [float(c[4]) for c in candles]

    ticker = http_get_json(ticker_url)
    live_price = float(ticker["price"])
    closes[-1] = live_price

    return closes, live_price


def calculate_wilder_rsi(closes: list[float], period: int = RSI_PERIOD) -> float:
    """
    Calculate RSI using Wilder's smoothing method.
    Expects `closes` ordered OLDEST-FIRST.
    """
    if len(closes) < period + 1:
        raise ValueError(f"Need at least {period + 1} closes to compute RSI({period}), got {len(closes)}")

    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [max(d, 0.0) for d in deltas]
    losses = [max(-d, 0.0) for d in deltas]

    # Initial simple average over the first `period` changes
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    # Wilder's smoothing for remaining values
    for i in range(period, len(deltas)):
        avg_gain = ((avg_gain * (period - 1)) + gains[i]) / period
        avg_loss = ((avg_loss * (period - 1)) + losses[i]) / period

    if avg_loss == 0.0:
        return 100.0 if avg_gain > 0.0 else 50.0

    rs = avg_gain / avg_loss
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi


def fetch_all_coins(coins: list[str]) -> tuple[list[dict[str, Any]], str, str]:
    """
    Try KuCoin first for all coins. If KuCoin is blocked (400302 / 403 / 451),
    fall back to Binance public data API.
    Returns: (results, source_label, fallback_note)
    """
    use_binance = False
    fallback_note = ""
    results: list[dict[str, Any]] = []

    for coin in coins:
        if not use_binance:
            try:
                closes, price = fetch_kucoin_candles_and_price(coin)
                rsi = calculate_wilder_rsi(closes, RSI_PERIOD)
                results.append(
                    {
                        "coin": coin,
                        "pair": f"{coin}/USDT",
                        "price": price,
                        "rsi": rsi,
                        "candles": len(closes),
                        "source": "KuCoin",
                    }
                )
                continue
            except KuCoinBlockedError as exc:
                print(f"[WARN] KuCoin blocked: {exc}. Switching to Binance public data.", flush=True)
                use_binance = True
                fallback_note = f"KuCoin blocked ({exc}). Fallback used: Binance (data-api.binance.vision)."
                results.clear()
                break

    if use_binance:
        for coin in coins:
            closes, price = fetch_binance_candles_and_price(coin)
            rsi = calculate_wilder_rsi(closes, RSI_PERIOD)
            results.append(
                {
                    "coin": coin,
                    "pair": f"{coin}/USDT",
                    "price": price,
                    "rsi": rsi,
                    "candles": len(closes),
                    "source": "Binance (data-api.binance.vision)",
                }
            )
        return results, "Binance (data-api.binance.vision)", fallback_note

    return results, "KuCoin", ""


def format_price(price: float) -> str:
    if price >= 1000:
        return f"${price:,.2f}"
    if price >= 1:
        return f"${price:,.4f}"
    return f"${price:,.6f}"


def send_email(subject: str, text_body: str, html_body: str) -> None:
    email_user = os.environ.get("EMAIL_USER", "").strip()
    email_pass = os.environ.get("EMAIL_PASS", "").strip()
    email_to = os.environ.get("EMAIL_TO", "").strip()

    missing = [k for k, v in [("EMAIL_USER", email_user), ("EMAIL_PASS", email_pass), ("EMAIL_TO", email_to)] if not v]
    if missing:
        raise RuntimeError(f"Missing required email environment variables: {', '.join(missing)}")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = email_user
    msg["To"] = email_to
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    context = ssl.create_default_context()
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=context, timeout=30) as server:
        server.login(email_user, email_pass)
        server.send_message(msg)


def build_email_bodies(
    rows: list[dict[str, Any]],
    pkt_time_str: str,
    source_label: str,
    fallback_note: str,
    is_test: bool,
) -> tuple[str, str, str]:
    if is_test:
        subject = f"[TEST] Crypto RSI(14) Report - {len(rows)} Coins ({source_label})"
        heading = "Test Email: Sab Coins ka Live Price & Daily RSI(14)"
    else:
        coins_list = ", ".join(r["coin"] for r in rows)
        subject = f"RSI ALERT (<= {int(RSI_THRESHOLD)}): {coins_list} [{source_label}]"
        heading = f"Crypto RSI Alert: RSI <= {RSI_THRESHOLD:.0f}"

    text_lines = [
        heading,
        f"Time (Pakistan): {pkt_time_str}",
        f"Data Source: {source_label}",
    ]
    if fallback_note:
        text_lines.append(f"Note: {fallback_note}")
    text_lines.append("")
    text_lines.append(f"{'Coin':<10} {'Price':>14} {'RSI(14)':>10} {'Candles':>9}")
    text_lines.append("-" * 46)
    for r in rows:
        text_lines.append(
            f"{r['pair']:<10} {format_price(r['price']):>14} {r['rsi']:>10.2f} {r['candles']:>9}"
        )

    table_rows_html = []
    for r in rows:
        highlight = "background:#ffe5e5;color:#b00020;font-weight:bold;" if r["rsi"] <= RSI_THRESHOLD else ""
        table_rows_html.append(
            f"<tr style='{highlight}'>"
            f"<td style='padding:8px 12px;border-bottom:1px solid #ddd;'>{r['pair']}</td>"
            f"<td style='padding:8px 12px;border-bottom:1px solid #ddd;text-align:right;'>{format_price(r['price'])}</td>"
            f"<td style='padding:8px 12px;border-bottom:1px solid #ddd;text-align:right;'>{r['rsi']:.2f}</td>"
            f"<td style='padding:8px 12px;border-bottom:1px solid #ddd;text-align:right;'>{r['candles']}</td>"
            f"</tr>"
        )

    note_html = (
        f"<p style='color:#9a5b00;background:#fff8e1;padding:8px 12px;border-radius:6px;'>{fallback_note}</p>"
        if fallback_note
        else ""
    )

    html_body = f"""\
<html>
  <body style="font-family:Arial,sans-serif;color:#222;line-height:1.5;">
    <h2 style="margin-bottom:4px;">{heading}</h2>
    <p style="margin:0 0 12px 0;color:#555;">
      <strong>Time (Pakistan):</strong> {pkt_time_str}<br>
      <strong>Data Source:</strong> {source_label}
    </p>
    {note_html}
    <table style="border-collapse:collapse;width:100%;max-width:520px;border:1px solid #ddd;">
      <thead>
        <tr style="background:#f5f5f5;">
          <th style="padding:8px 12px;text-align:left;border-bottom:2px solid #ccc;">Coin</th>
          <th style="padding:8px 12px;text-align:right;border-bottom:2px solid #ccc;">Price</th>
          <th style="padding:8px 12px;text-align:right;border-bottom:2px solid #ccc;">RSI (14)</th>
          <th style="padding:8px 12px;text-align:right;border-bottom:2px solid #ccc;">Candles</th>
        </tr>
      </thead>
      <tbody>
        {''.join(table_rows_html)}
      </tbody>
    </table>
    <p style="font-size:12px;color:#777;margin-top:16px;">
      Method: Daily (1day) Wilder RSI(14), oldest-first, including current live candle.
    </p>
  </body>
</html>
"""
    return subject, "\n".join(text_lines), html_body


def main() -> int:
    is_test = (
        os.environ.get("TEST_EMAIL", "").strip().lower() in ("true", "1", "yes")
        or "--test-email" in sys.argv
    )
    dry_run = "--dry-run" in sys.argv

    coins = load_coins()
    pkt_now = datetime.now(PKT)
    pkt_time_str = pkt_now.strftime("%Y-%m-%d %H:%M:%S PKT")

    print(f"Checking {len(coins)} coins at {pkt_time_str} (test_email={is_test}, dry_run={dry_run})", flush=True)

    results, source_label, fallback_note = fetch_all_coins(coins)

    print(f"\nData Source: {source_label}", flush=True)
    if fallback_note:
        print(f"Fallback Note: {fallback_note}", flush=True)
    print(f"{'Coin':<10} {'Price':>14} {'RSI(14)':>10} {'Candles':>9}", flush=True)
    print("-" * 46, flush=True)
    for r in results:
        flag = " <-- ALERT!" if r["rsi"] <= RSI_THRESHOLD else ""
        print(f"{r['pair']:<10} {format_price(r['price']):>14} {r['rsi']:>10.2f} {r['candles']:>9}{flag}", flush=True)

    alerts = [r for r in results if r["rsi"] <= RSI_THRESHOLD]

    if dry_run:
        print(f"\n[DRY RUN] Would send email: is_test={is_test}, alerts={len(alerts)}", flush=True)
        return 0

    if is_test:
        subject, text_body, html_body = build_email_bodies(results, pkt_time_str, source_label, fallback_note, is_test=True)
        send_email(subject, text_body, html_body)
        print("\n[OK] Test email sent successfully.", flush=True)
    elif alerts:
        subject, text_body, html_body = build_email_bodies(alerts, pkt_time_str, source_label, fallback_note, is_test=False)
        send_email(subject, text_body, html_body)
        print(f"\n[OK] Alert email sent for {len(alerts)} coin(s).", flush=True)
    else:
        print(f"\n[OK] No coin has RSI <= {RSI_THRESHOLD:.0f}. No email sent.", flush=True)

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"\n[FAIL] {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
