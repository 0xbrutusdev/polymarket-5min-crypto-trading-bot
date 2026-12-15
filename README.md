# maker-bot: Polymarket market maker bot

<div align="center">

### A maker bot for Polymarket Bitcoin 5-minute Up/Down markets

[![Python](https://img.shields.io/badge/python-3.10+-3776AB.svg?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Mode](https://img.shields.io/badge/default-simulation-16a34a.svg?style=flat-square)](#quick-start)
[![Orders](https://img.shields.io/badge/orders-post--only-6e40c9.svg?style=flat-square)](#how-the-asks-are-priced)
[![Venue](https://img.shields.io/badge/venue-Polymarket-1f6feb.svg?style=flat-square)](https://polymarket.com)

**[Quick start](#quick-start) · [The window](#the-window) · [Pricing](#how-the-asks-are-priced) · [Engine](#engine) · [Safety](#safety) · [Run](#run) · [Configuration](#configuration)**

</div>


---

## Quick start

Python 3.10 or newer. Simulation is the default. This tree does not send an order unless live mode is armed on purpose.

<table>
<tr>
<td width="50%" valign="top">

### Run it on this machine

Quotes, fills, merge, and redeem stay local. The screen follows the live 5-minute clock.

```bash
pip install -r requirements.txt
python -m maker_bot.terminal
```

Opens the trading terminal at `http://127.0.0.1:8765/`. Ctrl+C stops it. `--init` clears this mode's decision log, state and simulated account first.

</td>
<td width="50%" valign="top">

### Check your wallet, send nothing

Authenticates and reads collateral. The order loop is a separate flag.

```bash
python -m maker_bot.live          # check only
python -m maker_bot.livetest --yes  # 1 pUSD test: split, post-only order + cancel, merge
python -m maker_bot.live --run    # signs, only with the three gates below
```

Live needs `TRADING_MODE=LIVE`, `LIVE_TRADING_CONFIRM=YES`, and `POLYMARKET_PRIVATE_KEY`.

</td>
</tr>
</table>

Optional overrides go in `maker_bot/.env`, which is gitignored. A variable already set in the process wins. The full list is in [Configuration](#configuration).

---

## The window

Each `btc-updown-5m` market lasts 300 seconds. Settlement compares the 60-second Chainlink TWAP at the close with the window's price to beat (the TWAP open). Up pays $1 if the close is at or above that open. Down pays $1 otherwise. One Up token plus one Down token is always worth $1, so the bot can mint both by splitting USDC and later merge a pair back into USDC.

The bot only makes. Every quote is a post-only sell. A price that would cross the bid is not sent.

The clock below is what showed up on the reference account's public tape (2,012 settled windows, Oct 5–12 2026), not a schedule that account published.

| # | Step | What happens | When |
|---|------|----------------|------|
| 1 | **Mint** | Split 750 USDC into 750 Up and 750 Down. A slug is split once. | 293 s before the open |
| 2 | **Quote** | Rest a maker ask on Up and a maker ask on Down. | open until close |
| 3 | **Stay paired** | Pull the ask on a side that has run more than 3 shares ahead, until the other side catches up. | while quoting |
| 4 | **Merge** | Merge every remaining pair back to USDC, before the oracle is in. 1,953 of 2,012 windows on the reference tape. | +358 s |
| 5 | **Redeem** | Redeem the unpaired winner. | +366 s |

A stale book, a missing spot price, or the emergency-stop file pulls quotes. The bot does not invent a price.

---

## How the asks are priced

Two pricers live in the strategy. The default is the spot one (`QUOTE_MODE=fair`).

| Mode | Edge in one line | Key spec |
|------|------------------|----------|
| **Spot fair** | Price the distance BTC has already travelled, then add an edge | fair + 0.03 · join the touch when fair is below it · post-only |
| **Touch** | Sell the book the way the reference account does | join both touches · off until `ALLOW_TOUCH_QUOTING=YES` |

<details>
<summary><b>How the two pricers actually work</b></summary>

<br/>

**Spot fair value.** P(Up) is the probability implied by BTC spot versus the window's price to beat, the time left, and realised volatility. The settlement TWAP still has to average the last 60 seconds, so a move with less than that left only partly counts. There is no directional view in the number: it is only the distance already travelled. Each ask is `fair + 0.03`, rounded up to the tick, and never through the touch. If fair is below the best ask, the quote joins the ask. If spot is older than 1.5 seconds, the bot rests nothing; the replay turns negative at 3 seconds of spot latency.

**Touch quoting.** With fair value off, or with `QUOTE_MODE=touch`, the Up ask joins the Up ask and the Down ask is the complement, one tick above the Down bid, so both orders stay post-only. The pair sums to `1 + spread`. The replay cannot price a touch quoter (it scored −12.4 USDC per window on 288 windows), so live refuses this mode until `ALLOW_TOUCH_QUOTING=YES`.

The Polymarket book is the execution venue. Binance BTCUSDT is the spot series the fair value is computed on, including its own 60-second TWAP as the price to beat, so a basis between venues is not baked into the quote. The screen's reference price is Polymarket's Chainlink TWAP, which is what the market resolves on.

Maker rebate on the account has been about 42 bps of sold notional. The screen and the replay show that as an estimate. The bot never sees the payment.

</details>

---

## Engine

Python, one strategy, one risk gate, one one-second loop. Simulation, replay, and live call the same engine. The venue is the only part that signs.

```
            strategy.py  execution.py  risk.py          shared, no I/O
                       \      |       /
  marketdata.py  --->  portfolio.py (Engine)  --->  events.py  --->  terminal/
  spotfeed.py           loop.py (run_loop)          (event bus)      (browser)
                              |
                      adapter.py (ExecutionAdapter)
                       /                    \
        simadapter.py                    liveadapter.py
        paper venue, ledger.py           gateway.py, the only signer
        TRADING_MODE=SIMULATION          TRADING_MODE=LIVE, armed
```

`bot.py` picks the adapter from `TRADING_MODE` and nothing else does. The loop refuses to run when the adapter and the mode disagree: a simulated adapter under `LIVE`, or anything that does not declare itself simulated under `SIMULATION`. The simulated adapter has no key and no client; it cannot sign.

| Module | Role |
|---|---|
| `maker_bot/strategy.py` | When to mint, quote, merge, and redeem. No I/O. |
| `maker_bot/execution.py` | Turns that into two post-only asks and a clip size. |
| `maker_bot/risk.py` | Independent limits. A failed check is not sent. |
| `maker_bot/portfolio.py` | Per-market state machine and the decision log. |
| `maker_bot/loop.py` | One-second loop: reconcile, sync fills, step, submit. |
| `maker_bot/adapter.py` | The execution interface both modes implement, the mode check, payload validation, duplicate guard, rate limiter, position reconciliation. |
| `maker_bot/simadapter.py` | Simulated venue: latency, queue, partial fills, cancels that race fills, fees, slippage, chain delay and failure. |
| `maker_bot/ledger.py` | The simulated account: USDC, tokens, fees, journal. |
| `maker_bot/liveadapter.py` | Live venue wrapper: validation, limits, collateral and on-chain balance checks, restart recovery. |
| `maker_bot/marketdata.py` | Polymarket market WebSocket: full book, trades, reconnect, REST fallback, gap backfill. |
| `maker_bot/events.py` | Event bus between the bot and the terminal. |
| `maker_bot/bot.py` | Wires feeds, engine and adapter; arming; operator controls; one-instance lock. |
| `maker_bot/terminal/` | Browser trading terminal: server, state reducer, page. |
| `maker_bot/history.py` | Performance report from the decision logs. |
| `maker_bot/gateway.py` | Polymarket CLOB, post-only orders, gasless split / merge / redeem. |
| `maker_bot/spotfeed.py` | Binance spot for fair value. |
| `maker_bot/spot.py` | Chainlink TWAP for the screen. |
| `maker_bot/dashboard.py` | Text-mode screen (the earlier UI, still works). |
| `maker_bot/fillmodel.py` | A resting ask fills when a taker print trades through it. Shared by the replay and the simulation. |
| `maker_bot/simulate.py` | Real Binance spot, real Polymarket taker prints, modelled queue. |
| `maker_bot/backtest.py` | Replay against cached public taker prints. |
| `maker_bot/diagnostics.py` | Markouts, regime breakdowns, PnL decomposition, bootstrap intervals. |
| `maker_bot/audit.py` | Frozen-dataset baseline and train/test evaluation of a change. |
| `maker_bot/reference.py` | The account's public tape, and a simulation compared with it. |
| `maker_bot/live.py` | Account check, and the only path that signs. |

Every decision is one JSON line in `data/runtime/sim/decisions.jsonl` or `data/runtime/live/decisions.jsonl`. The screen reads that file. It does not care which process wrote it.

---

## Safety

| | |
|---|---|
| **Simulation first** | `TRADING_MODE` defaults to `SIMULATION`. `python -m maker_bot` refuses to start when live is armed. |
| **Three gates** | A send needs `TRADING_MODE=LIVE`, `LIVE_TRADING_CONFIRM=YES`, and `POLYMARKET_PRIVATE_KEY`. They are re-checked on every send. |
| **Arming** | The terminal and `python -m maker_bot.bot` add a fourth step. A bot started in LIVE is DISARMED and sends nothing until `ARM LIVE` is typed in the terminal, or `--arm-live` is passed. Disarming cancels every resting order. |
| **Separate adapters** | Simulation and live are different classes with different files (`sim/`, `live/`). The loop refuses an adapter that does not match the mode. |
| **Order validation** | Size, tick, price range, post-only crossing, side and a client id are checked before a payload leaves. A replayed id or a second working ask on one side is refused. |
| **Reconciliation** | Every 30 s the engine's inventory is compared with the venue's (on-chain balances in live, with `POLYGON_RPC`). Two disagreeing reads halt that market with `POSITION_MISMATCH`. |
| **V2 markets** | btc-updown-5m shares are held in Polymarket's V2 position manager, not the legacy CTF contract, and that is where live balances are read. Resolution comes from gamma's closed flag, because the CTF contract never reports for these markets. |
| **Auto-redeem** | Polymarket pays the winning side by itself about 30 s after the close, before the merge (+358 s) and redeem (+366 s). Each of those reads the chain first and is skipped when the venue has already paid; closed windows are left out of the position check. |
| **Restart** | State is written atomically each tick. On start, live cancels every open order on its own markets, including ones the saved state does not know; simulation closes its resting orders and re-queues chain transactions. A corrupt state file refuses to start. |
| **One instance** | A file lock per data directory. A second bot on the same files exits. |
| **Rate limits** | New orders are throttled locally and held back after a venue 429. Cancels are never throttled. |
| **Slow loop** | A tick slower than `MAX_TICK_MS` means the resting asks were priced off old spot. They are pulled and stay off until the loop keeps up again. Replay prices a 2 s reaction at -0.45 per window and 3 s at -0.90. |
| **Orphan sweep** | If a send fails or times out, the exchange may still have accepted the order. Live lists open orders on our markets shortly after any failed send and every two minutes, and cancels any the engine does not know. |
| **Shutdown cancel** | Closing the live adapter cancels everything still resting on our markets. |
| **Dead-man switch** | Optional, `ORDER_HEARTBEAT=1`. The exchange cancels all open orders of the API key if the bot stops sending heartbeats for 10 s, which covers a crash or lost connection. It applies to every order of that key, including ones placed elsewhere, and cannot be switched off once started until the orders are gone. |
| **Legacy runner** | `python -m maker_bot.live --run` goes through the same guarded live adapter, instance lock and restart recovery as the terminal. |
| **Post-only** | A sell at or under its own bid is not sent. |
| **Emergency stop** | Creating `data/runtime/EMERGENCY_STOP` refuses new orders and halts the market. Delete the file to clear it. |
| **Cancel on exit** | The live loop cancels every order it still believes is resting. |
| **Preflight** | `--run` refuses touch quoting without `ALLOW_TOUCH_QUOTING=YES`, and refuses a wallet that cannot pay for a split when nothing is left to unwind. |

**Recommendations:**

| Stage | Action |
|---|---|
| First session | `python -m maker_bot.dashboard` in simulation. Read the health pane: prints are real, queue position is modelled. |
| Before any send | `python -m maker_bot.live` with no flags. Confirm collateral, funder, and signature type. Then `python -m maker_bot.livetest --yes` once per new account. |
| First live window | Keep `SPLIT_SIZE` at a size you can lose. Watch the emergency-stop file path. |
| Ongoing | A change to pricing ships only after `audit` or `simcompare` passes. Defaults stay until then. |

Signature type `3` is the deposit-wallet (POLY_1271) path: the key is the owner EOA, collateral sits in the funder (the deposit wallet), and the funder is the maker. Leave `POLYMARKET_FUNDER` unset and it is derived from the key. Splits, merges, and redeems go through Polymarket's gasless relayer and need `POLYMARKET_BUILDER_API_KEY`, `POLYMARKET_BUILDER_SECRET`, and `POLYMARKET_BUILDER_PASSPHRASE`; the first live start creates them and writes them to `maker_bot/.env`. Each live start also grants any missing exchange approval (gasless), and refuses to start if it cannot.

---

## Run

### One simulated window

Prints the mint, quotes, merge, and redeem against a synthetic book. Refuses to start if `TRADING_MODE=LIVE`.

```bash
python -m maker_bot
```

### Trading terminal

```bash
python -m maker_bot.terminal                  # bot + terminal, simulation unless LIVE is configured
python -m maker_bot.terminal --follow         # read-only view of a bot running elsewhere
python -m maker_bot.bot --hours 24            # the bot alone, headless
python -m maker_bot.history --hours 24        # performance from the decision log
```

One page, updated twice a second from the bot's own events: mode badge, bot status and connection health, the window clock, BTC against the price to beat, the Up price with fair value and our quotes and fills, both order books with our orders marked, the trade tape, positions, risk limit usage, session PnL, and tabs for open orders, order history, fills, settled windows, performance, logs, strategy and risk settings, and health. Pause, cancel all, clear history, and the emergency stop are in the header. Clear history (type `CLEAR` to confirm) empties the terminal and restarts PnL and the loss counters from zero; the log, state and order files are moved to `data/runtime/<mode>/archive/<time>/`, not deleted, and the wallet is not touched. In LIVE it is refused while armed; in simulation the paper account restarts with its starting balance. `--init` does the same at start.

Simulation runs on real data: the Polymarket market WebSocket for the book and trades, Binance for spot. Orders go to the simulated venue only. It models:

| | |
|---|---|
| Latency | `SIM_PLACE_LATENCY_MS` and `SIM_CANCEL_LATENCY_MS`, jittered. An order cannot fill before it is resting, and can fill after its cancel was sent but before it lands. |
| Queue | `SIM_QUEUE_AHEAD` shares trade first at our price (`SIM_QUEUE_MODE=book` uses the size displayed at that level instead). |
| Fills | Only a real taker print through our price fills us, for at most what is left of the print after the queue. Partial fills stay open. |
| Fees and slippage | `SIM_MAKER_FEE_BPS`, `SIM_TAKER_FEE_BPS`. A marketable sell walks the real bid ladder. |
| Chain | Mint, merge and redeem confirm after `SIM_CHAIN_LATENCY_SECONDS` and can be made to fail with `SIM_CHAIN_FAIL_RATE`. |
| Account | Virtual USDC and tokens in `data/runtime/sim/account.json`; every order's lifecycle in `orders.jsonl`. A mint the balance cannot pay for is refused. |

The model is still a model: our orders are not on the real book, so they move nobody, and queue position is assumed. Read the PnL as a measurement of that model.

Settings marked editable in the terminal change the running bot until restart. In LIVE only risk limits can be changed, and only downward.

The terminal binds to `127.0.0.1`. Actions need a token that is handed out with the page, and requests from another origin or Host are refused. In LIVE it will not bind anywhere else; use an SSH tunnel.

### Text screen

Follows the current 5-minute window on the wall clock. In simulation the engine quotes off the same Binance spot feed live uses, against the live window's real CLOB top of book polled once a second. A resting ask fills only when a real taker print trades through it after `SIM_QUEUE_AHEAD` shares (default 200, the queue that reproduces the reference account's volume) at the same price. The public print tape is indexed 15 s to minutes late, so a print may fill an ask the engine has since replaced; the health line counts those. Nothing is sent.

```bash
python -m maker_bot.dashboard
python -m maker_bot.dashboard --follow    # watch a loop that is already running
```

`--once` prints a single frame. `--pace` slows the catch-up replay (seconds per replayed second).

What the simulation measures is on its health pane: prints, prices, sizes, and the top of book are real; queue position is modelled. Logs from before Oct 15 2026 filled a synthetic 5 shares every 20 s and do not measure the strategy (`docs/audit-2026-10.md`). The feed fixes after that are in `docs/reference-gap-2026-10.md`.

In live mode an interactive dashboard starts the order loop in the same process.

### Headless, several variants at once

Each run has its own `BOT_DATA_DIR`. Touching `<BOT_DATA_DIR>/STOP` ends it.

```powershell
$env:TRADING_MODE="SIMULATION"; $env:BOT_DATA_DIR="data/backtest/ab-touch"; $env:QUOTE_MODE="touch"
python -m maker_bot.simulate --hours 24 --init
.\scripts\ab-sim.ps1 -Hours 24     # five variants; -Stop ends them
```

### Replay

The same engine, with a book rebuilt from public taker prints. A resting ask fills only when a print trades through it, after a configurable queue. Nothing is signed. Prints are cached under `data/backtest/`.

```bash
python -m maker_bot.backtest --windows 48 --queue 0,250,500,1000
```

Queue position, the reconstructed touch, and the assumption that our own asks do not move anyone else are stated in the output. Treat the PnL as a measurement of that model. `--fills path` writes one row per modelled fill with its markouts.

### Diagnostics and audit

```bash
python -m maker_bot.diagnostics --queue 250 --lag 2
python -m maker_bot.diagnostics --queue 100 --touch-only --lag 2
python -m maker_bot.audit baseline
python -m maker_bot.audit experiments --hypothesis gap
python -m maker_bot.audit compare --set fair_gap_withhold_ticks=1
python -m maker_bot.audit calibrate
```

The first `audit` run freezes the window list in `data/backtest/audit-dataset.json`; later tables use those same windows. A change is adopted only if it passes the rule in `maker_bot/audit.py` on the test set under both conservative fill models. The objective is cash plus `--rebate-bps` (default `MAKER_REBATE_BPS`), with the rebate reported separately, and every table ends with the reference account's own row. The Oct 2026 results are in `docs/audit-2026-10.md`.

### Tests

```bash
python -m pytest
```

---

## Configuration

Defaults are the policy above. Set any of these in the environment or in `maker_bot/.env`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `TRADING_MODE` | `SIMULATION` | `SIMULATION` or `LIVE` |
| `LIVE_TRADING_CONFIRM` | unset | Must be `YES` before any send |
| `TRADING_CAPITAL` | unset | USDC the bot trades with, in both modes. Sets `SIM_STARTING_BALANCE` to it, `SPLIT_SIZE` to a third of it less a 10% reserve (in 5-share lots), `MAX_TOTAL_EXPOSURE` to it, `MAX_POSITION` to the split, `MAX_DAILY_LOSS` to 20% of it, `MAX_DRAWDOWN` to 25% of it and `MAX_OPEN_MARKETS` to 3. Any of those set explicitly wins. `200` gives split 60, daily loss 40, drawdown stop 50. Each mint is then sized from the capital plus the PnL realised so far, so it shrinks after losses and never exceeds `SPLIT_SIZE`. In LIVE the start is refused if the wallet holds less. After a deposit or withdrawal, set it to what the wallet holds |
| `SPLIT_SIZE` | `750` | Complete sets minted per window |
| `SPLIT_LEAD_SECONDS` | `293` | How early the next window is minted |
| `MIN_SPLIT_LEAD_SECONDS` | `90` | Late-start floor; after this, skip the window |
| `FLATTEN_DELAY_SECONDS` | `358` | Merge remaining pairs at this offset |
| `REDEEM_DELAY_SECONDS` | `366` | Redeem the unpaired winner |
| `FAIR_EDGE` | `0.03` | Added to spot-implied fair. `0` quotes the touch |
| `FAIR_UNDERCUT` | off | Allow the fair ask to step inside the touch |
| `ALLOW_TOUCH_QUOTING` | unset | `YES` lets `--run` start with `QUOTE_MODE=touch` or `FAIR_EDGE=0` |
| `QUOTE_MODE` | `fair` | `fair` prices at fair + edge; `touch` joins the Polymarket touch |
| `FAIR_GUARD_TICKS` | `0` | Touch mode: withhold an ask this many ticks or more under its spot fair. `0` disables |
| `LEAN_SIZE_CLAMP` | on | Clamp each clip so a fill cannot take the lean past `MAX_LEAN_SHARES` (needs the cap at 5 or more). Replay of 288 windows, Dec 12-13: same mean, half the spread of results, worst window -7.5 instead of -13.8 |
| `REBALANCE_AT_TOUCH` | off | While one side is ahead, the lagging side joins its touch |
| `STICKY_CLIP` | off | Keep an ask's clip size when it is replaced |
| `UNDERDOG_MIN_PRICE` | `0` | Do not sell an outcome below this price. `0` disables |
| `JUMP_PAUSE_SECONDS` | `0` | On a jump over 0.50, pull quotes this long and resume. `0` halts the window |
| `MAX_JUMPS_PER_WINDOW` | `3` | With the pause on, halt the window on this many jumps |
| `SPOT_LAG_SECONDS` | `1` | Spot age assumed by the replay |
| `FAIR_VOL_ANNUAL` | `0.45` | Vol used when realised vol cannot be measured |
| `MAX_LEAN_SHARES` | `5` | Pull an ask once that side is this far ahead. `0` disables. A value under 5 without `LEAN_SIZE_CLAMP` set runs unclamped |
| `MAX_TICK_MS` | `2000` | Slow-loop guard: after a tick longer than this, quotes are pulled until three ticks in a row are fast. `0` disables |
| `ASK_OFFSET_TICKS` | `0` | Ticks behind the touch. `0` joins the ask |
| `IMPROVE_SPREAD_TICKS` | `0` | Step inside a wide spread. `0` disables |
| `REQUOTE_THRESHOLD_TICKS` | `0` | Minimum move away from the ask before a replace. A move up always replaces at once |
| `REQUOTE_MIN_SECONDS` | `0` | Minimum resting age before a replace, for moves away from the ask |
| `MAKER_REBATE_BPS` | `42` | Rebate estimate on the screen and in the replay |
| `FAIR_GAP_WITHHOLD_TICKS` | `0` | Withhold an ask this many ticks or more above its touch. `0` disables |
| `QUOTE_PAUSE_FINAL_SECONDS` | `60` | Pull both asks for the last N seconds. Shares sold in the last minute settled at a loss in the replay. `0` disables |
| `FAIR_EDGE_VOL_MULT` | `0` | Edge at least this multiple of sigma·sqrt(seconds left). `0` disables |
| `FILL_COOLDOWN_SECONDS` | `10` | Withhold a side for N seconds after it fills, so one move cannot take several clips before the pair cap has seen the first. `0` disables |
| `SPOT_STALE_GRACE_SECONDS` | `2` | Keep resting asks this long through a spot outage. `0` pulls on the first stale tick |
| `SIM_QUEUE_AHEAD` | `200` | Simulation only: shares assumed ahead of each ask (replay tables use 250 and 100) |
| `SIM_QUEUE_MODE` | `fixed` | `fixed` uses `SIM_QUEUE_AHEAD`; `book` uses the size displayed at the price when the order arrives |
| `SIM_STARTING_BALANCE` | `5000` | Virtual USDC a new simulated account starts with |
| `SIM_PLACE_LATENCY_MS` | `250` | Time for an order to reach the simulated venue |
| `SIM_CANCEL_LATENCY_MS` | `150` | Time for a cancel to land; fills in between are booked |
| `SIM_LATENCY_JITTER` | `0.5` | Each latency is drawn within this fraction of its base |
| `SIM_CHAIN_LATENCY_SECONDS` | `4` | Confirmation time of a simulated mint, merge or redeem |
| `SIM_MAKER_FEE_BPS` / `SIM_TAKER_FEE_BPS` | `0` | Fees charged to the simulated account |
| `SIM_REJECT_RATE` / `SIM_CHAIN_FAIL_RATE` | `0` | Failure injection: share of orders rejected, share of chain transactions failed |
| `SIM_SEED` | `30` | Seed for the simulated venue's randomness |
| `MAX_POSITION` | `800` | Shares per outcome |
| `MAX_ORDER_SIZE` | `20` | Shares per order |
| `MAX_DAILY_LOSS` | `1000` | Halt new orders after this realised loss |
| `MAX_DRAWDOWN` | `0` | Total realised loss, across days, after which nothing is minted or quoted. Does not reset at midnight; `--init` or a changed `TRADING_CAPITAL` clears it. `0` = off |
| `MAX_TOTAL_EXPOSURE` | `3000` | Gross exposure cap |
| `MAX_OPEN_MARKETS` | `8` | Markets that may be open at once |
| `MAX_ORDER_RATE` | `40` | Orders per 10 seconds |
| `STALE_DATA_TIMEOUT` | `5` | Seconds before a book is too old to quote |
| `BOT_DATA_DIR` | `data/runtime` | Decision log and state live under `sim/` or `live/` |
| `POLYGON_RPC` | | Polygon RPC URLs, comma separated, required for the account check and CTF reads |
| `ALCHEMY_KEYS` | | Alchemy keys, comma separated; each becomes a Polygon endpoint after those in `POLYGON_RPC`. Calls move to the next endpoint when one is rate limited or down |
| `POLYMARKET_FUNDER` | derived | Deposit wallet holding the collateral. Unset: derived from `POLYMARKET_PRIVATE_KEY` |
| `USER_FEED` | on | User websocket for fills. Set `0` to poll only |

Risk limits are not part of the measured policy. They sit outside it so a bug cannot scale the strategy without a human change.

---

## Disclaimer

> Trading prediction markets uses real funds once live mode is armed. This software is an independent reconstruction of a public account's visible behavior. It is not that account, not affiliated with it, and not financial advice. It carries no warranty. Test in simulation before arming live. The reference tape and any replay are not a forecast. You are responsible for the keys, the size, and the loss.

