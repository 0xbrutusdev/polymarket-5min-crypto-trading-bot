# Polymarket 5-Minute BTC Maker Bot

A post-only market maker for Polymarket's Bitcoin 5-minute Up/Down markets, with a paper venue, a replay lab, and a browser trading terminal.

Trading terminal: `http://127.0.0.1:8765/` (local; reach a server through an SSH tunnel)

中文说明: [README_ZH.md](README_ZH.md)

## Product Status (2026-12-17)

- Simulation live: real Polymarket book and trade prints, real Binance spot, a modelled queue, latency, partial fills and chain delays. Nothing is sent.
- Live trading live: deposit-wallet accounts (signature type 3), gasless split / merge / redeem through Polymarket's relayer, V2 position reads, and Polymarket's own auto-redeem handled without halting a window.
- Capital control live: one `TRADING_CAPITAL` setting sizes the split, the exposure cap, the daily loss limit and the drawdown stop in both modes.
- Account setup live: the funder is derived from the private key, Polygon RPC fails over across several Alchemy keys, and missing exchange approvals are granted at start.
- Terminal live: Polymarket-style Portfolio and Profit/Loss cards (1D / 1W / 1M / ALL) read from Polymarket's public Data API, order book, positions, risk limits, logs and a Clear history action.
- Strategy edge unproven: on replay the default settings are close to break-even, and the measured gain from the latest guards is small. Treat live results as a test, not a forecast.

## Risk & Usage Boundary

- Real funds are used once live mode is armed. Simulation is the default and nothing is signed until four gates are passed.
- This software reconstructs the visible behaviour of a public account. It is not that account, is not affiliated with it, and is not financial advice. It carries no warranty.
- You are responsible for the keys, the size, and the loss. Test in simulation before arming live.

## Core Capabilities

- Mints complete sets (1 Up + 1 Down for 1 USDC) about 293 s before each window opens, so both sides can be sold without buying.
- Rests one post-only ask on each side, priced at the spot-implied fair value plus an edge (`FAIR_EDGE`, default 0.03), and never through the bid.
- Keeps the pair balanced: a side that has sold more than `MAX_LEAN_SHARES` ahead is withdrawn until the other catches up, and a side that just filled rests for `FILL_COOLDOWN_SECONDS`.
- Pulls both asks for the last `QUOTE_PAUSE_FINAL_SECONDS` of the window, then merges every remaining pair at +358 s and redeems the unpaired winner at +366 s.
- Halts on stale data, slow loops, position mismatches, the daily loss limit, the drawdown stop, or the emergency-stop file.
- Replays the same engine against cached public prints, with markouts, regime breakdowns and a frozen audit dataset for train/test comparisons.

## Reference Architecture

```mermaid
flowchart LR
  MD["Polymarket market WebSocket (book, trades)"] --> ENG["Engine (portfolio.py + loop.py)"]
  SP["Binance spot feed"] --> ENG
  STRAT["strategy.py / execution.py / risk.py"] --> ENG
  ENG --> AD{"TRADING_MODE"}
  AD -->|SIMULATION| SIM["simadapter.py + ledger.py (paper venue)"]
  AD -->|LIVE, armed| LIVE["liveadapter.py + gateway.py (the only signer)"]
  LIVE --> CLOB["Polymarket CLOB (post-only orders)"]
  LIVE --> REL["Polymarket relayer (split / merge / redeem)"]
  LIVE --> RPC["Polygon RPC (balances, resolution)"]
  ENG --> BUS["events.py (event bus)"] --> TERM["terminal/ (browser, 127.0.0.1:8765)"]
  PM["Polymarket Data API (portfolio, P/L)"] --> TERM
```

## Quick Start

### Simulation (local)

```bash
pip install -r requirements.txt
python -m maker_bot.terminal
```

### Live (server)

```env
TRADING_MODE=LIVE
LIVE_TRADING_CONFIRM=YES
TRADING_CAPITAL=200
POLYMARKET_PRIVATE_KEY=0x...
ALCHEMY_KEYS=key1,key2,key3
```

```bash
chmod 600 maker_bot/.env
python -m maker_bot.live                     # account check, sends nothing
python -m maker_bot.livetest --yes           # 1 pUSD test: split, post-only order + cancel, merge
python -m maker_bot.terminal --no-browser    # starts DISARMED; type ARM LIVE in the terminal
```

### Terminal over SSH

```bash
ssh -i key.pem -N -L 8765:127.0.0.1:8765 ubuntu@YOUR_SERVER_IP
```

## Recent Highlights

