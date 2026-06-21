"""
OpenRouter agent — turns natural language into Spot Risk Calculator actions.

The LLM (default openai/gpt-4o-mini via OpenRouter) is given a set of tools that
map 1:1 onto the calculator's tested core functions. It decides which to call,
we execute them locally, feed results back, and loop until it produces a reply.

No business math lives here — every number comes from spot_risk_core, the same
code the Streamlit app and pytest suite use.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import date

from openai import OpenAI

import spot_risk_core as core
import storage
from market_data import auto_grab_atr

log = logging.getLogger("agent")

OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")
MODEL = os.environ.get("OPENROUTER_MODEL", "openai/gpt-4o-mini")
MAX_TOOL_ROUNDS = 6

_client: OpenAI | None = None


def client() -> OpenAI:
    global _client
    if _client is None:
        if not OPENROUTER_API_KEY:
            raise RuntimeError("OPENROUTER_API_KEY is not set")
        _client = OpenAI(
            base_url="https://openrouter.ai/api/v1",
            api_key=OPENROUTER_API_KEY,
            default_headers={
                "HTTP-Referer": "https://spot-risk-calculator-davidlau.streamlit.app",
                "X-Title": "Spot Risk Telegram Bot",
            },
        )
    return _client


SYSTEM_PROMPT = """\
You are the Spot Risk Assistant — a Telegram trading-risk co-pilot for one user \
(David / Market-Sentinel). You turn plain-language requests into precise position-\
sizing plans by calling tools. You never invent numbers; every value comes from a \
tool result.

LANGUAGE: reply in the user's language. Default to Traditional Chinese (繁體中文) \
with English trading terms (Entry/Stop/Target/R:R). Be concise and use clear lines, \
not long paragraphs.

DOMAIN RULES:
- Two different percentages — never confuse them:
  * risk_pct = account risk per trade (decides share quantity).
  * deviation_pct = entry/exit price buffer (decides entry/stop/target levels).
- If the user gives a ticker but no ATR, call get_atr first to fetch ATR(10).
- mode is Long, Short, or Spot (Spot == Long math).
- Sensible defaults when the user is vague: capital from their last saved value or \
ask; risk_pct 1.0; deviation_pct 0.4. State any default you assumed.
- After calculate_risk, present: Entry / Cut Loss / Take Profit, R:R (flag <1 as weak, \
>=2 as strong), suggested Quantity, Capital Required, Total Risk and % of account.
- When the user wants a TradingView plan, include the tv_note line and put the \
pine_script inside a triple-backtick code block so it is copy-pasteable.
- Saving, listing history, and presets are available as tools — use them when asked \
("save this", "show my last trades", "load my NVDA preset").

