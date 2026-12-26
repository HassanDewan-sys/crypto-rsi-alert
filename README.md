# Crypto Daily RSI(14) Alert System

Free crypto RSI alert system running on **GitHub Actions** with a mobile-friendly **GitHub Pages** Test Email button.

## Features
- Tracks 10 USDT pairs listed in [`coins.json`](coins.json) (easily editable).
- Runs every 2 hours via GitHub Actions (`cron: "0 */2 * * *"`).
- Primary data source: **KuCoin public API** (live price + daily `1day` candles, reversed from newest-first to oldest-first).
- Fallback data source: **Binance public data** (`data-api.binance.vision`) if KuCoin is blocked (e.g. error `400302`).
- Uses at least 200 daily candles including the current live candle.
- Calculates **Daily RSI(14)** using Wilder's smoothing method.
- Sends email via Gmail SMTP when `RSI <= 30`, or for all coins when triggered with `test_email=true`.
- Fails loudly if data cannot be fetched.

## Required GitHub Secrets
Go to **Repo Settings → Secrets and variables → Actions → New repository secret**:
- `EMAIL_USER` — Gmail sender address
- `EMAIL_PASS` — Gmail App Password (16 characters, spaces optional)
- `EMAIL_TO` — Receiver email address

> Never put email addresses, passwords, or tokens in code, README, or commits.
