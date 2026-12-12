"""Telegram bot that routes user messages through Claude with TradingView tools."""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)
from config import TELEGRAM_BOT_TOKEN, ALLOWED_USER_IDS
from bot.claude_handler import chat, clear_history

logger = logging.getLogger(__name__)


def _is_allowed(user_id: int) -> bool:
    # Deny by default: an empty allow-list must not open the bot (and your API credits) to everyone.
    return user_id in ALLOWED_USER_IDS


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not _is_allowed(user.id):
        await update.message.reply_text(
            f"Access denied. Add your Telegram ID ({user.id}) to TELEGRAM_ALLOWED_USERS."
        )
        return
    await update.message.reply_text(
        f"Hi {user.first_name}! I'm your TradingView analyst powered by Claude.\n\n"
        "Ask me anything about a market, chart, or position. Examples:\n"
        "• *What's the BTC setup on the 4h?*\n"
        "• *Check ETH/USDT on Binance — 1h — any patterns?*\n"
        "• *Give me a full read on AAPL daily*\n"
        "• *EURUSD — long or short?*\n\n"
        "Use /clear to reset our conversation.",
        parse_mode="Markdown",
    )


async def cmd_clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update.effective_user.id):
        await update.message.reply_text("Access denied.")
        return
    clear_history(update.effective_user.id)
    await update.message.reply_text("Conversation cleared.")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update.effective_user.id):
        return
    await update.message.reply_text(
        "*Available commands*\n"
        "/start — welcome message\n"
        "/clear — reset conversation history\n"
        "/backtest — backtest + validate strategies, e.g. `/backtest EURUSD 1h breakout`\n"
        "/strategies — list strategy families\n"
        "/paper — paper trading: `add`, `list`, `show ID`, `stop ID`, `mirror ID on|off`, `tick`\n"
        "/broker — broker paper account: `status`, `orders`, `halt`, `resume`, `flatten confirm`\n"
        "/help — this message\n\n"
        "*What you can ask*\n"
        "• Full market analysis: _BTC 4h full read_\n"
        "• Candlestick patterns: _Any patterns on ETH 1h?_\n"
        "• Indicators: _RSI and MACD on AAPL daily_\n"
        "• Position ideas: _Should I long EURUSD now?_\n"
        "• Specific exchanges: _SOLUSDT on Bybit 15m_",
        parse_mode="Markdown",
    )


async def cmd_strategies(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update.effective_user.id):
        return
    from trading.strategies import STRATEGIES
    lines = ["<b>Strategy families</b>"]
    for s in STRATEGIES.values():
        lines.append(f"• <code>{s.name}</code> — {html.escape(s.family)}: {html.escape(s.description)} "
                     f"({len(s.combos())} parameter sets)")
    lines.append("\nUsage: <code>/backtest SYMBOL [EXCHANGE] [INTERVAL] [STRATEGY|all] [BARS]</code>")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_backtest(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update.effective_user.id):
        await update.message.reply_text("Access denied.")
        return
    from trading.research import equity_chart_png, format_telegram, parse_request, research

    try:
        req = parse_request(" ".join(context.args or []))
    except ValueError as exc:
        await update.message.reply_text(str(exc))
        return

    await update.message.reply_text(
        f"Running {req.strategy} on {req.exchange}:{req.symbol} {req.interval} "
        f"({req.bars} bars): optimise → holdout → walk-forward → Monte Carlo…"
    )
    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
    try:
        result = await _run_in_thread(research, req)
        top = result.ranked()[0]
        png = await _run_in_thread(equity_chart_png, top, f"{req.symbol} {req.interval} — {top.family}")
    except Exception as exc:
        logger.exception("Backtest failed for %s", req)
        await update.message.reply_text(f"Backtest failed: {exc}")
        return

    text = format_telegram(result)
    if len(text) <= 4096:
        await update.message.reply_text(text, parse_mode="HTML")
    else:
        for chunk in _split(re.sub(r"<[^>]+>", "", html.unescape(text)), 4096):
            await update.message.reply_text(chunk)
    await update.message.reply_photo(photo=png, caption="Equity: in-sample vs holdout, and walk-forward OOS")


PAPER_USAGE = (
    "<b>Paper trading</b>\n"
    "<code>/paper add EURUSD 1h breakout</code> — research, then paper-trade if it passes the gate\n"
    "<code>/paper add BTCUSDT 4h all</code> — deploy the best strategy that passes\n"
    "<code>/paper list</code> · <code>/paper show ID</code> · <code>/paper stop ID</code> · "
    "<code>/paper tick</code> (check now)\n"
    "<code>/paper mirror ID on</code> — also place this deployment's trades on the broker paper account\n"
    "Add <code>force</code> to paper-trade a strategy that did not pass (testing only)."
)


