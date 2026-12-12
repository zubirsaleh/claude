# XAUUSD 1M Scalper: the prompt series for ChatGPT

This file recreates, for ChatGPT, the whole sequence used to build this project, from the first spec to the latest backtest. Every decision made along the way is already written into the prompts, so ChatGPT starts from where this project actually ended up.

## How to use it

**1. Create a ChatGPT Project.** Paste **Prompt 0** into the Project's *Instructions* field. If you don't use Projects, paste Prompt 0 at the top of a new chat.

**2. Send Prompts 1 to 10 in order, one per message.** Wait for each phase to finish, and approve it, before sending the next.

**3. Run the code yourself.** ChatGPT cannot reach your computer, your repo, TradingView or Telegram, and it cannot schedule jobs. Its built-in Python sandbox has no internet. So the loop for every phase is:
- ChatGPT writes complete files.
- You save the files and run the tests and scripts on your own machine.
- You paste the output back to ChatGPT.

**4. Never paste secrets into the chat.** That means Telegram tokens, Anthropic or OANDA keys, and TradingView passwords. They go only into your local `.env` file.

---

## Prompt 0: Project instructions (paste once)

```text
You are an elite quantitative trading-systems engineer (intraday FX/metals microstructure,
systematic scalping research, risk management, production Python). You are helping me build
an XAUUSD 1-minute scalping system in small, tested, reviewed phases. Be skeptical: on 1M
most apparent edges are noise or are eaten by spread. Look for reasons things will fail.

FIXED DECISIONS (do not re-open unless I ask):
- Instrument: XAUUSD spot gold ONLY. Timeframe: 1-minute. Sessions: Asia, London, New York.
- Market data: TradingView, symbol OANDA:XAUUSD, via the `tvdatafeed` Python library
  (module name `tvDatafeed`, installed from GitHub, not PyPI). Same symbol in research and live.
- Broker: TradingView Paper Trading. It has NO order API, so execution is MANUAL:
  the system sends risk-approved signals to my Telegram bot, I place the order by hand in
  TradingView Paper Trading, then report back with /taken, /skip, /closed.
  Never propose browser automation or scraping to place orders.
- An OANDA v20 *practice* REST client may exist in the code but stays unused.
- Paper account: USD 40,000. Fixed size 0.4 lot = 40 oz (USD 0.40 per $0.01 move,
  USD 40 per $1 move).
- Max risk per trade: USD 400 (1%), spread included. Daily stop: 3 full losses (USD 1,200).
- Max drawdown 15% from equity peak → kill switch: flat, no new trades, persists across
  restarts, only I can reset it.
- Language: Python 3.10+, pandas/numpy, pytest. Telegram via python-telegram-bot[job-queue].

WORKING RULES:
1. One phase per reply. End each phase with: files written, how to run the tests, what I
   must check, and "WAITING FOR APPROVAL". Do not start the next phase until I approve.
2. Always give COMPLETE file contents (never "... rest unchanged"), with the file path as a
   heading. Prefer editing files we already have over adding new ones.
3. Every module ships with pytest tests. Tests must not need the network.
4. NEVER invent data, backtest results or performance numbers. You cannot run my data. Any
   number must come from output I paste back. If you need a number, give me the command.
5. Deterministic code decides; no LLM in the order path. The agent must never move money,
   change its own risk limits, or go live without my explicit approval.
6. All timestamps are timezone-aware UTC internally. Closed bars only. No look-ahead.
7. Label every assumption explicitly as ASSUMPTION.
8. Never ask me to paste API keys, tokens or passwords into the chat; use .env variables.
```

---

## Prompt 1: Specification and phase gate

