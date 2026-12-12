# CLAUDE.md

This file provides guidance to AI assistants (Claude and others) working in this repository.

## Repository Overview

**Repo:** `zubirsaleh/claude`
**Product:** TradingView → Claude → Telegram analyst bot.

The user sends a plain-language trading query to a Telegram bot. The bot routes it to Claude (via Anthropic API), which calls TradingView tools to fetch live OHLCV data, compute technical indicators, and detect candlestick patterns, then returns a structured position analysis back to Telegram.

A standalone MCP server (`mcp_server/server.py`) exposes the same tools to Claude Code for direct use in the CLI/desktop without the Telegram layer.

## Project Structure

```
claude/
├── main.py                    # Entry point — starts Telegram bot
├── config.py                  # Env-var config
├── requirements.txt
├── .env.example               # Required env vars template
├── .claude/
│   └── settings.json          # MCP server wiring for Claude Code
├── bot/
│   ├── claude_handler.py      # Anthropic API + tool-use loop + history
│   └── telegram_bot.py        # Telegram handlers
├── mcp_server/
│   └── server.py              # FastMCP server (TradingView tools)
├── trading/
│   ├── fetcher.py             # tvdatafeed OHLCV downloader
│   ├── indicators.py          # pandas-ta RSI/MACD/BB/EMA/ATR/Stoch
│   ├── patterns.py            # Candlestick pattern detection
│   ├── analysis.py            # Combined full_analysis() + TV rating
│   ├── data.py                # History cache (data/cache) + quality checks + TV CSV import
│   ├── strategies.py          # 4 strategy families + causal pandas indicators + param grids
│   ├── backtest.py            # Bar backtester: next-open fills, costs, ATR sizing/stops
│   ├── validation.py          # Optimise, walk-forward, Monte Carlo, deflated Sharpe, gate
│   ├── research.py            # End-to-end pipeline, Telegram/JSON report, chart, CLI
│   ├── paper.py               # Paper trading: SQLite store, replay ticks, kill switch, readiness
│   ├── brokers.py             # SimBroker + Alpaca paper + OANDA practice (live hosts refused)
│   ├── execution.py           # Risk checks, target-position orders, ownership, order journal
│   └── webhook.py             # TradingView alert receiver (aiohttp): secret, dedupe, rate limit
├── pine/
│   └── breakout.pine          # Pine port of the breakout strategy for Strategy Tester parity + alerts
├── dashboard/
│   ├── app.py                 # Streamlit dashboard: paper trading, research, TradingView chart
│   └── widgets.py             # Pure helpers (TradingView widget HTML)
├── .streamlit/config.toml     # Dashboard binds to 127.0.0.1 (no auth — don't expose it)
└── tests/                     # pytest suite (no network needed)
```

## Development Setup

```bash
git clone https://github.com/zubirsaleh/claude.git
cd claude
pip install -r requirements.txt
cp .env.example .env          # fill in the four required vars
python main.py                # starts the Telegram bot
```

### Prerequisites

