# Binance Events Telegram Bot

A public, bilingual (**Bengali + English**), read-only Telegram bot that tracks official Binance events with strict fact verification, rank-table reconciliation, live Spot Tournament leaderboard alerts, and on-chain ERC-20 mint participant counting for DeFi vaults.

- **Not an official Binance bot.** Reads only public official Binance pages (`https://www.binance.com/`, `https://web3.binance.com/`) and public blockchains (Ethereum & BNB Smart Chain via read-only JSON-RPC).
- **Read-only security:** Never asks for, stores, or uses any seed phrase, private key, wallet login, or Binance password.

---

## Project Structure

Matches the specification layout with two small helper modules (`bot/formatting.py` for UTC+Dhaka & the 5 event-type templates, and `bot/checkers/http_client.py` for host-allowlisted Binance requests with backoff):

```text
binance-events-bot/
├── bot/
│   ├── main.py                # Single-worker startup, long polling, scheduler, 5m heartbeat
│   ├── config.py              # Pydantic env validation (Supabase Transaction Pooler + fallbacks) + log redaction
│   ├── db.py                  # Async psycopg v3 pool (min=1, max=5, prepare_threshold=None, transactional _tx()) & queries
│   ├── i18n.py                # All Bengali (bn) + English (en) strings in one file
│   ├── formatting.py          # UTC + Asia/Dhaka formatting + 5 event detail templates (+ Team variant)
│   ├── checkers/
│   │   ├── http_client.py     # Official binance.com / web3.binance.com client + backoff
│   │   ├── announcements.py   # Official Binance CMS announcements checker & parsers
│   │   ├── alpha.py           # Binance Alpha events & live Alpha Points threshold checker
│   │   ├── web3.py            # Binance Wallet Discover (DeFi / Booster) checker
│   │   ├── leaderboard.py     # Spot Tournament leaderboard poller + SHA256 change alerts
│   │   └── onchain.py         # ERC-20 Mint log scanner (<=5,000 blocks/chunk, -12 reorg safety)
│   ├── handlers/
│   │   ├── start.py           # Language selection on first /start, /menu, free-text fallback
│   │   ├── browse.py          # Category -> Sub-category -> Event list -> Detail -> Refresh
│   │   ├── settings.py        # Language toggle, Notifications ON/OFF, About / Disclaimer
│   │   └── admin.py           # Admin panel, Manage Admins, Edit+Lock, Hide/Delete, 13-step Wizard
│   └── services/
│       ├── notify.py          # Rate-limited broadcast (25 msg/s), 429 retry, 403 block handling
│       └── events.py          # Pre-publish checklist, rank sum reconciliation, core hash, locking
├── db/
│   └── schema.sql             # PostgreSQL schema, indexes, and exact 3-category tree
├── tests/
│   └── test_acceptance.py     # Full automated verification of all 12 acceptance tests (§14)
├── requirements.txt
├── .env.example
├── Procfile
├── render.yaml
├── railway.json
└── README.md
```

---

## Step-by-Step Setup Guide