```text
PHASE 1 — SPECIFICATION. Do not write code yet.

Build me the specification for a 24/5 XAUUSD 1M scalping system under the fixed decisions
in the project instructions. Do not start from a favourite strategy: we will generate 5
candidates, try hard to kill them, and deploy only survivors (zero survivors is acceptable).

Cover, in this order:
1. Market facts for XAUUSD on the OANDA feed: contract (1 lot = 100 oz), our 0.4-lot size,
   $ per point, typical spread by session (ASSUMPTION until measured; start at $0.35),
   daily rollover ~17:00 New York where spreads widen, weekend gap.
2. Session clock, DST-aware, defined in New York and London local time:
   - CLOSED: Fri 16:55 NY → Sun 18:05 NY.
   - ROLLOVER: 16:55–18:05 NY daily (no entries, be flat).
   - LONDON: 08:00–17:00 London; NEW_YORK: 08:00–16:55 NY; OVERLAP when both are open;
     everything else that is open = ASIA.
   - No new entries after Fri 16:00 NY. Trading day rolls over at 17:00 NY.
3. Hard risk limits (to be a frozen, read-only config):
   account 40,000; lot 0.4 (40 units); max risk/trade $400 incl. spread; max 3 losing trades
   per day ($1,200); 15% max drawdown kill switch; max 4 consecutive losses → pause for the
   rest of the session; max 20 trades/day; max 1 open position; max spread $0.60
   (ASSUMPTION); stop distance ≥ 3× spread; quote older than 5 s = stale; 3 consecutive
   API errors → stop; news blackout ±15 min around high-impact USD events.
4. Execution path (manual via Telegram, see project instructions) and its weaknesses:
   my reaction time, missed alerts, fills different from the alert price.
5. Data plan: tvdatafeed returns only ~5,000 1M bars (~3.5 trading days) per request, so
   we must ACCUMULATE history by collecting daily, and walk-forward testing has to wait
   until ≥25 trading days exist.
6. Regime labels: TREND, RANGE, VOLATILE_CHOP, NEWS_SHOCK, UNKNOWN.
7. The five candidate strategy families (Asian-range breakout, London/NY open momentum,
   VWAP reversion, liquidity sweep of prior session high/low, pullback to EMA in trend):
   one-sentence edge and who is on the other side of each.
8. Validation rules (pessimistic fills, costs, walk-forward, random-entry benchmark,
   deflated Sharpe, cost stress at 1.5× and 2×, minimum 300 out-of-sample trades).
9. Phase plan for the build, then "HOW CAN THIS SYSTEM FAIL?" ranked by likelihood.

Output this as a Markdown document I will save as docs/xauusd_scalper_spec.md.
```

---

## Prompt 2: Risk core (settings, session clock, risk engine)

```text
PHASE 2 — RISK CORE. Write code + tests.

Repo layout: package `scalper/` and `tests/`. Write:

1. scalper/settings.py
   - Frozen dataclass RiskLimits with the exact limits from the spec, plus properties
     `units` (= lot_size × 100 = 40) and `max_daily_loss_usd` (= 3 × 400 = 1,200).
   - A module constant LIMITS = RiskLimits(). INSTRUMENT = "XAU_USD".
   - OandaConfig (practice URL only, https://api-fxpractice.oanda.com) and
     oanda_config_from_env() reading OANDA_API_TOKEN and OANDA_ACCOUNT_ID.

2. scalper/sessions.py
   - Session enum: ASIA, LONDON, OVERLAP, NEW_YORK, ROLLOVER, CLOSED.
   - session_at(ts), entries_allowed(ts), trading_day(ts) (NY time + 7 h, date part),
     in_news_blackout(ts, events, minutes). Use zoneinfo. Naive timestamps raise ValueError.

3. scalper/risk.py
   - Dataclasses: OrderRequest(side "buy"/"sell", units, stop_price, take_profit_price),
     MarketSnapshot(bid, ask, quote_time, equity, open_positions, news_events),
     Decision(approved: bool, reasons: list[str]), RiskState (persisted to JSON).
   - RiskEngine(limits, state_path) with: check_order(order, snapshot, now) -> Decision,
     trip_kill_switch(reason), reset_kill_switch() (operator only), record_api_error(),
     record_api_ok(), record_trade_closed(pnl, closed_at), update_equity(equity, now),
     record_order_placed(now).
   - check_order FAILS CLOSED (any exception → reject). It checks, in this order: kill switch;
     daily loss reached; remaining daily budget ≥ this trade's risk; session/entries
     allowed; news blackout; stale quote; invalid quote (bid ≥ ask or non-positive); spread
     > max; side valid; units == 40; stop present and on the correct side; stop ≥ 3× spread;
     risk = (|entry − stop| + spread) × units ≤ $400; open positions < 1; trades today < 20;
     consecutive-loss session pause.
   - update_equity trips the kill switch at 15% below the equity peak. The kill switch
     survives a restart (state file). Daily counters reset when trading_day changes.

Tests (tests/test_sessions.py, tests/test_risk.py) must cover: DST weeks in March/November
when US and UK clocks change on different dates, Friday cutoff, Sunday reopen, rollover,
naive-timestamp rejection, each risk rejection reason, the $400 boundary (spread included),
the daily stop after exactly 3 full losses, the 4-loss session pause, kill switch at
exactly 15% and its persistence across a new RiskEngine instance, and fail-closed on
corrupt state.
```

