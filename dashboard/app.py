"""
Strategy & paper-trading dashboard.

    streamlit run dashboard/app.py

Binds to localhost by default (see .streamlit/config.toml). It has no login,
so don't expose it to the internet without putting auth in front of it.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dashboard.widgets import tradingview_widget  # noqa: E402
from trading import paper  # noqa: E402
from trading.data import clean, normalize  # noqa: E402
from trading.research import (INTERVALS, Request, default_costs, default_exchange, research)  # noqa: E402
from trading.strategies import STRATEGIES  # noqa: E402

st.set_page_config(page_title="Algo Research Desk", page_icon="📈", layout="wide")

STATUS_ICON = {"PASSED": "✅", "FAILED": "❌", "REVIEW": "🟡", "REQUIRED": "🔵", "BLOCKED": "⛔"}
SYMBOL_RE = re.compile(r"^[A-Z0-9._!-]{1,30}$")


def store() -> paper.PaperStore:
    return paper.PaperStore()


def notify_chat_id() -> int | None:
    ids = [u.strip() for u in os.getenv("TELEGRAM_ALLOWED_USERS", "").split(",") if u.strip().isdigit()]
    return int(ids[0]) if ids else None


def line(data: pd.Series | pd.DataFrame, height: int = 260, colors: list[str] | None = None) -> None:
    """Line chart whose y-axis fits the data (st.line_chart starts at 0, which flattens equity curves)."""
    df = data.to_frame(data.name or "equity") if isinstance(data, pd.Series) else data
    long = df.rename_axis("time").reset_index().melt("time", var_name="series", value_name="value").dropna()
    color = alt.Color("series:N", legend=alt.Legend(orient="top", title=None))
    if colors:
        color = alt.Color("series:N", scale=alt.Scale(range=colors), legend=alt.Legend(orient="top", title=None))
    chart = alt.Chart(long).mark_line(strokeWidth=1.6).encode(
        x=alt.X("time:T", title=None),
        y=alt.Y("value:Q", title=None, scale=alt.Scale(zero=False)),
        color=color,
        tooltip=[alt.Tooltip("time:T"), "series:N", alt.Tooltip("value:Q", format=",.4f")],
    ).properties(height=height)
    st.altair_chart(chart, use_container_width=True)


def pct(x) -> str:
    return "—" if x is None or x != x else f"{x:+.1%}"


# ── Paper trading ─────────────────────────────────────────────────────────────

def page_paper() -> None:
    st.title("Paper trading")
    s = store()
    deps = s.deployments()
    if not deps:
        st.info("No paper deployments yet. Validate a strategy on the **Research** page, "
                "or send `/paper add EURUSD 1h breakout` to the Telegram bot.")
        return

    active = [d for d in deps if d["status"] == paper.ACTIVE]
    total_pnl = sum((d["metrics"] or {}).get("total_return", 0) * d["initial_equity"] for d in deps)
    c = st.columns(4)
    c[0].metric("Active deployments", len(active))
    c[1].metric("Open positions", sum(1 for d in active if d["open_position"]))
    c[2].metric("Closed paper trades", sum((d["metrics"] or {}).get("n_trades", 0) for d in deps))
    c[3].metric("Paper P&L (all)", f"{total_pnl:+,.2f}")

    rows = []
    for d in deps:
        m = d["metrics"] or {}
        exp = (d["expected"] or {}).get("walk_forward", {})
        rows.append({
            "id": d["id"], "market": f"{d['exchange']}:{d['symbol']}", "tf": d["interval"],
            "strategy": d["strategy"], "status": d["status"], "since": str(d["start_time"])[:16],
            "return": pct(m.get("total_return")), "max DD": pct(m.get("max_drawdown")),
            "trades": m.get("n_trades", 0), "exp. R (paper)": round(m.get("expectancy_r") or 0, 2),
            "exp. R (backtest)": round(exp.get("expectancy_r") or 0, 2),
            "win % (paper)": f"{(m.get('win_rate') or 0):.0%}", "win % (backtest)": f"{(exp.get('win_rate') or 0):.0%}",
            "last bar": str(d.get("last_bar") or "")[:16],
        })
    st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)

    if st.button("Check for new bars now"):
        with st.spinner("Fetching TradingView data…"):
            events = paper.tick(s)
        st.success(f"{len(events)} new event(s)")
        st.rerun()

    labels = {f"#{d['id']} {d['symbol']} {d['interval']} {d['strategy']} ({d['status']})": d["id"] for d in deps}
    dep = s.deployment(labels[st.selectbox("Deployment", list(labels))])

    left, right = st.columns([3, 2])
    with left:
        eq = s.equity(dep["id"])
        st.subheader("Paper equity")
        if eq.empty:
            st.caption("No closed bars since deployment yet.")
        else:
            line(eq, height=280, colors=["#4c9be8"])
        pos = dep["open_position"]
        if pos:
            st.markdown(f"**Open {'LONG' if pos['side'] > 0 else 'SHORT'}** {pos['qty']:.4g} @ "
                        f"{pos['entry_price']:.5g} · stop {pos['stop']:.5g} · mark {pos['mark_price']:.5g} · "
                        f"unrealised **{pos['unrealized_pnl']:+,.2f}**")
        if dep.get("note"):
            st.warning(dep["note"])
    with right:
        st.subheader("Paper vs backtest")
        for chk in paper.readiness(dep):
            icon = "✅" if chk["ok"] else ("⛔" if chk["check"] == "Live deployment" else "⏳")
            st.markdown(f"{icon} **{chk['check']}** — {chk['detail']}")
        st.caption(f"Params: `{json.dumps(dep['params'])}` · gate verdict at deploy: {dep['verdict']}")
        if dep["status"] == paper.ACTIVE and st.button("Stop this deployment", type="secondary"):
            s.set_status(dep["id"], paper.STOPPED, "Stopped from dashboard")
            st.rerun()

    st.subheader("Trade journal")
    tr = s.trades(dep["id"])
    if tr.empty:
        st.caption("No closed trades yet.")
    else:
        tr = tr.drop(columns=["deployment_id"]).sort_values("exit_time", ascending=False)
        tr["side"] = tr["side"].map({1: "LONG", -1: "SHORT"})
        st.dataframe(tr, hide_index=True, use_container_width=True)

    with st.expander("Event log"):
        for e in s.events(dep["id"]):
            st.text(f"{e['created_at']}  {e['kind']:<8} {e['message']}")


# ── Research ──────────────────────────────────────────────────────────────────

def page_research() -> None:
    st.title("Strategy research")
    st.caption("Optimise in-sample → 30% holdout → 4-fold walk-forward → Monte Carlo → deflated Sharpe. "
               "Only strategies that pass every check can be paper-traded.")
    with st.form("research"):
        c = st.columns([2, 2, 1, 2, 1])
        symbol = c[0].text_input("Symbol", "EURUSD").strip().upper()
        exchange = c[1].text_input("Exchange (blank = auto)", "").strip().upper()
        interval = c[2].selectbox("Interval", INTERVALS, index=INTERVALS.index("1h"))
        strategy = c[3].selectbox("Strategy", ["all", *STRATEGIES])
        bars = c[4].number_input("Bars", 300, 20000, 5000, step=500)
        upload = st.file_uploader("…or use a TradingView “Export chart data” CSV (chart ⋯ menu → Export)",
                                  type=["csv"])
        submitted = st.form_submit_button("Run backtest", type="primary")

    if submitted:
        if not SYMBOL_RE.match(symbol) or (exchange and not SYMBOL_RE.match(exchange)):
            st.error("Symbol/exchange may only contain letters, digits and . _ ! -")
            return
        req = Request(symbol, exchange or default_exchange(symbol), interval, strategy, int(bars))
        with st.spinner(f"Backtesting {req.exchange}:{req.symbol} {req.interval}…"):
            try:
                df = clean(normalize(pd.read_csv(upload))).tail(int(bars)).reset_index(drop=True) if upload else None
                st.session_state["research_result"] = research(req, df=df)
            except Exception as exc:
                st.error(f"Research failed: {exc}")
                return

    res = st.session_state.get("research_result")
    if res is None:
        return
    q = res.data_quality
    st.markdown(f"**{res.request.exchange}:{res.request.symbol} {res.request.interval}** — "
                f"{q['bars']} bars, {str(q['start'])[:10]} → {str(q['end'])[:10]}")
    for issue in q["issues"]:
        st.warning(f"Data: {issue}")

    ranked = res.ranked()
    st.subheader("Leaderboard (walk-forward, out-of-sample only)")
    st.dataframe(pd.DataFrame([{
        "strategy": r.strategy, "family": r.family, "verdict": r.verdict,
        "WF sharpe": round(r.wf_metrics["sharpe"], 2), "WF return": pct(r.wf_metrics["total_return"]),
        "WF max DD": pct(r.wf_metrics["max_drawdown"]), "WF trades": r.wf_metrics["n_trades"],
        "OOS sharpe": round(r.oos_metrics["sharpe"], 2), "IS sharpe": round(r.is_metrics["sharpe"], 2),
        "DSR": round(r.dsr.get("dsr", 0), 2), "params": json.dumps(r.params),
    } for r in ranked]), hide_index=True, use_container_width=True)

    pick = st.selectbox("Inspect", [r.strategy for r in ranked])
    rep = next(r for r in ranked if r.strategy == pick)

    left, right = st.columns([3, 2])
    with left:
        st.subheader("In-sample vs holdout")
        is_eq = rep.is_equity / rep.is_equity.iloc[0]
        oos_eq = rep.oos_equity / rep.oos_equity.iloc[0] * is_eq.iloc[-1]
        line(pd.DataFrame({"in-sample": is_eq, "out-of-sample": oos_eq}), colors=["#2a7de1", "#e0412f"])
        st.subheader("Walk-forward (stitched out-of-sample)")
        line((rep.wf_equity / rep.wf_equity.iloc[0]).rename("walk-forward"), height=220, colors=["#1d9e5c"])
    with right:
        st.subheader(f"Validation gate — {rep.verdict}")
        for g in rep.gate:
            st.markdown(f"{STATUS_ICON.get(g['status'], '')} **{g['step']}**: {g['status']}")
            st.caption(g["reason"])
        mc = rep.monte_carlo
        if mc.get("sims"):
            st.caption(f"Monte Carlo: return p5 {pct(mc['return_p5'])} · p50 {pct(mc['return_p50'])} · "
                       f"worst-5% DD {mc['max_dd_p95']:.1%} · P(loss) {mc['prob_loss']:.0%}")
        metrics = pd.DataFrame({"IS": rep.is_metrics, "OOS": rep.oos_metrics, "WF": rep.wf_metrics}).loc[
            ["sharpe", "total_return", "max_drawdown", "profit_factor", "win_rate", "expectancy_r", "n_trades"]]
        st.dataframe(metrics.astype(float).round(3), use_container_width=True)

        force = False
        if rep.verdict != "CANDIDATE":
            force = st.checkbox("Paper-trade anyway (testing only — did not pass the gate)")
        if st.button("Deploy to paper trading", type="primary", disabled=rep.verdict != "CANDIDATE" and not force):
            r = res.request
            dep_id = paper.deploy(store(), rep, r.symbol, r.exchange, r.interval, res.df,
                                  default_costs(r.exchange), chat_id=notify_chat_id(), force=force)
            st.success(f"Paper deployment #{dep_id} started. Fills will be sent to Telegram "
                       "while the bot is running.")

    with st.expander("Walk-forward folds"):
        st.dataframe(pd.DataFrame(rep.wf_folds), hide_index=True, use_container_width=True)


# ── Market ────────────────────────────────────────────────────────────────────

def page_market() -> None:
    st.title("Market")
    c = st.columns([2, 2, 1])
    symbol = c[0].text_input("Symbol", "EURUSD").strip().upper()
    exchange = c[1].text_input("Exchange (blank = auto)", "").strip().upper() or default_exchange(symbol)
    interval = c[2].selectbox("Interval", INTERVALS, index=INTERVALS.index("1h"))
    try:
        components.html(tradingview_widget(f"{exchange}:{symbol}", interval), height=570)
    except ValueError:
        st.error("Symbol/exchange may only contain letters, digits and . _ ! -")
    st.caption("Chart by TradingView (display only — backtests use the cached tvdatafeed history).")


# ── Broker ────────────────────────────────────────────────────────────────────

def page_broker() -> None:
    from trading.execution import Executor, status_dict
    from trading.webhook import ALERT_TEMPLATE, AlertStore, WebhookConfig

    st.title("Broker paper account")
    st.caption(f"BROKER={os.getenv('BROKER', 'sim')} · only paper/practice endpoints are ever called; "
               "live trading is blocked.")
    ex = Executor()
    with st.spinner("Reading broker account…"):
        status = status_dict(ex)

    if status["halted"]:
        st.error(f"New entries are HALTED: {status['halt_reason'] or 'manual'}. Exits still go through.")
    c = st.columns(3)
    if status["halted"]:
        if c[0].button("Resume entries"):
            ex.set_halted(False)
            st.rerun()
    elif c[0].button("Halt new entries"):
        ex.set_halted(True, "manual via dashboard")
        st.rerun()
    confirm = c[2].checkbox("I want to close every bot-owned position")
    if c[1].button("Flatten all", disabled=not confirm):
        for r in ex.flatten():
            (st.success if r.status == "FILLED" else st.warning)(f"{r.status}: {r.message}")

    owners = {o["symbol"]: o for o in status["owners"]}
    for a in status["accounts"]:
        if "error" in a:
            st.warning(f"{a.get('broker', '')}: {a['error']}")
            continue
        st.subheader(f"{a['broker']} account")
        m = st.columns(3)
        m[0].metric("Equity", f"{a['equity']:,.2f} {a['currency']}")
        m[1].metric("Cash", f"{a['cash']:,.2f}")
        m[2].metric("Open positions", len(a["positions"]))
        if a["positions"]:
            st.dataframe(pd.DataFrame([{
                "symbol": p["symbol"], "side": "LONG" if p["units"] > 0 else "SHORT", "units": abs(p["units"]),
                "avg price": p["avg_price"], "uPnL": round(p["unrealized_pnl"], 2),
                "owner": owners.get(p["symbol"], {}).get("source", "manual"),
                "stop": owners.get(p["symbol"], {}).get("stop"),
            } for p in a["positions"]]), hide_index=True, use_container_width=True)

    lim = status["limits"]
    st.caption(f"Risk {lim['risk_per_trade']:.1%} per trade · max {lim['max_open_positions']} positions · "
               f"{lim['max_leverage']:g}x leverage · daily loss limit {lim['daily_loss_limit']:.0%}"
               + (f" · symbols: {', '.join(lim['allowed_symbols'])}" if lim["allowed_symbols"] else ""))

    st.subheader("Mirror paper deployments to the broker")
    active = [d for d in store().deployments() if d["status"] == paper.ACTIVE]
    if not active:
        st.caption("No active paper deployments.")
    for d in active:
        on = st.toggle(f"#{d['id']} {d['exchange']}:{d['symbol']} {d['interval']} {d['strategy']}",
                       value=bool(d.get("broker_mirror")), key=f"mirror_{d['id']}")
        if on != bool(d.get("broker_mirror")):
            store().set_mirror(d["id"], on)

    st.subheader("Order journal")
    orders = ex.orders(100)
    if orders.empty:
        st.caption("No orders yet.")
    else:
        st.dataframe(orders.drop(columns=["id"], errors="ignore"), hide_index=True, use_container_width=True)

    st.subheader("TradingView webhook")
    cfg = WebhookConfig.from_env()
    if cfg.secret:
        st.success(f"Enabled — the bot listens on {os.getenv('WEBHOOK_HOST', '127.0.0.1')}:"
                   f"{os.getenv('WEBHOOK_PORT', '8080')}{cfg.path}")
    else:
        st.info("Disabled. Set WEBHOOK_SECRET (16+ random characters) in .env and restart the bot.")
    st.markdown("Paste this into the TradingView alert **Message** box (replace the secret and strategy name):")
    st.code(ALERT_TEMPLATE, language="json")
    alerts = AlertStore().recent(50)
    if not alerts.empty:
        st.dataframe(alerts.drop(columns=["alert"]), hide_index=True, use_container_width=True)


PAGES = {"Paper trading": page_paper, "Research": page_research, "Broker": page_broker, "Market": page_market}
choice = st.sidebar.radio("Page", list(PAGES))
st.sidebar.caption("Research only — not financial advice. Live trading is blocked until paper results exist.")
PAGES[choice]()