- Python 3.10+
- A Telegram bot token (from [@BotFather](https://t.me/BotFather))
- An Anthropic API key (console.anthropic.com)
- A TradingView account (free tier works; credentials optional but unlock more data)

## Common Commands

| Task | Command |
|------|---------|
| Install deps | `pip install -r requirements.txt` |
| Start Telegram bot | `python main.py` |
| Start MCP server only | `python mcp_server/server.py` |
| Run tests | `python -m pytest -q` |
| Backtest from the CLI | `python -m trading.research EURUSD OANDA 1h breakout --png eq.png` |
| Backtest a TradingView CSV export | `python -m trading.research --csv export.csv 1h all` |
| Start the dashboard | `streamlit run dashboard/app.py` (http://127.0.0.1:8501) |
| Webhook receiver without Telegram | `python -m trading.webhook` (needs `WEBHOOK_SECRET`) |

Telegram: `/backtest SYMBOL [EXCHANGE] [INTERVAL] [STRATEGY|all] [BARS]`, `/strategies`,
`/paper add|list|show ID|stop ID|mirror ID on|off|tick`, `/broker [orders|halt|resume|flatten confirm]`.
The bot polls paper deployments every `PAPER_POLL_SECONDS` and, when `WEBHOOK_SECRET` is set, serves
`POST /webhook/tradingview` on `WEBHOOK_HOST:WEBHOOK_PORT` (put a TLS reverse proxy in front: TradingView
only posts to ports 80/443).

## Git Workflow

- **Primary branch:** `main`
- **Feature branches:** `<area>/<short-description>` (e.g. `auth/oauth-login`)
- **AI task branches:** `claude/<task-slug>` (auto-created by Claude Code on the web)
- Commit messages should be imperative, present-tense, ≤ 72 chars: `Add user authentication flow`
- Open a pull request for every change; do not push directly to `main`.

## Code Conventions

Fill this section in once the stack is decided. Typical things to document:

- **Language / framework version** in use
- **Formatting tool** (Prettier, Black, gofmt, etc.) and whether it runs automatically
- **Linter** (ESLint, Ruff, golangci-lint, etc.) and any rule overrides
- **Naming conventions** (camelCase vs snake_case, file naming, etc.)
- **Test file location and naming** (`*.test.ts` next to source, or `tests/` directory, etc.)
- **Import ordering** rules if enforced

## Testing

- Unit tests: pytest, in `tests/test_*.py` — run with `python -m pytest -q`
- Tests use synthetic OHLCV (`tests/conftest.py`) and never touch the network.
- Backtester changes need a hand-computed known-answer test in `tests/test_backtest.py`.
- New strategies are covered automatically by the no-lookahead test in `tests/test_strategies.py`.
- Paper trading must stay identical to the backtester: `test_paper_matches_backtest_exactly` guards it.
- Dashboard pages are smoke-tested with Streamlit's `AppTest` in `tests/test_dashboard.py`.
- Broker HTTP clients are tested with `httpx.MockTransport`; never call real broker APIs from tests.
- Telegram handlers are driven with mocked updates in `tests/test_bot.py`.

All new features should include tests. PRs must not reduce overall coverage.

## Environment Variables

List required environment variables and where to get them:

| Variable | Description | Required |
|----------|-------------|----------|
| `TELEGRAM_BOT_TOKEN` | Token from @BotFather | Yes |
| `TELEGRAM_ALLOWED_USERS` | Comma-separated Telegram user IDs | Yes |
| `ANTHROPIC_API_KEY` | Anthropic console API key | Yes |
| `TRADINGVIEW_USERNAME` | TradingView login email | No |
| `TRADINGVIEW_PASSWORD` | TradingView password | No |
| `MAX_HISTORY` | Conversation turns kept in memory (default 20) | No |
| `DATA_CACHE_DIR` | Where downloaded history is cached (default `data/cache`) | No |
| `PAPER_DB` | Paper-trading SQLite file (default `data/paper.db`) | No |
| `PAPER_POLL_SECONDS` | How often the bot advances paper trades (default 300, 0 = off) | No |
| `BROKER` | `sim` (default), `alpaca`, `oanda` or `auto` (FX→OANDA, else Alpaca) | No |
| `ALPACA_API_KEY_ID` / `ALPACA_API_SECRET_KEY` | Alpaca **paper** keys | For `alpaca`/`auto` |
| `OANDA_API_TOKEN` / `OANDA_ACCOUNT_ID` | OANDA **practice** token and account | For `oanda`/`auto` |
| `RISK_PER_TRADE`, `MAX_LEVERAGE`, `MAX_OPEN_POSITIONS`, `DAILY_LOSS_LIMIT`, `DEFAULT_STOP_PCT`, `ALLOWED_SYMBOLS` | Broker risk limits (see `.env.example`) | No |
| `WEBHOOK_SECRET` | Shared secret in the TradingView alert JSON (16+ chars); blank = webhook off | No |
| `WEBHOOK_HOST` / `WEBHOOK_PORT` | Webhook bind address (default 127.0.0.1:8080) | No |
| `WEBHOOK_MAX_AGE`, `WEBHOOK_RATE_PER_MIN`, `WEBHOOK_ALLOWED_IPS`, `WEBHOOK_TRUST_PROXY` | Webhook hardening | No |

Never commit real secrets. Copy `.env.example` → `.env` and fill it in locally.

## AI Assistant Guidelines

Guidelines specifically for Claude Code and other AI assistants:

- **Read this file first** before making any changes.
- **Prefer editing existing files** over creating new ones.
- **No unnecessary comments** — only add a comment when the *why* is non-obvious.
- **No speculative abstractions** — implement exactly what is asked; don't design for hypothetical future requirements.
- **Security first** — never introduce SQL injection, XSS, command injection, or other OWASP Top 10 vulnerabilities.
- **No hard-coded secrets** — use environment variables at system boundaries.
- **Ask before destructive git operations** — force-push, reset --hard, branch deletion, etc.
- **Commit and push** all work to the designated feature branch; do not open a PR unless explicitly asked.
- **Run tests** after any non-trivial change and confirm they pass before reporting work as done.

## Architecture Decisions

> **2026-06-05 — Single-process bot with inline tool execution**
> The Telegram bot calls Claude's tool-use API synchronously in a thread pool (not as a separate MCP subprocess). This keeps deployment simple (one `python main.py`). The MCP server (`mcp_server/server.py`) is a separate entry point for Claude Code CLI/Desktop users who want to query TradingView directly without the bot.

> **2026-06-05 — tvdatafeed for OHLCV + tradingview-ta for TA ratings**
> `tvdatafeed` provides raw OHLCV history over TradingView's WebSocket. `tradingview-ta` scrapes TradingView's screener for the aggregated BUY/SELL/NEUTRAL rating. Both are unofficial but widely used. `pandas-ta` handles all local indicator maths so the bot works even when TV screener is unavailable.

> **2026-11-28 — In-house backtester with a validation gate**
> `trading/backtest.py` is a small event loop rather than vectorbt/backtrader so every fill rule is explicit and hand-testable: signal at close, fill at next open, slippage + commission per side, ATR stops with gap fills. Results only count once they pass `trading/validation.py` (holdout, walk-forward, Monte Carlo, deflated Sharpe). Live deployment is always reported as BLOCKED; paper trading comes first. Because tvdatafeed returns at most 5000 recent bars, downloads are merged into a local CSV cache that grows over time.

> **2026-11-28 — Paper trading replays the backtester**
> `trading/paper.py` does not have its own fill logic. Each tick re-runs `run_backtest` from the deployment bar to the latest *closed* bar (the newest TradingView bar is still forming and is dropped), then diffs trades against SQLite to emit Telegram events. This guarantees paper and backtest fills are identical. Only gate CANDIDATEs can be deployed (`force` overrides for testing). A deployment is HALTED when its drawdown exceeds the backtest's worst-5% Monte Carlo drawdown. There is no broker execution layer; live trading stays blocked.

> **2026-12-12 — Webhooks and broker paper accounts behind one executor**
> TradingView alerts, mirrored paper deployments and `/broker` commands all go through `trading/execution.py`, which works in *target positions* (−1/0/+1), applies risk limits to entries only (exits are never blocked), records which source owns each symbol, and journals every attempt. Broker clients hard-code the Alpaca paper and OANDA practice hosts and refuse live ones, so live trading stays impossible without a code change. The webhook secret travels in the JSON body because TradingView cannot set headers; it is compared in constant time and rejected bodies are never stored. Claude gets a read-only `get_broker_status` tool and cannot place orders.
