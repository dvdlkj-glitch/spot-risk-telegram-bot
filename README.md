# Spot Risk Telegram Bot

A natural-language Telegram bot that drives the **Spot Risk Calculator**. You chat
in plain language ("NVDA 多單 資金1萬 風險1% 支撐200 壓力221"), an OpenRouter LLM
understands it and calls the calculator's tested functions, and you get back a full
position-sizing plan + TradingView Game Plan. Saving, history, and presets write to
the same Supabase your Streamlit app uses.

```
你 ──text──▶ Telegram ──▶ bot.py ──▶ agent.py ──▶ OpenRouter (GPT-4o-mini)
                                          │  tool calls ▼
                                   spot_risk_core / market_data / storage
                                          │
                                   Supabase  (shared with the Streamlit app)
```

## What it can do

| You say… | It does |
|---|---|
| `NVDA 多單 資金1萬 風險1% 支撐200 壓力221` | auto-grabs ATR(10), computes entry/stop/target, R:R, shares, total risk, + Pine Script |
| `幫我抓 TSLA 的 ATR` | fetches latest daily ATR(10) |
| `存起來，標記 Confident` | saves the calculation to Supabase |
| `看我最近 5 筆紀錄` | lists recent saved calculations |
| `把這個存成 nvda-swing preset` / `載入 nvda-swing` | save / load presets |
| `/excel` | exports the last calculation as a styled .xlsx |

Commands: `/start` `/help` `/myid` `/reset` `/excel`

---

## Setup (about 10 minutes)

### 1. Create the Telegram bot
1. In Telegram, message **@BotFather** → `/newbot` → pick a name and username.
2. Copy the **bot token** it gives you (looks like `123456:ABC...`).

### 2. Get your OpenRouter key
1. https://openrouter.ai → **Keys** → create a key (starts with `sk-or-v1-...`).
2. Make sure you have a little credit; `openai/gpt-4o-mini` is very cheap.

### 3. Push this folder to GitHub
A first commit is already prepared in this folder. Create an **empty** repo on
GitHub (e.g. `spot-risk-telegram-bot`), then:

```bash
cd "telegram_bot"
git remote add origin https://github.com/<you>/spot-risk-telegram-bot.git
git branch -M main
git push -u origin main
```

### 4. Deploy on Railway
1. https://railway.app → **New Project → Deploy from GitHub repo** → pick the repo.
2. Railway auto-detects Python (Nixpacks) and uses `railway.json`
   (`startCommand: python bot.py`). No public domain is needed — the bot uses
   long-polling.
3. Open the service → **Variables** → add:

   | Variable | Value |
   |---|---|
   | `TELEGRAM_BOT_TOKEN` | your BotFather token |
   | `OPENROUTER_API_KEY` | your OpenRouter key |
   | `OPENROUTER_MODEL` | `openai/gpt-4o-mini` (optional; this is the default) |
   | `TELEGRAM_ALLOWED_IDS` | your Telegram numeric ID (see below) |
   | `SUPABASE_URL` | `https://yeuldzzstlriqpbtmsip.supabase.co` |
   | `SUPABASE_KEY` | your Supabase anon/service key |

4. Deploy. Watch the **Deploy Logs** for `Bot starting (...)`.

### 5. Lock it to your account
1. Message your bot `/myid` — it replies your Telegram user ID.
2. Put that number in `TELEGRAM_ALLOWED_IDS` (comma-separate for multiple) and
   redeploy. Until you do, the bot logs a warning that it's open to anyone.

> If `SUPABASE_URL`/`SUPABASE_KEY` are left blank, saving still works but uses a
> local JSON file inside the container (lost on redeploy). Set them to share the
> same history as the Streamlit app.

---

## Run locally (optional)

```bash
cd telegram_bot
pip install -r requirements.txt
cp .env.example .env      # fill in your tokens
python bot.py
```

## Files

| File | Purpose |
|---|---|
| `bot.py` | Telegram long-polling, commands, access allowlist, `/excel`, message → agent |
| `agent.py` | OpenRouter client, tool schemas, tool-calling loop, tool→core dispatch |
| `spot_risk_core.py` | **Vendored** from `../app` — pure math (single source of truth there) |
| `market_data.py` | **Vendored** — Auto-Grab ATR(10) via yfinance |
| `storage.py` | **Vendored** — Supabase REST + local JSON fallback |
| `excel_export.py` | **Vendored** — styled .xlsx |
| `railway.json` / `Procfile` | Railway deploy config |

The four vendored modules are byte-for-byte copies of the Streamlit app's. If you
change the math in `../app`, re-copy them:
`cp ../app/spot_risk_core.py ../app/market_data.py ../app/storage.py ../app/excel_export.py .`

## Cost & safety notes
- `gpt-4o-mini` runs ~fractions of a cent per message. Set an OpenRouter spend limit.
- The allowlist (`TELEGRAM_ALLOWED_IDS`) is what keeps strangers off your Supabase
  data and your OpenRouter credit — set it.
- Output is position-sizing math, **not financial advice**; the agent says so.
