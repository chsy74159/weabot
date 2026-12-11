# Weabot 2.0 — Polymarket METAR/NOAA Quant Engine & Console

Weabot 2.0 is a clean-slate quantitative trading engine and React/TypeScript monitoring console designed specifically for Polymarket daily temperature markets that align strictly with **free, verifiable NOAA / METAR airport settlement observations**.

---

## Core Design Principles

1. **METAR/NOAA Free Exact Alignment (`TRADABLE_NOAA_METAR` vs `OBSERVE_ONLY`)**
   - Every Polymarket Gamma event is verified against `resolutionSource` and `StationRegistry` (exact airport coordinates & elevations—never city centers).
   - Events settling on `weather.gov/wrh/timeseries?site=<ICAO>` with a matching NOAA METAR station are marked `TRADABLE_NOAA_METAR`.
   - Events settling on Weather Underground (e.g., Taipei `RCSS`, Jinan `ZSJN`), Hong Kong Observatory (`HKO`), unregistered cities, or mismatched ICAOs are automatically marked `OBSERVE_ONLY` and hard-blocked in `PreTradeRiskGate`.
   - US ASOS stations (`°F`) decode METAR `RMK` `T-group` (`0.1°C`) + 6-hour max/min remarks + NWS API observations using `Decimal` `ROUND_HALF_UP`; stations lacking `T-group` track conservative `[min, max]` quantization bounds (`QUANTIZED_F`).

2. **Deterministic Domain Core + Virtual Clock + Position Guardian**
   - Zero I/O and zero wall-clock calls inside `src/weabot/domain/` and `src/weabot/strategies/`.
   - Joint event-level integer bucket partition validator (`validate_event_partition`) prevents date-number regex traps, open-top self-locking, and unguarded upper-bound fake-drop entries.
   - `PositionGuardian` provides real-time stop-loss (on station thermal breach, rival bucket breakout, or price drawdown) and `0.998` binary-mirrored capital reflow.

3. **Pure Live Pre-Flight WAL OMS & Offline Replay Harness**
   - Production runs strictly as a **pure live trading engine** backed by `data/live.db` (SQLite WAL). Without `POLYMARKET_PRIVATE_KEY`, the console starts in read-only observation mode and blocks automated trading (`Start Bot`).
   - Every order writes `SIGNED_PENDING` (with deterministic EIP-712 `order_hash` and atomic live USDC reservation + station-local-date city cap check) *before* HTTP POST.
   - `status="delayed"` transitions to `LIVE_DELAYED` for reconciliation instead of triggering duplicate re-buys; GTD chain expirations pad `> now + 60s` while enforcing local deadlines.
   - Deterministic historical replay (`ReplayHarness` + `SimulatedBookGateway`) is preserved strictly as an offline test/verification utility.

4. **VPS-First Security & Operations**
   - `API_AUTH_TOKEN` is required whenever `HOST` is non-loopback (unless `ALLOW_INSECURE_REMOTE=true`).
   - Private keys and API tokens are read-only from `.env` and never transmitted to or editable from the browser.
   - Standard TLS verification (`certifi`) is enforced across all REST and WebSocket adapters.

---

## Local Quickstart

```bash
# 1. Configure environment
cp .env.example .env

# 2. Install Python package (Python >= 3.12)
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

# 3. Build TypeScript + React + Vite frontend
cd web && npm install && npm run build && cd ..

# 4. Run tests
pytest -v

# 5. Start server
weabot
```

Open `http://127.0.0.1:8001` in your browser.

---

## VPS Deployment

### Option A: Docker Compose + Caddy (Recommended)

1. Copy `.env.example` to `.env`, set `WEABOT_DOMAIN`, generate a strong `API_AUTH_TOKEN`, and configure wallet/proxy settings if needed.
2. Prepare host bind-mount directories owned by the container runtime user (`weabot`, UID/GID `10001`):
   ```bash
   mkdir -p data logs && sudo chown -R 10001:10001 data logs
   ```
3. Start the containers (`docker-compose.yml` mounts `./data:/app/data` and `./logs:/app/logs`, keeping host-side `deploy/backup-sqlite.sh` compatible):
   ```bash
   docker compose up -d --build
   ```
4. Caddy (`deploy/Caddyfile`) proxies `${WEABOT_DOMAIN}` to `weabot:8001` with automatic HTTPS.

### Option B: Linux `systemd`

1. Install into `/opt/weabot` with `.venv` and built `web/dist`.
2. Copy `deploy/weabot.service` to `/etc/systemd/system/weabot.service`, configure `/opt/weabot/.env`, and enable:
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now weabot
   ```