- `TRADING_CAPITAL` controls the bot in both modes; each mint shrinks after losses and never exceeds the planned split. If the wallet holds less than this, the bot starts anyway and sizes from what the wallet holds; the loss limits still come from `TRADING_CAPITAL`.
- Fill cooldown (10 s) and a final-minute pause are on by default; on replay they cut the one-sided losses that came from several clips taken in one move.
- Live reads V2 positions from Polymarket's position manager and resolution from gamma, because the legacy CTF contract never reports for these markets.
- Polymarket's auto-redeem is detected on-chain: a merge or redeem it already paid is recorded as done instead of halting the window.
- A relayer "wallet busy" rejection is retried for up to 3 minutes instead of halting the window with `SPLIT_FAILED`.
- A post-only ask the bid reached first is checked against the live websocket bid before sending, and is logged as routine, not as an error.
- The terminal shows the wallet as polymarket.com does: portfolio, available to trade, and P/L before and after fees.

## Runtime Data (Recommended on VPS)

```env
BOT_DATA_DIR=/var/lib/maker-bot
```

- `<BOT_DATA_DIR>/live/state.json`: open windows, inventory, resting orders and loss counters. The bot needs it to finish merges and redeems after a restart.
- `<BOT_DATA_DIR>/live/decisions.jsonl`: one JSON line per decision; the terminal rebuilds its tables from it.
- `<BOT_DATA_DIR>/live/orders.jsonl`: each finished order's lifecycle.
- `<BOT_DATA_DIR>/live/markets.json`: token and condition ids, kept for redeeming windows Polymarket no longer lists.
- `<BOT_DATA_DIR>/<mode>/archive/<time>/`: history moved aside by Clear history or `--init`.
- `<BOT_DATA_DIR>/EMERGENCY_STOP`: while this file exists nothing new is placed.

The same layout exists under `sim/` for simulation, plus `account.json` for the paper wallet. Do not delete `state.json` while live positions are open.

## Ops Verification

### Account check

```bash
python -m maker_bot.live
```

### One-dollar venue test

```bash
python -m maker_bot.livetest --yes
```

### Bot status and logs

```bash
curl http://127.0.0.1:8765/api/state
tmux attach -t bot
```

### Emergency stop

```bash
touch data/runtime/EMERGENCY_STOP
rm data/runtime/EMERGENCY_STOP
```

### Tests

```bash
python -m pytest
```

## Commands

| Command | Purpose |
| :-- | :-- |
| `python -m maker_bot.terminal` | Bot plus browser terminal; simulation unless LIVE is configured |
| `python -m maker_bot.terminal --init` | Same, after archiving this mode's history |
| `python -m maker_bot.terminal --follow` | Read-only view of a bot running in another process |
| `python -m maker_bot.bot --arm-live` | The bot alone, headless, armed at start |
| `python -m maker_bot.live` | Account check: funder, owner, collateral, preflight |
| `python -m maker_bot.livetest --yes` | 1 pUSD live test of every venue path |
| `python -m maker_bot` | One simulated window against a synthetic book |
| `python -m maker_bot.dashboard` | Text-mode screen |
| `python -m maker_bot.simulate --hours 24 --init` | Headless simulation run |
| `python -m maker_bot.backtest --windows 48` | Replay against cached public prints |
| `python -m maker_bot.diagnostics --queue 250 --lag 2` | Markouts, regimes and PnL decomposition |
| `python -m maker_bot.audit baseline` | Frozen-dataset baseline; `compare --set key=value` tests a change |
| `python -m maker_bot.history --hours 24` | Performance report from the decision log |

## Configuration

Set these in the environment or in `maker_bot/.env` (gitignored). A variable already set in the process wins.