async def cmd_paper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update.effective_user.id):
        await update.message.reply_text("Access denied.")
        return
    from trading import paper

    args = list(context.args or [])
    sub = args.pop(0).lower() if args else "list"
    store = paper.PaperStore()
    reply = lambda text: update.message.reply_text(text, parse_mode="HTML")

    if sub in ("list", "status"):
        await reply(paper.format_status(store.deployments()))
    elif sub in ("show", "stop"):
        dep = store.deployment(int(args[0])) if args and args[0].isdigit() else None
        if dep is None:
            await reply(f"Usage: <code>/paper {sub} ID</code> (see <code>/paper list</code>)")
        elif sub == "show":
            await reply(paper.format_detail(store, dep))
        else:
            store.set_status(dep["id"], paper.STOPPED, "Stopped by user")
            msg = f"Paper deployment #{dep['id']} stopped."
            if dep.get("broker_mirror"):
                from trading.execution import Executor
                results = await _run_in_thread(Executor().flatten, f"paper:#{dep['id']}")
                msg += "".join(f"\nBroker: {r.status} — {r.message}" for r in results)
            await reply(html.escape(msg))
    elif sub == "mirror":
        dep = store.deployment(int(args[0])) if args and args[0].isdigit() else None
        on = args[1].lower() if len(args) > 1 else ""
        if dep is None or on not in ("on", "off"):
            await reply("Usage: <code>/paper mirror ID on|off</code>")
        else:
            store.set_mirror(dep["id"], on == "on")
            await reply(f"Deployment #{dep['id']}: broker mirroring <b>{on}</b>. "
                        + ("Its next signal change is sent to the broker paper account (BROKER="
                           f"{html.escape(os.getenv('BROKER', 'sim'))})." if on == "on" else
                           "Existing broker positions are left as they are; use /broker flatten to close them."))
    elif sub == "tick":
        events = await _run_in_thread(paper.tick, store)
        for e in paper.digest(events):
            await update.message.reply_text(_event_text(e))
        await reply(paper.format_status(store.deployments()))
    elif sub == "add":
        await _paper_add(update, args, store)
    else:
        await reply(PAPER_USAGE)


async def _paper_add(update: Update, args: list[str], store) -> None:
    from trading import paper
    from trading.research import default_costs, parse_request, research

    force = any(a.lower() == "force" for a in args)
    try:
        req = parse_request(" ".join(a for a in args if a.lower() != "force"))
    except ValueError as exc:
        await update.message.reply_text(f"{exc}\n\nUsage: /paper add SYMBOL [EXCHANGE] [INTERVAL] STRATEGY|all")
        return
    await update.message.reply_text(
        f"Validating {req.strategy} on {req.exchange}:{req.symbol} {req.interval} before paper trading…")
    try:
        result = await _run_in_thread(research, req)
    except Exception as exc:
        logger.exception("Research failed for %s", req)
        await update.message.reply_text(f"Research failed: {exc}")
        return

    ranked = result.ranked()
    report = next((r for r in ranked if r.verdict == "CANDIDATE"), ranked[0] if force else None)
    if report is None:
        summary = ", ".join(f"{r.strategy}: {r.verdict}" for r in ranked)
        await update.message.reply_text(
            f"Not deployed — nothing passed the validation gate ({summary}). "
            f"Run /backtest {req.symbol} {req.interval} for details.")
        return
    dep_id = paper.deploy(store, report, req.symbol, req.exchange, req.interval, result.df,
                          default_costs(req.exchange), chat_id=update.effective_chat.id, force=force)
    await update.message.reply_text(
        f"📝 Paper deployment #{dep_id}: {req.exchange}:{req.symbol} {req.interval} {report.strategy} "
        f"{report.params} ({report.verdict}{', forced' if force else ''}).\n"
        f"I'll message you on every fill. Check it with /paper show {dep_id}.")


EVENT_ICON = {"ENTRY": "🟢", "EXIT": "🏁", "HALTED": "🛑", "DEPLOYED": "📝", "DIGEST": "📊", "BROKER": "🏦"}


BROKER_USAGE = (
    "<b>Broker paper account</b>\n"
    "<code>/broker</code> — account, positions, limits, recent orders\n"
    "<code>/broker orders</code> — last 20 orders\n"
    "<code>/broker halt</code> · <code>/broker resume</code> — block / allow new entries (exits always allowed)\n"
    "<code>/broker flatten confirm</code> — close every position this bot opened\n"
    "Live trading is not supported: only paper/practice hosts are ever called."
)