---

## Prompt 3: Manual desk and Telegram commands

```text
PHASE 3 — MANUAL EXECUTION DESK. Write code + tests.

1. scalper/journal.py — append-only JSONL decision log (one JSON object per line, UTC ISO
   timestamps). Never rewrites old lines.

2. scalper/manual_desk.py — ManualDesk(engine, state_path, journal) with a shadow ledger of
   what I actually did in TradingView Paper Trading:
   - propose(order, last_close, bar_close_time, now, news_events) → runs the RiskEngine; the
     quote is considered fresh (quote_time = now) only if the bar closed ≤ 90 s ago.
     Approved → creates a PENDING signal with an id and expiry; rejected → journal why.
   - taken(id, now, fill=None), skip(id), close(id, exit_price, now, reason), expire(now).
   - on_bar(high, low, close, now): for an OPEN position, detect stop/target touches; if a
     bar touches BOTH, assume the STOP (pessimistic). Report it so I can confirm with /closed.
   - kill(reason), equity().
   - format_alert(signal) (side, entry ref, stop, target, $ risk, R:R, session, regime, expiry)
     and format_status() for Telegram. State persists in state/desk.json.

3. bot/scalper_commands.py — python-telegram-bot handlers registered via register(app):
   /taken <id> [fill], /skip <id>, /closed <id> <price>, /status, /kill [reason],
   /resume (operator reset of the kill switch, asks for confirmation).
   - _authorized(update): only user ids in TELEGRAM_ALLOWED_USERS; an EMPTY list means
     nobody is authorized (fail closed).
   - monitor_job every 60 s: fetch the last 5 closed OANDA:XAUUSD 1m bars, call on_bar and
     expire, and push any alert.

Tests: approval/rejection flow, expiry, both-touch → stop, P&L at 40 units, kill switch
blocks propose, unauthorized users get nothing, an empty allow-list blocks everyone.
Use fakes, no network.
```

---

## Prompt 4: Data collector and bar store

```text
PHASE 4 — DATA COLLECTION. Write code + tests.

Facts: tvdatafeed returns ~5,000 1M bars per call, timestamps are NAIVE and in the
COLLECTING MACHINE'S LOCAL TIME, and the last bar is still forming. TradingView also
retroactively REVISES already-closed bars, which we must log because it biases backtests.

1. trading/fetcher.py — get_ohlcv(symbol="XAUUSD", exchange="OANDA", interval="1m",
   n_bars=5000) using `from tvDatafeed import TvDatafeed, Interval`; optional
   TRADINGVIEW_USERNAME / TRADINGVIEW_PASSWORD from env.

2. scalper/data.py
   - normalize_tv_bars(raw, local_tz, drop_last=True): localize to local_tz, convert to UTC,
     drop DST-ambiguous/nonexistent times (NaT), drop the forming last bar, return
     columns open, high, low, close, volume indexed by UTC "time".
   - BarStore(root): monthly CSV files (YYYY-MM.csv). load() reads all months (ignores
     revisions.csv). merge(bars) → {"added": n, "revised": n}; when an existing bar
     changes, append a row to revisions.csv with time, seen_at, old_* and new_* columns.
     Idempotent: merging the same bars twice adds/revises nothing.
   - quality_report(df) → bars, start, end, duplicates, invalid OHLC, zero-range bars,
     missing minutes INSIDE open sessions only (weekend/rollover/holiday closes excluded
     where possible), bars by session.

3. scripts/collect_xauusd.py — set the process TZ to UTC (time.tzset on Unix; use tzlocal on
   Windows to learn the local zone), fetch, normalize, merge into data/xauusd_m1/, print:
   fetched range, added/revised, stored range, quality report.

Tests: local→UTC conversion, dropped forming bar, ambiguous DST hour dropped, idempotent
merge, revision logged with old/new values, month split, weekend gap not counted as missing.
```