SAFETY: this is position-sizing math, not financial advice. If a plan looks \
degenerate (risk per share <= 0, or 0 shares affordable), explain the cause from the \
tool's status field instead of guessing. Add a short '⚠️ 僅為部位試算，非投資建議' note \
the first time you give a plan in a conversation.
"""

# --------------------------------------------------------------------------- #
# Tool schemas (OpenAI function-calling format)
# --------------------------------------------------------------------------- #
_PRICE_PROPS = {
    "ticker": {"type": "string", "description": "Ticker symbol, e.g. NVDA"},
    "mode": {"type": "string", "enum": ["Long", "Short", "Spot"], "default": "Long"},
    "capital": {"type": "number", "description": "Account size in USD"},
    "risk_pct": {"type": "number", "description": "Account risk per trade, percent (e.g. 1.0)"},
    "support": {"type": "number"},
    "resistance": {"type": "number"},
    "atr": {"type": "number", "description": "ATR. If omitted, it is auto-grabbed from the ticker."},
    "deviation_pct": {"type": "number", "description": "Entry/exit buffer, percent (e.g. 0.4)"},
}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_atr",
            "description": "Fetch the latest daily ATR(10) for a ticker (Wilder). Use when the user gives a ticker but no ATR value.",
            "parameters": {
                "type": "object",
                "properties": {"ticker": {"type": "string"}},
                "required": ["ticker"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calculate_risk",
            "description": "Compute the full position-sizing & risk plan plus the TradingView game plan (tv_note + pine_script). If atr is omitted it is auto-grabbed.",
            "parameters": {
                "type": "object",
                "properties": _PRICE_PROPS,
                "required": ["ticker", "capital", "risk_pct", "support", "resistance", "deviation_pct"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_calculation",
            "description": "Recompute from the given inputs and save the calculation to the database. Use when the user says save / 存起來.",
            "parameters": {
                "type": "object",
                "properties": {
                    **_PRICE_PROPS,
                    "position_mood": {"type": "string", "description": "Optional mood tag, e.g. Confident/Neutral/Cautious"},
                    "note": {"type": "string", "description": "Optional free-text note"},
                },
                "required": ["ticker", "capital", "risk_pct", "support", "resistance", "deviation_pct"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_calculations",
            "description": "List the most recent saved calculations (newest first).",
            "parameters": {
                "type": "object",
                "properties": {"limit": {"type": "integer", "default": 5}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_preset",
            "description": "Save the given inputs as a named preset for quick reuse.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}, **_PRICE_PROPS},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_presets",
            "description": "List saved preset names.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "load_preset",
            "description": "Return the saved inputs for a named preset.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
]


# --------------------------------------------------------------------------- #
# Tool implementations
# --------------------------------------------------------------------------- #
def _round_plan(d: dict) -> dict:
    out = {}
    for k, v in d.items():
        out[k] = round(v, 2) if isinstance(v, float) else v
    return out


def _resolve_atr(args: dict) -> tuple[float | None, str | None]:
    atr = args.get("atr")
    if atr is not None:
        return float(atr), None
    atr_val, _bar, msg = auto_grab_atr(args.get("ticker", ""))
    return (float(atr_val) if atr_val is not None else None), msg


def _build_result(args: dict):
    atr, atr_msg = _resolve_atr(args)
    if atr is None:
        return None, atr_msg or "無法取得 ATR，請提供 ATR 數值。"
    r = core.compute_spot_risk(
        capital=float(args["capital"]), risk_pct=float(args["risk_pct"]),
        support=float(args["support"]), resistance=float(args["resistance"]),
        atr=atr, deviation_pct=float(args["deviation_pct"]),
        mode=args.get("mode", "Long"),
    )
    return (r, atr), None


def tool_get_atr(args, ctx):
    atr, bar, msg = auto_grab_atr(args["ticker"])
    return {"ok": atr is not None, "ticker": args["ticker"].upper(),
            "atr": atr, "last_bar": bar, "message": msg}


def tool_calculate_risk(args, ctx):
    built, err = _build_result(args)
    if err:
        return {"ok": False, "error": err}
    r, atr = built
    ticker = args["ticker"].upper()
    mode = args.get("mode", "Long")
    note = core.make_tv_note(ticker, mode, r)
    pine = core.make_pine_script(ticker, mode, r)
    ctx["last_plan"] = {
        "ticker": ticker, "mode": mode, "capital": float(args["capital"]),
        "risk_pct": float(args["risk_pct"]), "support": float(args["support"]),
        "resistance": float(args["resistance"]), "atr": atr,
        "deviation_pct": float(args["deviation_pct"]), "result": r,
    }
    plan = _round_plan(r.as_dict())
    plan.update({"ok": r.status == "ok", "status": r.status, "ticker": ticker,
                 "mode": mode, "atr_used": round(atr, 2),
                 "tv_note": note, "pine_script": pine})
    return plan


def tool_save_calculation(args, ctx):
    built, err = _build_result(args)
    if err:
        return {"ok": False, "error": err}
    r, atr = built
    ticker = args["ticker"].upper()
    mode = args.get("mode", "Long")
    record = {
        "ticker": ticker, "mode": mode, "setup_date": date.today().isoformat(),
        "capital": float(args["capital"]), "risk_pct": float(args["risk_pct"]),
        "atr": atr, "support": float(args["support"]),
        "resistance": float(args["resistance"]),
        "deviation_pct": float(args["deviation_pct"]),
        **{k: getattr(r, k) for k in (
            "dev_usd", "entry", "cut_loss", "take_profit", "risk_ps", "reward_ps",
            "rr", "qty", "capital_req", "total_risk", "total_win",
            "risk_acct_pct", "win_acct_pct")},
        "position_mood": args.get("position_mood", "Neutral"),
        "note": args.get("note", ""),
    }
    try:
        saved = storage.save_calculation(record)
        return {"ok": True, "id": saved.get("id"), "backend": storage.backend_name(),
                "summary": core.make_tv_note(ticker, mode, r)}
    except Exception as e:  # pragma: no cover
        return {"ok": False, "error": f"save failed: {e}"}


def tool_list_calculations(args, ctx):
    limit = int(args.get("limit", 5))
    try:
        rows = storage.load_calculations(limit=limit)
    except Exception as e:  # pragma: no cover
        return {"ok": False, "error": str(e)}
    compact = [{
        "ticker": r.get("ticker"), "mode": r.get("mode"),
        "entry": r.get("entry"), "stop": r.get("cut_loss"),
        "target": r.get("take_profit"), "rr": r.get("rr"), "qty": r.get("qty"),
        "total_risk": r.get("total_risk"),
        "when": str(r.get("created_at", ""))[:16].replace("T", " "),
        "note": r.get("note"),
    } for r in rows]
    return {"ok": True, "count": len(compact), "calculations": compact}


_PRESET_KEYS = ["ticker", "mode", "capital", "risk_pct", "support",
                "resistance", "atr", "deviation_pct"]


def tool_save_preset(args, ctx):
    payload = {k: args[k] for k in _PRESET_KEYS if k in args and args[k] is not None}
    try:
        storage.save_preset(args["name"], payload)
        return {"ok": True, "name": args["name"], "saved": payload}
    except Exception as e:  # pragma: no cover
        return {"ok": False, "error": str(e)}


def tool_list_presets(args, ctx):
    try:
        return {"ok": True, "presets": sorted(storage.load_presets().keys())}
    except Exception as e:  # pragma: no cover
        return {"ok": False, "error": str(e)}


def tool_load_preset(args, ctx):
    try:
        presets = storage.load_presets()
        if args["name"] not in presets:
            return {"ok": False, "error": f"preset '{args['name']}' not found",
                    "available": sorted(presets.keys())}
        return {"ok": True, "name": args["name"], "inputs": presets[args["name"]]}
    except Exception as e:  # pragma: no cover
        return {"ok": False, "error": str(e)}


DISPATCH = {
    "get_atr": tool_get_atr,
    "calculate_risk": tool_calculate_risk,
    "save_calculation": tool_save_calculation,
    "list_calculations": tool_list_calculations,
    "save_preset": tool_save_preset,
    "list_presets": tool_list_presets,
    "load_preset": tool_load_preset,
}


# --------------------------------------------------------------------------- #
# Agent loop
# --------------------------------------------------------------------------- #
def run_agent(history: list[dict], user_text: str, ctx: dict) -> str:
    """
    history: persisted [{role, content}] of user/assistant *text* turns (mutated).
    ctx:     per-chat scratch state (e.g. last_plan), passed to tools.
    Returns the assistant's final text reply.
    """
    history.append({"role": "user", "content": user_text})
    messages = [{"role": "system", "content": SYSTEM_PROMPT}] + history[-20:]

    for _ in range(MAX_TOOL_ROUNDS):
        resp = client().chat.completions.create(
            model=MODEL, messages=messages, tools=TOOLS,
            tool_choice="auto", temperature=0.2,
        )
        msg = resp.choices[0].message

        if not msg.tool_calls:
            reply = (msg.content or "").strip() or "（沒有產生內容，請再試一次）"
            history.append({"role": "assistant", "content": reply})
            return reply

        # Echo the assistant tool-call message, then append each tool result.
        messages.append({
            "role": "assistant",
            "content": msg.content or "",
            "tool_calls": [{
                "id": tc.id, "type": "function",
                "function": {"name": tc.function.name, "arguments": tc.function.arguments},
            } for tc in msg.tool_calls],
        })
        for tc in msg.tool_calls:
            name = tc.function.name
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            handler = DISPATCH.get(name)
            try:
                result = handler(args, ctx) if handler else {"ok": False, "error": f"unknown tool {name}"}
            except Exception as e:  # pragma: no cover
                log.exception("tool %s failed", name)
                result = {"ok": False, "error": str(e)}
            messages.append({
                "role": "tool", "tool_call_id": tc.id,
                "content": json.dumps(result, ensure_ascii=False, default=str),
            })

    fallback = "（步驟過多，請把需求說得更具體一點，例如：NVDA 多單，資金 1 萬，風險 1%，支撐 200 壓力 221）"
    history.append({"role": "assistant", "content": fallback})
    return fallback
