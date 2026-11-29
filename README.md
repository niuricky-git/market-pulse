# Market Pulse — Global & Taiwan Market Monitor

A lightweight, mobile-first static dashboard tracking global equity indices, US Treasury yields, FX rates, Taiwan institutional chips, technical moving averages, and tracked stock quotes.

## Architecture

- **Daily Automated Updates**: GitHub Actions runs [`scripts/fetch_market_data.py`](scripts/fetch_market_data.py) every trading day (after Taiwan market close and after US market close) to refresh [`data/market_data.json`](data/market_data.json).
- **Client-Side Zero-Knowledge Vault**: Optional private portfolio overlays are stored strictly as AES-256-GCM ciphertext (`PBKDF2-SHA256`, 200,000 iterations) in `data/vault.enc.json` and decrypted solely inside the browser via the Web Crypto API.
- **No Server Required**: Hosted natively as a PWA on GitHub Pages.