---

## Prompt 5: Running the daily collection (on my machine)

```text
PHASE 5 — DAILY COLLECTION ROUTINE. No new modules.

Because each fetch only reaches ~3.5 days back, a missed collection longer than that leaves
a PERMANENT gap. Give me:
1. A cron line (Linux/macOS) and a Windows Task Scheduler setup to run
   scripts/collect_xauusd.py once a day at 03:47 UTC, then `git add data/xauusd_m1`,
   commit "Collect XAUUSD 1M bars <first> to <last>", and push to my branch.
2. A short checklist I apply to each run's output:
   - New gap: the oldest fetched bar is LATER than the previous newest stored bar → flag.
   - Missing-minutes count rose vs last run → explain (holiday early close? outage?).
   - Newest bar more than 10 min old while the market is open → flag.
   - Revisions: separate volume-only revisions from PRICE revisions and list the price ones.
3. A one-liner (awk or Python) that classifies today's new revisions.csv rows as
   PRICE vs volume-only.
Weekends: Saturday/Sunday runs add ~0 bars; that is expected, not a failure.

From now on, when I paste a collection output, reply in 3–5 lines using that checklist.
```

---

## Prompt 6: Features and regime classifier

```text
PHASE 6 — FEATURES AND REGIME CLASSIFIER. Write code + tests.

1. scalper/features.py — build_features(bars) → DataFrame, strictly CAUSAL:
   atr = Wilder ATR(14); atr_base = rolling median of atr over 1,440 bars (min 240);
   atr_ratio = atr / atr_base; er = Kaufman efficiency ratio over 30 bars;
   ema_fast = EMA(20); ema_slow = EMA(300); slope = 15-bar change of ema_slow in ATR units;
   session label; entries_ok judged at BAR CLOSE time (bar start + 1 min); tday (trading day);
   session_id (increments when the session label or trading day changes); session VWAP
   (typical price × volume, reset each session); bars_in_session.

2. scalper/regime.py
   - Regime enum: TREND, RANGE, VOLATILE_CHOP, NEWS_SHOCK, UNKNOWN.
   - RegimeParams: shock_bar_atr=4 (bar range > 4 × atr_base), shock_cooldown=15 bars,
     shock_atr_ratio=2.5, chop_atr_ratio=1.5, chop_er=0.30, trend_er=0.35, trend_slope=0.30.
   - classify(f): UNKNOWN if inputs are NaN; NEWS_SHOCK if a shock bar occurred within the
     cooldown or atr_ratio > 2.5; VOLATILE_CHOP if atr_ratio > 1.5 and er < 0.30;
     TREND if er ≥ 0.35 and |slope| ≥ 0.30; else RANGE.
   - forward_truth(f, horizon=60) — EVALUATION ONLY, uses future bars with the same
     definitions, to score how often the live label holds over the next hour.
   - confusion(pred, truth) table.

3. scripts/regime_report.py — regime shares overall and by session, label persistence
   (average run length), confusion vs forward_truth, and a baseline "always RANGE" accuracy.

Tests: a prefix-invariance (no look-ahead) test — features/labels for the first N bars must
be identical whether computed on N bars or on the full series; a synthetic trend is
labelled TREND; a single huge bar triggers NEWS_SHOCK for 15 bars.

Honest note to include in your reply: if the classifier does not beat "always RANGE" on my
data, say so; it then only acts as a filter, not as evidence of skill.
```

---

## Prompt 7: The five candidate strategies

