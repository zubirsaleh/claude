"""Telegram handlers for /broker, /paper mirror and the webhook callback, driven with mocks."""
import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from bot import telegram_bot as tb  # noqa: E402
from trading.brokers import SimBroker  # noqa: E402
from trading.execution import Executor, Intent, RiskLimits  # noqa: E402
from trading.webhook import Alert, AlertStore  # noqa: E402

USER = 111


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPER_DB", str(tmp_path / "paper.db"))
    monkeypatch.setenv("BROKER", "sim")
    monkeypatch.setattr(tb, "ALLOWED_USER_IDS", [USER])
    return tmp_path


def make_update(user=USER):
    msg = SimpleNamespace(reply_text=AsyncMock())
    return SimpleNamespace(effective_user=SimpleNamespace(id=user), effective_chat=SimpleNamespace(id=user),
                           message=msg)


def run(handler, *args, user=USER):
    upd = make_update(user)
    asyncio.run(handler(upd, SimpleNamespace(args=list(args))))
    return [c.args[0] for c in upd.message.reply_text.call_args_list]


def test_broker_denies_unknown_user():
    assert run(tb.cmd_broker, user=999) == ["Access denied."]


def test_broker_status_halt_resume_flatten():
    ex = Executor()
    ex.execute(Intent("webhook:a", "AAPL", 1, 100.0, 98.0))
    status = run(tb.cmd_broker)[0]
    assert "sim" in status and "AAPL" in status and "webhook:a" in status

    assert "halted" in run(tb.cmd_broker, "halt")[0]
    assert Executor().halted
    assert Executor().execute(Intent("webhook:b", "MSFT", 1, 50.0, 49.0)).status == "REJECTED"
    run(tb.cmd_broker, "resume")
    assert not Executor().halted

    assert "confirm" in run(tb.cmd_broker, "flatten")[0]
    assert Executor().owners()  # not closed without confirm
    out = run(tb.cmd_broker, "flatten", "confirm")[0]
    assert "FILLED" in out and not Executor().owners()
    assert "AAPL" in run(tb.cmd_broker, "orders")[0]


def test_paper_mirror_toggle_and_stop_flattens(env):
    from trading import paper
    from tests.test_paper import _deploy
    store = paper.PaperStore()
    dep_id = _deploy(store)

    assert "Usage" in run(tb.cmd_paper, "mirror", str(dep_id))[0]
    assert "<b>on</b>" in run(tb.cmd_paper, "mirror", str(dep_id), "on")[0]
    assert store.deployment(dep_id)["broker_mirror"] == 1

    Executor().execute(Intent(f"paper:#{dep_id}", "BTCUSDT", 1, 100.0, 95.0))
    out = run(tb.cmd_paper, "stop", str(dep_id))[0]
    assert "stopped" in out and "Broker: FILLED" in out
    assert not Executor().owners()


def test_webhook_callback_executes_and_notifies(env):
    db = env / "paper.db"
    sim = SimBroker(db, starting_cash=100_000, fee_bps=0, slippage_bps=0)
    ex = Executor(db, RiskLimits(), broker_factory=lambda s: sim)
    store = AlertStore(db)
    app = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    alert = Alert(symbol="AAPL", exchange="NASDAQ", interval="1h", target=1, price=100.0, stop=98.0,
                  strategy="breakout", time=None, key="k1")
    alert_id = store.add(alert, "1.2.3.4", "ACCEPTED")

    asyncio.run(tb._webhook_handler(app, store, ex)(alert, alert_id))
    assert sim.position("AAPL").units == 500
    assert store.recent().iloc[0]["status"] == "FILLED"
    (call,) = app.bot.send_message.call_args_list
    assert call.kwargs["chat_id"] == USER and "FILLED" in call.kwargs["text"]

    # Same signal again: NOOP is recorded but not pushed to Telegram.
    asyncio.run(tb._webhook_handler(app, store, ex)(alert, alert_id))
    assert app.bot.send_message.call_count == 1


def test_webhook_server_not_started_without_secret(monkeypatch):
    monkeypatch.delenv("WEBHOOK_SECRET", raising=False)
    app = SimpleNamespace(bot_data={}, bot=SimpleNamespace(send_message=AsyncMock()))
    asyncio.run(tb._start_webhook(app))
    assert "webhook_runner" not in app.bot_data
