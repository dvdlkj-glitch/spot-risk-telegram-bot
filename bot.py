"""
Spot Risk Telegram Bot — entrypoint.

Long-polling Telegram bot (no public URL needed — ideal for Railway). Natural-
language requests are handled by an OpenRouter LLM agent (agent.py) that calls the
Spot Risk Calculator's tested core functions.

Env vars (set these in Railway):
  TELEGRAM_BOT_TOKEN     required — from @BotFather
  OPENROUTER_API_KEY     required — your OpenRouter key
  OPENROUTER_MODEL       optional — default openai/gpt-4o-mini
  TELEGRAM_ALLOWED_IDS   recommended — comma-separated Telegram user IDs allowed to use the bot
  SUPABASE_URL           optional — enables cloud save/history (else local JSON)
  SUPABASE_KEY           optional
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import date

try:  # convenience for local runs; on Railway the vars come from the platform
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

from telegram import Update, constants
from telegram.error import BadRequest
from telegram.ext import (
    Application, CommandHandler, ContextTypes, MessageHandler, filters,
)

import agent
import spot_risk_core as core
from excel_export import build_excel

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", level=logging.INFO,
)
log = logging.getLogger("bot")

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ALLOWED_IDS = {
    int(x) for x in os.environ.get("TELEGRAM_ALLOWED_IDS", "").replace(" ", "").split(",") if x.strip().isdigit()
}

# Per-chat state: {chat_id: {"history": [...], "last_plan": {...}}}
CHATS: dict[int, dict] = {}

TG_LIMIT = 4096


def _state(chat_id: int) -> dict:
    return CHATS.setdefault(chat_id, {"history": [], "last_plan": None})


def _is_allowed(user_id: int | None) -> bool:
    # Empty allowlist == open access (logged as a warning at startup).
    return not ALLOWED_IDS or (user_id in ALLOWED_IDS)


async def _send_long(update: Update, text: str) -> None:
    """Send text, splitting on Telegram's 4096-char limit; degrade Markdown safely."""
    for i in range(0, len(text), TG_LIMIT):
        chunk = text[i:i + TG_LIMIT]
        try:
            await update.message.reply_text(chunk, parse_mode=constants.ParseMode.MARKDOWN)
        except BadRequest:
            await update.message.reply_text(chunk)  # fall back to plain text


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
WELCOME = (
    "🎯 *Spot Risk Assistant*\n\n"
    "用白話告訴我你的部位想法，我會算出進場/停損/停利、建議股數、風險報酬比，"
    "並產出 TradingView Game Plan。\n\n"
    "範例：\n"
    "• `NVDA 多單 資金1萬 風險1% 支撐200 壓力221`\n"
    "• `幫我抓 TSLA 的 ATR`\n"
    "• `存起來` / `看我最近的紀錄` / `載入我的 NVDA preset`\n\n"
    "指令：/excel 匯出上一筆計算 · /reset 清除對話 · /myid 顯示你的 Telegram ID · /help"
)


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update.effective_user.id):
        return await _deny(update)
    note = "" if ALLOWED_IDS else "\n\n⚠️ 目前未設定白名單，任何人都能使用。請在 Railway 設定 `TELEGRAM_ALLOWED_IDS`（用 /myid 取得你的 ID）。"
    await update.message.reply_text(WELCOME + note, parse_mode=constants.ParseMode.MARKDOWN)


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update.effective_user.id):
        return await _deny(update)
    await update.message.reply_text(WELCOME, parse_mode=constants.ParseMode.MARKDOWN)


async def cmd_myid(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    await update.message.reply_text(
        f"你的 Telegram user ID：`{u.id}`\n把它加到 Railway 的 `TELEGRAM_ALLOWED_IDS`。",
        parse_mode=constants.ParseMode.MARKDOWN,
    )


async def cmd_reset(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update.effective_user.id):
        return await _deny(update)
    CHATS[update.effective_chat.id] = {"history": [], "last_plan": None}
    await update.message.reply_text("🧹 對話已清除。")


async def cmd_excel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update.effective_user.id):
        return await _deny(update)
    plan = _state(update.effective_chat.id)["last_plan"]
    if not plan:
        return await update.message.reply_text("還沒有可匯出的計算，先算一筆吧。")
    try:
        xls = build_excel(
            ticker=plan["ticker"], mode=plan["mode"], setup_date=date.today(),
            capital=plan["capital"], risk_pct=plan["risk_pct"],
            support=plan["support"], resistance=plan["resistance"],
            deviation_pct=plan["deviation_pct"], atr=plan["atr"],
            result=plan["result"],
        )
        await update.message.reply_document(
            document=xls, filename=f"spot_risk_{plan['ticker']}.xlsx",
            caption=f"{plan['ticker']} {plan['mode']} · 風險試算",
        )
    except Exception as e:
        log.exception("excel export failed")
        await update.message.reply_text(f"匯出失敗：{e}")


async def _deny(update: Update) -> None:
    await update.message.reply_text(
        "🚫 這個 bot 僅限授權使用者。\n"
        f"你的 ID：{update.effective_user.id}（如果這是你的 bot，請把它加到 TELEGRAM_ALLOWED_IDS）。"
    )


# --------------------------------------------------------------------------- #
# Free-text messages -> agent
# --------------------------------------------------------------------------- #
async def on_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update.effective_user.id):
        return await _deny(update)
    text = (update.message.text or "").strip()
    if not text:
        return
    chat_id = update.effective_chat.id
    state = _state(chat_id)

    await ctx.bot.send_chat_action(chat_id, constants.ChatAction.TYPING)
    try:
        reply = await asyncio.to_thread(agent.run_agent, state["history"], text, state)
    except Exception as e:
        log.exception("agent error")
        return await update.message.reply_text(f"⚠️ 出錯了：{e}")

    await _send_long(update, reply)


# --------------------------------------------------------------------------- #
# Startup
# --------------------------------------------------------------------------- #
def main() -> None:
    if not TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set")
    if not os.environ.get("OPENROUTER_API_KEY"):
        raise SystemExit("OPENROUTER_API_KEY is not set")
    if not ALLOWED_IDS:
        log.warning("TELEGRAM_ALLOWED_IDS is empty — the bot is OPEN to anyone. "
                    "Set it to your Telegram user ID(s) to restrict access.")

    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("myid", cmd_myid))
    app.add_handler(CommandHandler("reset", cmd_reset))
    app.add_handler(CommandHandler("excel", cmd_excel))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))

    log.info("Bot starting (model=%s, backend=%s, allowlist=%s)",
             agent.MODEL, _safe_backend(), ALLOWED_IDS or "OPEN")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


def _safe_backend() -> str:
    try:
        import storage
        return storage.backend_name()
    except Exception:
        return "?"


if __name__ == "__main__":
    main()