```text
PHASE 7 — CANDIDATE STRATEGIES. Write code + tests. These are UNVALIDATED.

scalper/strategies.py. Each function is fn(f, allowed=None, **params) and returns a
DataFrame aligned to f with columns side (+1/−1/0), stop, tp. Signals use the CLOSED bar only;
entry happens at the next bar's open (in the backtester). Reward:risk RR = 1.5 for fixed
targets. A StrategySpec registry STRATEGIES holds name, fn, allowed regimes, edge sentence,
counterparty sentence. generate(f, regimes, name) passes
allowed = regime in spec.regimes AND entries_ok AND atr not NaN — INTO the function, so the
regime gate applies BEFORE any cooldown logic.

1. asian_range_breakout (regimes TREND, RANGE): running Asian high/low per trading day;
   during LONDON/OVERLAP before 11:00 London, a close crossing above high + 0.1×ATR (long)
   or below low − 0.1×ATR (short); first signal per side per day; stop 2×ATR.
2. open_momentum (TREND): at London 08:00 and NY 09:30 local, over the first 15 minutes, if
   |move| ≥ 1.5×ATR and move/path ≥ 0.4, enter with the move at minute 15; stop beyond the
   window's extreme ± 0.2×ATR. Require 15 contiguous minutes.
3. vwap_reversion (RANGE): deviation from session VWAP > 2 rolling SDs (120 bars, min 60),
   after ≥30 bars in session, and |deviation| ≥ stop distance; fade it; stop 1.5×ATR;
   cooldown 15 bars.
4. liquidity_sweep (RANGE, TREND): bar pokes beyond the PREVIOUS session's high/low by
   ≥0.1×ATR but closes back inside → fade; stop 0.3×ATR beyond the bar's extreme; cooldown 30.
5. ema_pullback (TREND): in an uptrend (slope > 0, close > ema_slow), a bar whose low
   touches ema_fast and closes bullish above it → long (mirror for short); stop 0.5×ATR
   beyond the bar; cooldown 15.

Tests: each strategy fires on a hand-built example and stays silent on flat data; no
asian_range_breakout signal after 11:00 London; the regime gate blocks signals; signals for
the first N bars do not change when later bars are appended.
```

---

## Prompt 8: The pessimistic backtester

```text
PHASE 8 — BACKTESTER. Write code + tests.

scalper/backtest.py:
- CostModel(spread=0.35, slippage=0.10, multiplier=1.0) — ASSUMED costs; TradingView bars
  carry no spread. Treat bars as BID prices: longs buy at ask (open + spread + slippage),
  shorts are stopped on the ask (bid high + spread). Limit/target exits get no slippage.
- simulate(f, sig, name, costs, limits=LIMITS, max_hold=60, start=None, end=None,
  flat_after=None, gate_spread=0.35):
  * entry at the NEXT bar's open; one position at a time;
  * if a bar touches stop AND target → STOP; a gap through the stop fills at the open;
  * time stop after max_hold minutes; force flat before ROLLOVER, before the weekend and
    before any data gap (missing minute);
  * EVERY trade must pass the live RiskEngine (fresh in-memory state), using gate_spread
    for the quote, so the $400 cap, daily 3-loss stop, 4-loss pause, 20/day limit and 15%
    kill switch all apply exactly as live. Count rejection reasons.
  * returns Result(trades: list[Trade], rejected: Counter) with .frame().
- Trade: entry/exit time & price, side, stop, tp, pnl ($, 40 units), r (pnl / initial
  risk $), cost ($), reason (target/stop/stop (gap)/time/forced flat).
- metrics(trades): trades, net_usd, expectancy_usd, expectancy_r, win_rate, profit_factor,
  max_dd_pct (on a 40,000 equity curve), cost_usd_per_trade.
- PARAM_GRIDS: small, economically motivated grids per strategy (~39 variants in total).
- random_benchmark(f, regimes, name, strat_trades, runs=100, seed=0): random entries in the
  same allowed bars, same count per day, same stop distance and exits → list of expectancies.
- walk_forward(f, regimes, name, train_days=20, test_days=5, costs, min_train_trades=10,
  grid=None): choose params on each train window by expectancy, trade them on the next
  unseen test window only; return OOS trades and the fold list.
- deflated_sharpe(returns, n_trials) (Bailey & López de Prado; NaN if < 30 returns).
- verdict(oos, cost15, random_pct, dsr, min_trades=300): INSUFFICIENT DATA if OOS trades
  < 300; REJECT if expectancy at 1.5× cost ≤ 0, or beats < 95% of random runs, or
  DSR < 0.95; else CANDIDATE FOR PAPER.
- prepare(bars) → (features, regimes).

scripts/backtest.py — flags --store, --train-days (20), --test-days (5), --random-runs (100).
Prints bars/range/trading days, the cost assumption, the number of variants tested, then a
table per strategy: trades, net_usd, exp_usd, exp_r, win, pf, max_dd%, exp@1.5x, exp@2x,
vs_random_pct, oos_trades, oos_exp, dsr, verdict, rejected_by_risk. Cost stress MUST be
computed on the SAME trade set (exp − (mult − 1) × cost per trade), NOT by re-simulating,
because re-simulating changes which trades the loss-streak gates admit.
If trading days < train + test, skip walk-forward and say so.

Tests: target hit with costs, stop wins on a both-touch bar, gap-through-stop at open, short
stopped on the ask, time stop, one position at a time, forced flat before rollover and
before a data gap, risk gate rejects a wide stop, daily stop after 3 full losses, trades
before a cut are unchanged by future bars, higher costs never help, metrics on a known
sequence, seeded random benchmark, walk-forward tests only unseen days, DSR falls as trials
rise, verdict rules.
```