### 1. Create Your Telegram Bot & Get `BOT_TOKEN`
1. Open Telegram and start a chat with **[@BotFather](https://t.me/BotFather)**.
2. Send `/newbot`.
3. Choose a display name (e.g., `Binance Events Tracker`) and a username ending in `bot` (e.g., `my_binance_events_bot`).
4. Copy the HTTP API token BotFather gives you — this is your `BOT_TOKEN`.
5. *(Optional)* Send `/setcommands` to BotFather and register:
   ```text
   start - Choose language and open Main Menu
   menu - Open Main Menu
   ```
   *(Do not list `/admin` publicly.)*

### 2. Get Your Numeric Telegram User ID (`OWNER_TELEGRAM_ID`)
1. Open Telegram and send `/start` to **[@userinfobot](https://t.me/userinfobot)** or **[@getmyid_bot](https://t.me/getmyid_bot)**.
2. Copy your numeric **Id** (e.g., `123456789`).
3. Set `OWNER_TELEGRAM_ID=123456789` in your environment variables.
   - On first startup, the bot automatically seeds this user ID into `admins` with role `owner`.
   - Only the owner can appoint or remove admins.

### 3. Create Supabase Project, Run `db/schema.sql`, & Get `DATABASE_URL` (Transaction Pooler)
1. Go to [https://supabase.com](https://supabase.com) and create a new project.
2. Open **SQL Editor** in Supabase, paste the entire contents of [`db/schema.sql`](db/schema.sql), and click **Run**.
   - **`db/schema.sql` is the ONE complete database SQL file** — no separate migration files are needed.
   - Safe to run on a brand-new empty database **and** safe to re-run anytime on an existing live database (idempotent, zero data loss; never drops tables or deletes data).
   - *(Run `db/schema.sql` directly in the Supabase SQL Editor — **not** through the transaction pooler. On startup, the bot verifies connectivity, tables, columns, and check constraints and logs a clear warning if `db/schema.sql` needs re-running.)*
3. In your Supabase dashboard, click **Connect** → choose **Transaction pooler** (chosen by owner for Render compatibility):
   - Copy the URI, replace `[YOUR-PASSWORD]` with your database password (URL-encode special characters if any), and append `?sslmode=require`.
   - Host format: `aws-<n>-<region>.pooler.supabase.com`
   - Port: **`6543`**
   - Username: `postgres.<project-ref>` (contains a dot)
   - Example:
     ```text
     postgresql://postgres.<project-ref>:<YOUR_DB_PASSWORD>@aws-0-<region>.pooler.supabase.com:6543/postgres?sslmode=require
     ```
   - Paste this value into your Render (or Railway) **Environment** tab as `DATABASE_URL`. Never commit it to Git.
   - **Honest engineering note:** Supabase's Direct endpoint (`db.<project-ref>.supabase.co:5432`) is IPv6-only and cannot be reached from Render (no outbound IPv6). The bot is explicitly built for Supabase **Transaction pooler** (`prepare_threshold=None` disables psycopg prepared statements for Supavisor/PgBouncer compatibility; every unit of work runs inside one explicit transaction with `SET LOCAL statement_timeout`, zero session state, checkout health checks, and a small `min=1, max=5` client pool). Session pooler (`*.pooler.supabase.com:5432`) and Direct (`db.<project-ref>.supabase.co:5432`) with `?sslmode=require` are also accepted as fallbacks if you ever switch hosts without changing code.

### 4. Get Read-Only RPC Keys for Ethereum & BSC (`ETH_RPC_URL`, `BSC_RPC_URL`)
> **Read-only keys only.** Never use a wallet seed phrase or private key.

1. Create a free account at **[Alchemy](https://www.alchemy.com/)** or **[Infura](https://www.infura.io/)**.
2. Create an app for **Ethereum Mainnet** and copy its HTTPS RPC URL:
   - e.g. `https://eth-mainnet.g.alchemy.com/v2/<YOUR_API_KEY>` → set as `ETH_RPC_URL`
3. Create an app for **BNB Smart Chain (BSC) Mainnet** and copy its HTTPS RPC URL:
   - e.g. `https://bnb-mainnet.g.alchemy.com/v2/<YOUR_API_KEY>` → set as `BSC_RPC_URL`
4. Keep these keys **only** in `.env` (local) or Render/Railway environment variables. They are automatically redacted from logs. If a primary RPC fails, the bot falls back to public RPCs (PublicNode, Tenderly, Blast) with a 10-minute cooldown on HTTP 429.

### 4b. Optional Free CoinGecko Demo API Key (`COINGECKO_API_KEY`)
> **Optional.** Live USDT prices work without any key via public spot exchange tickers (`Binance GCP` -> `OKX` -> `Bybit` -> `Kraken` -> `Coinbase` -> `Binance Futures` -> `CoinGecko`).

- If you also want a dedicated free CoinGecko quota (avoiding shared cloud-IP 429 limits on Render), create a free Demo API key at **[CoinGecko Developer Dashboard](https://www.coingecko.com/en/api)** and set `COINGECKO_API_KEY` in Render/Railway Environment Variables.
- When set, the bot sends the `x-cg-demo-api-key` header and automatically redacts the key from all logs and `.txt` exports. If unset, the keyless path runs unchanged.

---

## Local Development

```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# Linux/macOS:
# source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
# Edit .env with your real values (never commit .env!)

python -m bot.main
```

---

## Deploying to Render (Web Service with `/healthz` Keep-Awake, or Paid Worker)

> **Single-Instance Rule:** Always run **exactly 1 instance** (`numInstances: 1`). Never run two polling instances with the same `BOT_TOKEN`.

1. Push this repository to a **PRIVATE** GitHub repository (make sure `.env` is NOT committed; it is listed in `.gitignore`).
2. Log in to [https://render.com](https://render.com) → **New + → Blueprint** (or **Web Service**).
3. Render reads [`render.yaml`](render.yaml) automatically:
   - Service type: **Web Service** (runs both Telegram long polling and the lightweight stdlib `asyncio` HTTP health server in the same process)
   - Build command: `pip install -r requirements.txt`
   - Start command: `python -m bot.main`
   - Health check path: `/healthz` (`PORT` is set automatically by Render)
4. In the Render dashboard **Environment** tab, add the secret variables:
   - `BOT_TOKEN`
   - `OWNER_TELEGRAM_ID`
   - `DATABASE_URL` *(Supabase **Transaction pooler**, `*.pooler.supabase.com:6543`, username `postgres.<project-ref>`, `?sslmode=require`)*
   - `ETH_RPC_URL` *(optional read-only key)*
   - `BSC_RPC_URL` *(optional read-only key)*
   - `TZ=Asia/Dhaka`
   - `LOG_LEVEL=INFO`
5. Deploy and copy your public Render URL (e.g., `https://<your-service>.onrender.com`).

### Keeping Render Free Web Service Awake (External Cron Job)

1. Your public health-check link is:
   ```text
   https://<your-service>.onrender.com/healthz
   ```
   *(Aliases `/health` and `/` also return the same secret-free JSON; both `GET` and `HEAD` are supported.)*
2. On an external cron-job service (e.g., cron-job.org, UptimeRobot, Better Stack), create a monitor calling that exact URL every **10 minutes** using **GET**.
3. Configure failure alerts if the endpoint returns **non-200** or times out. Set the request timeout to **>= 60 seconds** if the cron service allows it (the first ping after a cold sleep can take 30–60s to wake a free service).
4. **Why `"degraded"` still returns HTTP 200:** When the process is alive and serving, `/healthz` returns HTTP `200` with `"status": "ok"` (or `"status": "degraded"` if a Binance checker or DB is temporarily failing). Keeping HTTP `200` on degraded prevents cron pings from being treated as dead-service failures while still reporting `"degraded"` in the JSON body (and logging full details privately inside `/admin → 🧾 Error Logs`). Non-200 is only returned if the process itself cannot serve.
5. **Honest reliability note:** External pinging keeps a Render Free Web Service awake most of the time, but if Render changes free-tier rules or you need a bot that can **never** sleep, upgrade to a **paid Background Worker** or **paid Web Service**. The `/healthz` endpoint still works for monitoring on either plan.

---

## Deploying to Railway

1. Push this repository to a **PRIVATE** GitHub repo (without `.env`).
2. Log in to [https://railway.app](https://railway.app) → **New Project → Deploy from GitHub Repo**.
3. Railway automatically reads [`railway.json`](railway.json):
   - Start command: `python -m bot.main`
   - Healthcheck path: `/healthz` (timeout 60s, binds to Railway's `PORT` env var)
   - Restart policy: `ALWAYS`
4. Go to your service's **Variables** tab and add:
   - `BOT_TOKEN`
   - `OWNER_TELEGRAM_ID`
   - `DATABASE_URL` *(Supabase **Transaction pooler**, `*.pooler.supabase.com:6543`, username `postgres.<project-ref>`, `?sslmode=require`)*
   - `ETH_RPC_URL`
   - `BSC_RPC_URL`
   - `TZ=Asia/Dhaka`
   - `LOG_LEVEL=INFO`
5. Click **Deploy** and verify logs show `Health HTTP server listening` and `Worker started`.

---

## Leaderboard 5-Minute Light Probe (Low-Risk Design & Load Math)

Spot Trading Tournament leaderboards are checked every **5 minutes** (`LEADERBOARD_PROBE_SECONDS=300`, enforced minimum `>= 120s` so accidental hammering is prevented) using a two-stage polite design:

1. **Light Signal Probe (`pageIndex=1, pageSize=10`):**
   - Runs once every 5 minutes per running Spot Tournament that has a verified Event ID (events without an Event ID are skipped and counted in admin stats).
   - Reads only `updatedTime`, `eligibleUserCount`, and `resourceSummaryList.total` (falls back to `pageSize=100` with a warning log if Binance ever rejects `pageSize=10`).
   - If `updatedTime` and counts are unchanged, the checker stops immediately: **1 tiny request, 0 DB writes, 0 notifications** (debug log only).
   - Multiple running tournaments (e.g. Season 15 and Season 16) are deterministically staggered (`0–60s` hash-based offset) so they never hit Binance in the same second.
2. **Full Paginated Fetch (Signal-Only):**
   - Runs **only** when the light probe detects a new `updatedTime` or participant count (plus on manual **🔄 Update Leaderboard**, Owner Full Scan, or immediate startup catch-up if changed while offline).
   - Paginates with `pageSize=100`, bounded concurrency `2`, jittered inter-page delay, and a global fetch lock; aborts the entire snapshot on any failed page and keeps the last good data.
   - After any block/error (`429/403/202/5xx`/network), probes for that event pause for **30 minutes** (or longer if `Retry-After` requests it) and log to **Error Logs** once per incident.
3. **Expected Request Load:**
   - **12 tiny probes/hour/event** (`60 min / 5 min = 12` single `pageSize=10` requests).
   - **~1 full fetch/hour/event** when Binance refreshes its hourly `:59:59 UTC` leaderboard snapshot.

---

## How to Test the Deployed Bot

1. **Language & Main Menu:** Send `/start` to your bot. Choose **বাংলা** — confirm the Main Menu appears in Bengali with 3 categories (`বাইন্যান্স ইন্টারনাল`, `বাইন্যান্স ওয়েব৩`, `বাইন্যান্স আলফা`) + Settings. Open **প্রোফাইল / সেটিংস → ভাষা** and switch to **English**.
2. **Category Tree:**
   - Open **Binance Internal** → confirm only **Spot Trading Tournament** appears.
   - Open **Binance Web3** → confirm **DeFi Event** and **Booster Campaign** appear.
   - Open **Binance Alpha** → confirm **Alpha Points Events** and **Alpha Trading Competition** appear.
3. **No Free-Text Search:** Type any event name (e.g. `Spot Tournament`) — confirm the bot replies with the Main Menu buttons instead of search results.
4. **Admin Panel:** From the owner account, send `/admin`:
   - Open **📊 Stats** to verify user count and last check time.
   - Open **➕ Add Event Manually** and complete the 13-step guided wizard to publish a test event; confirm opted-in users receive the notification and can open it.
   - Open **📋 All Events** → select an event → test **👁️ Hide** (disappears for users) and **👁️ Unhide** (reappears), **✏️ Edit Details** (field gets 🔒 locked in that language only), and **🗑️ Delete** (asks for confirmation).
   - Open **👥 Manage Admins** → appoint a second account by `@username` or numeric ID; verify they can edit/hide events but receive `"Only the owner can do that."` if they attempt to manage admins.

## Running Automated Acceptance Tests

```bash
pytest -v
```

To also run live Ethereum RPC verification for the nFXCF reference vault (§7.1, §14 #6):

```bash
RUN_LIVE_TESTS=1 pytest -v tests/test_live_integration.py
```