async def cmd_broker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update.effective_user.id):
        await update.message.reply_text("Access denied.")
        return
    from trading.execution import Executor, format_status

    args = [a.lower() for a in (context.args or [])]
    sub = args[0] if args else "status"
    ex = Executor()
    reply = lambda text: update.message.reply_text(text, parse_mode="HTML")

    if sub == "status":
        await reply(await _run_in_thread(format_status, ex))
    elif sub == "orders":
        df = ex.orders(20)
        if df.empty:
            await reply("No broker orders yet.")
        else:
            rows = [f"{r.created_at[5:16]} {r.source[:14]:<14} {r.action:<5} {r.symbol:<8} {r.status}"
                    for r in df.itertuples()]
            await reply("<pre>" + html.escape("\n".join(rows)) + "</pre>")
    elif sub == "halt":
        ex.set_halted(True, f"manual via Telegram by {update.effective_user.id}")
        await reply("⛔ New broker entries halted. Exits still go through. <code>/broker resume</code> to undo.")
    elif sub == "resume":
        ex.set_halted(False)
        await reply("✅ Broker entries resumed.")
    elif sub == "flatten":
        if args[1:2] != ["confirm"]:
            await reply("This closes every broker position the bot owns. Send <code>/broker flatten confirm</code>.")
            return
        results = await _run_in_thread(ex.flatten)
        text = "\n".join(f"{r.status}: {r.message}" for r in results) or "Nothing to close."
        await reply(html.escape(text))
    else:
        await reply(BROKER_USAGE)


def _event_text(e) -> str:
    return f"{EVENT_ICON.get(e.kind, '•')} [paper] {e.message}"


PAPER_POLL_SECONDS = int(os.getenv("PAPER_POLL_SECONDS", "300"))


async def _paper_loop(app: Application) -> None:
    from trading import paper
    store = paper.PaperStore()
    while True:
        await asyncio.sleep(PAPER_POLL_SECONDS)
        try:
            events = await _run_in_thread(paper.tick, store)
            for e in paper.digest(events):
                if e.chat_id:
                    await app.bot.send_message(chat_id=e.chat_id, text=_event_text(e))
        except Exception:
            logger.exception("Paper trading poll failed")


async def _notify_all(app: Application, text: str) -> None:
    for uid in ALLOWED_USER_IDS:
        try:
            await app.bot.send_message(chat_id=uid, text=text)
        except Exception:
            logger.exception("Could not notify %s", uid)


def _webhook_handler(app: Application, store, executor):
    """Build the callback the webhook server awaits for each accepted TradingView alert."""
    from trading import webhook

    async def on_accepted(alert, alert_id: int) -> None:
        try:
            res = await asyncio.to_thread(webhook.process, alert, executor)
            store.update(alert_id, res.status, res.message)
        except Exception as exc:
            logger.exception("Webhook alert %s failed", alert_id)
            store.update(alert_id, "ERROR", str(exc))
            await _notify_all(app, f"📡 {alert.describe()}\n⚠️ ERROR: {exc}")
            return
        if res.notify:
            await _notify_all(app, f"📡 {alert.describe()}\n{res.status}: {res.message}")

    return on_accepted


async def _start_webhook(app: Application) -> None:
    from trading import webhook
    from trading.execution import Executor

    cfg = webhook.WebhookConfig.from_env()
    if not cfg.secret:
        return
    store = webhook.AlertStore()
    try:
        app.bot_data["webhook_runner"] = await webhook.start_server(
            cfg, store, _webhook_handler(app, store, Executor()),
            os.getenv("WEBHOOK_HOST", "127.0.0.1"), int(os.getenv("WEBHOOK_PORT", "8080")))
    except Exception as exc:
        logger.exception("Webhook server failed to start")
        await _notify_all(app, f"⚠️ TradingView webhook server did not start: {exc}")


async def _post_init(app: Application) -> None:
    if PAPER_POLL_SECONDS > 0:
        app.create_task(_paper_loop(app))
    await _start_webhook(app)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not _is_allowed(user.id):
        await update.message.reply_text("Access denied.")
        return

    text = update.message.text or ""
    if not text.strip():
        return

    # Show typing indicator while Claude thinks
    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id, action="typing"
    )

    try:
        reply = await _run_in_thread(chat, user.id, text)
    except Exception as exc:
        logger.exception("Claude error for user %d", user.id)
        reply = f"Error fetching analysis: {exc}"

    # Telegram message limit is 4096 chars; split if needed
    for chunk in _split(reply, 4096):
        await update.message.reply_text(chunk, parse_mode="Markdown")


async def _run_in_thread(fn, *args):
    import asyncio, concurrent.futures
    loop = asyncio.get_running_loop()
    with concurrent.futures.ThreadPoolExecutor() as pool:
        return await loop.run_in_executor(pool, fn, *args)


def _split(text: str, limit: int) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks = []
    while text:
        chunks.append(text[:limit])
        text = text[limit:]
    return chunks


def build_app() -> Application:
    if not ALLOWED_USER_IDS:
        logger.warning("TELEGRAM_ALLOWED_USERS is empty: every user will be denied")
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).post_init(_post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("backtest", cmd_backtest))
    app.add_handler(CommandHandler("strategies", cmd_strategies))
    app.add_handler(CommandHandler("paper", cmd_paper))
    app.add_handler(CommandHandler("broker", cmd_broker))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    return app