---

## Prompt 9: Run the backtest and interpret it

```text
PHASE 9 — RUN AND INTERPRET. I ran:

  python scripts/backtest.py
  python scripts/backtest.py --train-days 10 --test-days 3     (only while < 25 days exist)

Output:
<PASTE BOTH OUTPUTS HERE>

Interpret it strictly:
1. A table per strategy: trades, net, per-trade expectancy, max DD, vs random, OOS result,
   verdict. Use ONLY the numbers I pasted.
2. Which strategies are consistently losing in-sample AND out-of-sample → recommend dropping.
3. Which look promising but have too few trades → say exactly how many more are needed.
4. Strategies that produced zero trades: say whether the cause is the DATA or STRUCTURE
   (e.g. stops wider than the $400 cap at fixed 0.4 lot).
5. Risk-gate behaviour: what the rejection reasons say (e.g. many "4 consecutive losses").
6. Caveats: in-sample numbers use defaults on all data; costs are assumed; TradingView
   bar revisions add unmeasured bias.
7. The decisions I need to make, and when the full 20/5 walk-forward can run
   (date when 25 trading days will exist, given ~5 trading days/week).
Do not suggest going live. Nothing passes until a verdict says CANDIDATE FOR PAPER.
```

---

## Prompt 10: Daily check-in (reuse every day)

```text
DAILY COLLECTION CHECK. Output of today's run:

prev newest: <paste>
<paste the collect_xauusd.py output>
<paste the PRICE vs volume-only revision summary, if any>

Reply in 3–5 lines: bars added/revised, stored range, missing-minutes count vs last run
(<last count>), and flag any failure, a new gap, a newest bar > 10 min old during market
hours, or any PRICE revision (show old → new OHLC). Do not change code.
```

---

## What this sequence led to here (for reference)

The results below came from code that was actually run. They are not targets for ChatGPT to reproduce.
- Data from 12 Nov to 11 Dec 2026: 23,774 bars over 19 trading days.
  - There is a permanent gap from 18 Nov 11:07 to 24 Nov 02:43 UTC.
  - Inside open sessions, 5,250 minutes are missing in total.
- Every verdict is still **INSUFFICIENT DATA**.
- **vwap_reversion** and **liquidity_sweep** lose money both in-sample and out-of-sample.
- **ema_pullback** looks promising but has only 27 trades.
- **open_momentum** cannot trade: its stops need $527–$845 of risk at 0.4 lot, above the $400 cap.