| Variable | Default | Meaning |
| :-- | :-- | :-- |
| `TRADING_MODE` | `SIMULATION` | `SIMULATION` or `LIVE` |
| `LIVE_TRADING_CONFIRM` | unset | Must be `YES` before any send |
| `TRADING_CAPITAL` | unset | USDC the bot trades with. Sets the split to a third of it less a 10% reserve (5-share lots), exposure cap to it, daily loss to 20%, drawdown stop to 25%, open markets to 3. `200` gives split 60, daily loss 40, drawdown 50. Explicit limits below win |
| `POLYMARKET_PRIVATE_KEY` | unset | Owner key of the deposit wallet |
| `POLYMARKET_FUNDER` | derived | Deposit wallet holding the collateral; derived from the key when unset |
| `POLYMARKET_SIGNATURE_TYPE` | `3` | Deposit-wallet (POLY_1271) signing |
| `POLYGON_RPC` | unset | Polygon RPC URLs, comma separated |
| `ALCHEMY_KEYS` | unset | Alchemy keys, comma separated; each becomes a failover endpoint |
| `POLYMARKET_BUILDER_*` | created | Relayer credentials; the first live start creates them and writes them to `.env` |
| `SPLIT_SIZE` | `750` | Complete sets minted per window, 1 USDC each. Minimum 5: the exchange refuses orders under 5 shares |
| `SPLIT_LEAD_SECONDS` | `293` | How early the next window is minted |
| `FLATTEN_DELAY_SECONDS` | `358` | Merge remaining pairs at this offset |
| `REDEEM_DELAY_SECONDS` | `366` | Redeem the unpaired winner |
| `QUOTE_MODE` | `fair` | `fair` prices at fair + edge; `touch` joins the touch (needs `ALLOW_TOUCH_QUOTING=YES` live) |
| `FAIR_EDGE` | `0.03` | Added to spot-implied fair |
| `MAX_LEAN_SHARES` | `5` | Withdraw a side this far ahead; `0` disables |
| `LEAN_SIZE_CLAMP` | on | Clamp a clip so one fill cannot pass the lean cap |
| `FILL_COOLDOWN_SECONDS` | `10` | Rest a side this long after it fills; `0` disables |
| `QUOTE_PAUSE_FINAL_SECONDS` | `60` | Pull both asks for the last N seconds; `0` disables |
| `MAX_POSITION` | `800` | Shares per outcome |
| `MAX_ORDER_SIZE` | `20` | Shares per order |
| `MAX_DAILY_LOSS` | `1000` | Halt new orders after this realised loss today |
| `IGNORE_DAILY_LOSS` | `0` | `1` keeps trading past `MAX_DAILY_LOSS`. `MAX_DRAWDOWN` still stops the bot. Read at start, so restart after changing it |
| `MAX_DRAWDOWN` | `0` | Total realised loss across days that stops the bot; `0` = off |
| `MAX_TOTAL_EXPOSURE` | `3000` | Gross exposure cap |
| `MAX_OPEN_MARKETS` | `8` | Markets open at once |
| `MAX_TICK_MS` | `2000` | Slow-loop guard; quotes are pulled after a slower tick |
| `STALE_DATA_TIMEOUT` | `5` | Seconds before a book is too old to quote |
| `ORDER_HEARTBEAT` | off | Exchange dead-man switch: cancels the key's orders if heartbeats stop for 10 s |
| `USER_FEED` | on | User websocket for fills; `0` polls only |
| `BOT_DATA_DIR` | `data/runtime` | Where state and logs are kept |
| `SIM_STARTING_BALANCE` | `5000` | Paper wallet start (set by `TRADING_CAPITAL`) |
| `SIM_QUEUE_AHEAD` | `200` | Shares assumed ahead of each simulated ask |
| `SIM_PLACE_LATENCY_MS` / `SIM_CANCEL_LATENCY_MS` | `250` / `150` | Simulated order and cancel latency |
| `SIM_CHAIN_LATENCY_SECONDS` | `4` | Simulated mint / merge / redeem confirmation time |

## Safety

- Four gates before a send: `TRADING_MODE=LIVE`, `LIVE_TRADING_CONFIRM=YES`, a private key, and arming (`ARM LIVE` in the terminal or `--arm-live`). The first three are re-checked on every send.
- Simulation and live are separate adapters with separate data folders; the loop refuses an adapter that does not match the mode.
- Every payload is validated (size, tick, price, side, post-only against the live bid) and a second working ask on one side is refused.
- Inventory is reconciled with on-chain balances every 30 s; two disagreeing reads halt that market.
- On restart, live cancels every open order on its markets and finishes any merge or redeem still owed.
- One instance per data folder, local order rate limits, and an orphan sweep after any failed send.
- Disarming, closing, or exiting cancels everything still resting.

## Code Index

- Strategy rules: [maker_bot/strategy.py](maker_bot/strategy.py)
- Engine and decision log: [maker_bot/portfolio.py](maker_bot/portfolio.py)
- One-second loop: [maker_bot/loop.py](maker_bot/loop.py)
- Risk limits: [maker_bot/risk.py](maker_bot/risk.py)
- Configuration and capital plan: [maker_bot/config.py](maker_bot/config.py)
- Live venue and signer: [maker_bot/liveadapter.py](maker_bot/liveadapter.py), [maker_bot/gateway.py](maker_bot/gateway.py)
- RPC failover and funder derivation: [maker_bot/chain.py](maker_bot/chain.py)
- Paper venue: [maker_bot/simadapter.py](maker_bot/simadapter.py), [maker_bot/ledger.py](maker_bot/ledger.py)
- Polymarket account feed: [maker_bot/polyaccount.py](maker_bot/polyaccount.py)
- Browser terminal: [maker_bot/terminal/](maker_bot/terminal/)
- Replay and audit: [maker_bot/backtest.py](maker_bot/backtest.py), [maker_bot/audit.py](maker_bot/audit.py)
- Chinese overview: [README_ZH.md](README_ZH.md)

## Version

- Branch: `trading-capital`
- Last Updated: `2026-12-17`
