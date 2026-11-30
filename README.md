# Market Pulse — Global & Taiwan Market Monitor

A lightweight, mobile-first static dashboard tracking global equity indices, US Treasury yields, FX rates, Taiwan institutional chips, 7-tier dynamic market/stock action signals, upcoming US/TW market events, and tracked stock quotes.

## Architecture

- **Daily Automated Updates (V3.1 Backtest-Calibrated Core-Floor Engine)**: GitHub Actions runs [`scripts/fetch_market_data.py`](scripts/fetch_market_data.py) every trading day (Taipei 14:40 after TWSE/TAIFEX close & Taipei 06:30 after US market close) to refresh [`data/market_data.json`](data/market_data.json), evaluate V3.1 7-tier Core-Floor signals (trend-first MA60/MA200/MA240 structure, ±1% annual-MA hysteresis, relative 10Y Treasury 120MA rate-shock in bps, 45%–100% Core-Floor equity bands, and weekly-close confirmation), run a **Taiwan & US holiday-aware Data Health Circuit Breaker** (freezing trading push alerts on stale/broken feeds without false-triggering during Lunar New Year or NYSE holidays), scan stock/macro breaking news, and detect event-driven alerts.
- **Proactive Dual-Channel Alerts (Optional via Private GitHub Secrets)**: [`scripts/send_alerts.py`](scripts/send_alerts.py) dispatches deduplicated alerts (rating flips, strong buy/sell triggers, key price levels, sharp moves, major news, and D-0/D-1 macro event reminders) via:
  - **Gmail SMTP**: Set repository secrets `GMAIL_USER`, `GMAIL_APP_PASSWORD`, and optionally `ALERT_TO_EMAIL`.
  - **ntfy Mobile Push**: Set repository secret `NTFY_TOPIC` (and optionally `NTFY_SERVER`, `NTFY_TOKEN`).
- **Client-Side Zero-Knowledge Vault**: Private portfolio overlays are stored strictly as AES-256-GCM ciphertext (`PBKDF2-SHA256`, 200,000 iterations) in `data/vault.enc.json` and decrypted solely inside the browser via the Web Crypto API.
- **No Server Required**: Hosted natively as a PWA on GitHub Pages.
