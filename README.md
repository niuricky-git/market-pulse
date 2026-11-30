# Market Pulse — Global & Taiwan Market Monitor

A lightweight, mobile-first static dashboard tracking global equity indices, US Treasury yields, FX rates, Taiwan institutional chips, 7-tier dynamic market/stock action signals, upcoming US/TW market events, and tracked stock quotes.

## Architecture

- **Daily Automated Updates (V3.2 Core-Floor Engine)**: GitHub Actions runs [`scripts/fetch_market_data.py`](scripts/fetch_market_data.py) at **Taipei 15:25** (after TWSE/TAIFEX close & chips), **21:15** (after TWSE margin balance release), and **06:30** (after US market close; Saturday 06:30 completes weekly TW+US confirmation) to refresh [`data/market_data.json`](data/market_data.json) using split/dividend-adjusted technicals, per-table date isolation, weekly-confirmed regime lock (`±1%` MA240 hysteresis), turnover-normalized chips, relative 10Y Treasury 120MA rate-shock (bps), holiday-aware Data Health Circuit Breaker (preserving healthy state on freeze), Taipei-timezone 48h news catalyst filtering, and auto-rolling market calendar events.
- **Proactive Dual-Channel Alerts (Atomic Delivery Ack via Private GitHub Secrets)**: [`scripts/send_alerts.py`](scripts/send_alerts.py) dispatches edge-triggered & cooldown-deduplicated alerts (weekly TW/US rating flips, key price crossings, sharp moves, catalyst news, and D-0/D-1 macro event reminders) and records `sentKeys` / `alertCooldowns` in `data/alert_state.json` **only after delivery succeeds**:
  - **Gmail SMTP**: Set repository secrets `GMAIL_USER`, `GMAIL_APP_PASSWORD`, and optionally `ALERT_TO_EMAIL`.
  - **ntfy Mobile Push**: Set repository secret `NTFY_TOPIC` (and optionally `NTFY_SERVER`, `NTFY_TOKEN`).
- **Client-Side Zero-Knowledge Vault**: Private portfolio overlays are stored as AES-256-GCM ciphertext (`PBKDF2-SHA256`, 200,000 iterations) in `data/vault.enc.json` and decrypted solely inside the browser via the Web Crypto API.
- **Pre-Deploy Verification & Zero Server Required**: CI validates unit tests (`tests/test_market_pulse.py`), JSON schemas, and JS/Python syntax before injecting asset cache-busting and deploying to GitHub Pages.
