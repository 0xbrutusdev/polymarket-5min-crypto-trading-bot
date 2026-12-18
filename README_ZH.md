# Polymarket 5 分钟 BTC 做市机器人

面向 Polymarket 比特币 5 分钟涨跌（Up/Down）市场的只挂单（post-only）做市机器人，附带模拟交易所、历史回放工具和浏览器交易终端。

交易终端：`http://127.0.0.1:8765/`（本机访问；服务器上请通过 SSH 隧道访问）

English: [README.md](README.md)

## 当前产品状态（2026-12-17）

- 模拟盘已上线：使用 Polymarket 真实盘口和成交、Binance 真实现货价格，排队、延迟、部分成交和链上确认均为模型模拟，不发送任何订单。
- 实盘已上线：支持存款钱包账户（签名类型 3），通过 Polymarket 中继器免 Gas 执行拆分 / 合并 / 赎回，读取 V2 持仓；Polymarket 自动赎回不会再导致窗口停止。
- 资金控制已上线：一个 `TRADING_CAPITAL` 参数同时决定拆分规模、敞口上限、每日亏损上限和总回撤止损，模拟盘与实盘通用。
- 账户配置已上线：资金钱包地址由私钥自动推导，Polygon RPC 可在多个 Alchemy Key 之间自动切换，启动时自动补齐缺失的交易授权。
- 终端已上线：仿 Polymarket 的资产卡片与盈亏卡片（1D / 1W / 1M / ALL，数据来自 Polymarket 公开 Data API），以及盘口、持仓、风控、日志和「清空历史」功能。
- 策略优势尚未证实：回放中默认参数接近盈亏平衡，最新风控带来的改善幅度很小。请把实盘结果当作测试，而不是收益预期。

## 风险与使用边界（重要）

- 一旦实盘被启用（ARM），将使用真实资金。默认是模拟盘，通过四道关卡之前不会签名任何订单。
- 本软件是对某个公开账户可见行为的复现，并非该账户本身，与其无任何关联，也不构成投资建议，不提供任何担保。
- 私钥、仓位规模和亏损由你自行负责。启用实盘前请先在模拟盘中测试。

## 核心能力

- 在每个窗口开盘前约 293 秒铸造完整份额（1 USDC 换 1 Up + 1 Down），两边都可以直接卖出，无需买入。
- 两边各挂一张只挂单卖单，价格为现货推算的公允价加上价差（`FAIR_EDGE`，默认 0.03），且永不穿过买一价。
- 保持两边平衡：某一边多卖超过 `MAX_LEAN_SHARES` 后暂停该边挂单，直到另一边追上；某一边刚成交后休息 `FILL_COOLDOWN_SECONDS` 秒。
- 窗口最后 `QUOTE_PAUSE_FINAL_SECONDS` 秒撤掉两边挂单，+358 秒合并剩余成对份额，+366 秒赎回未配对的胜方份额。
- 遇到数据过期、循环过慢、持仓不一致、触及每日亏损上限或总回撤止损、或紧急停止文件存在时自动停止。
- 用同一引擎在缓存的公开成交数据上回放，提供成交后收益（markout）、行情分段分析，以及冻结数据集上的训练 / 测试对比。

## 参考架构

```mermaid
flowchart LR
  MD["Polymarket 行情 WebSocket（盘口、成交）"] --> ENG["引擎（portfolio.py + loop.py）"]
  SP["Binance 现货行情"] --> ENG
  STRAT["strategy.py / execution.py / risk.py"] --> ENG
  ENG --> AD{"TRADING_MODE"}
  AD -->|SIMULATION| SIM["simadapter.py + ledger.py（模拟交易所）"]
  AD -->|LIVE，已启用| LIVE["liveadapter.py + gateway.py（唯一签名者）"]
  LIVE --> CLOB["Polymarket CLOB（只挂单订单）"]
  LIVE --> REL["Polymarket 中继器（拆分 / 合并 / 赎回）"]
  LIVE --> RPC["Polygon RPC（余额、结算结果）"]
  ENG --> BUS["events.py（事件总线）"] --> TERM["terminal/（浏览器，127.0.0.1:8765）"]
  PM["Polymarket Data API（资产、盈亏）"] --> TERM
```

## 快速启动

### 模拟盘（本机）

```bash
pip install -r requirements.txt
python -m maker_bot.terminal
```

### 实盘（服务器）

```env
TRADING_MODE=LIVE
LIVE_TRADING_CONFIRM=YES
TRADING_CAPITAL=200
POLYMARKET_PRIVATE_KEY=0x...
ALCHEMY_KEYS=key1,key2,key3
```

```bash
chmod 600 maker_bot/.env
python -m maker_bot.live                     # 账户检查，不发送任何订单
python -m maker_bot.livetest --yes           # 1 pUSD 测试：拆分、挂单并撤单、合并
python -m maker_bot.terminal --no-browser    # 启动时为未启用状态；在终端输入 ARM LIVE 启用
```

### 通过 SSH 访问终端

```bash
ssh -i key.pem -N -L 8765:127.0.0.1:8765 ubuntu@你的服务器IP
```

## 近期更新

- `TRADING_CAPITAL` 统一控制两种模式；每次铸造会随亏损缩小，且不会超过计划的拆分规模。若钱包余额低于该值，机器人仍会启动，并按钱包实际余额计算规模；亏损上限仍以 `TRADING_CAPITAL` 为准。
- 默认开启成交冷却（10 秒）和最后一分钟停止挂单；回放显示，这减少了一次行情波动中连续被吃多单造成的单边亏损。
- 实盘从 Polymarket 持仓管理合约读取 V2 持仓，从 gamma 读取结算结果，因为旧版 CTF 合约不会为这类市场报告结果。
- 链上检测 Polymarket 自动赎回：已被自动赎回的合并或赎回记为完成，不再导致窗口停止。
- 中继器返回「wallet busy」时最多重试 3 分钟，不再以 `SPLIT_FAILED` 停止窗口。
- 发送前用实时 WebSocket 买一价检查只挂单卖单；被买一价追上的挂单记为普通信息，不再显示为错误。
- 终端按 polymarket.com 的方式显示钱包：资产、可用余额、手续费前后的盈亏。

## 运行数据目录（VPS 推荐）

```env
BOT_DATA_DIR=/var/lib/maker-bot
```

- `<BOT_DATA_DIR>/live/state.json`：未结束的窗口、持仓、挂单和亏损计数。重启后机器人依靠它完成未完成的合并与赎回。
- `<BOT_DATA_DIR>/live/decisions.jsonl`：每个决策一行 JSON，终端启动时据此重建各个表格。
- `<BOT_DATA_DIR>/live/orders.jsonl`：每笔已结束订单的完整生命周期。
- `<BOT_DATA_DIR>/live/markets.json`：代币与条件 ID 缓存，用于赎回 Polymarket 已不再列出的窗口。
- `<BOT_DATA_DIR>/<mode>/archive/<时间>/`：「清空历史」或 `--init` 移走的历史文件。
- `<BOT_DATA_DIR>/EMERGENCY_STOP`：该文件存在时不会下任何新单。

模拟盘在 `sim/` 下有相同结构，另有模拟钱包 `account.json`。实盘有持仓时请勿删除 `state.json`。

## 运维验收

### 账户检查

```bash
python -m maker_bot.live
```

### 1 美元交易通道测试

```bash
python -m maker_bot.livetest --yes
```

### 运行状态与日志

```bash
curl http://127.0.0.1:8765/api/state
tmux attach -t bot
```

### 紧急停止

```bash
touch data/runtime/EMERGENCY_STOP
rm data/runtime/EMERGENCY_STOP
```

### 测试

```bash
python -m pytest
```

## 命令

| 命令 | 用途 |
| :-- | :-- |
| `python -m maker_bot.terminal` | 机器人加浏览器终端；未配置 LIVE 时为模拟盘 |
| `python -m maker_bot.terminal --init` | 同上，先归档当前模式的历史 |
| `python -m maker_bot.terminal --follow` | 只读查看另一个进程中运行的机器人 |
| `python -m maker_bot.bot --arm-live` | 无界面运行机器人，启动即启用实盘 |
| `python -m maker_bot.live` | 账户检查：资金钱包、所有者、抵押品、启动前检查 |
| `python -m maker_bot.livetest --yes` | 1 pUSD 实盘测试所有交易通道 |
| `python -m maker_bot` | 在合成盘口上模拟一个窗口 |
| `python -m maker_bot.dashboard` | 文本界面 |
| `python -m maker_bot.simulate --hours 24 --init` | 无界面模拟运行 |
| `python -m maker_bot.backtest --windows 48` | 基于缓存公开成交的回放 |
| `python -m maker_bot.diagnostics --queue 250 --lag 2` | 成交后收益、行情分段与盈亏分解 |
| `python -m maker_bot.audit baseline` | 冻结数据集基线；`compare --set key=value` 测试参数改动 |
| `python -m maker_bot.history --hours 24` | 基于决策日志的绩效报告 |

## 配置

可在环境变量或 `maker_bot/.env`（已被 git 忽略）中设置。进程中已存在的环境变量优先。

| 变量 | 默认值 | 含义 |
| :-- | :-- | :-- |
| `TRADING_MODE` | `SIMULATION` | `SIMULATION` 或 `LIVE` |
| `LIVE_TRADING_CONFIRM` | 未设置 | 必须为 `YES` 才会发送订单 |
| `TRADING_CAPITAL` | 未设置 | 机器人使用的 USDC。拆分规模为其三分之一再扣 10% 预留（按 5 份取整），敞口上限等于该值，每日亏损上限为 20%，总回撤止损为 25%，同时开放市场数为 3。`200` 对应拆分 60、每日亏损 40、回撤 50。下方显式设置的限额优先 |
| `POLYMARKET_PRIVATE_KEY` | 未设置 | 存款钱包的所有者私钥 |
| `POLYMARKET_FUNDER` | 自动推导 | 存放抵押品的存款钱包；未设置时由私钥推导 |
| `POLYMARKET_SIGNATURE_TYPE` | `3` | 存款钱包（POLY_1271）签名 |
| `POLYGON_RPC` | 未设置 | Polygon RPC 地址，逗号分隔 |
| `ALCHEMY_KEYS` | 未设置 | Alchemy Key，逗号分隔；每个都作为备用节点 |
| `POLYMARKET_BUILDER_*` | 自动创建 | 中继器凭证；首次实盘启动时创建并写入 `.env` |
| `SPLIT_SIZE` | `750` | 每个窗口铸造的完整份额数，每份 1 USDC。最小为 5：交易所拒绝少于 5 份的订单 |
| `SPLIT_LEAD_SECONDS` | `293` | 提前多少秒铸造下一个窗口 |
| `FLATTEN_DELAY_SECONDS` | `358` | 在此时间点合并剩余成对份额 |
| `REDEEM_DELAY_SECONDS` | `366` | 赎回未配对的胜方份额 |
| `QUOTE_MODE` | `fair` | `fair` 按公允价加价差挂单；`touch` 跟随盘口最优价（实盘需 `ALLOW_TOUCH_QUOTING=YES`） |
| `FAIR_EDGE` | `0.03` | 在现货推算公允价上加的价差 |
| `MAX_LEAN_SHARES` | `5` | 某一边领先这么多份时暂停该边；`0` 关闭 |
| `LEAN_SIZE_CLAMP` | 开启 | 限制单笔挂单数量，防止一次成交超过偏斜上限 |
| `FILL_COOLDOWN_SECONDS` | `10` | 某一边成交后休息的秒数；`0` 关闭 |
| `QUOTE_PAUSE_FINAL_SECONDS` | `60` | 最后 N 秒撤掉两边挂单；`0` 关闭 |
| `MAX_POSITION` | `800` | 每个结果的最大份额 |
| `MAX_ORDER_SIZE` | `20` | 每笔订单最大份额 |
| `MAX_DAILY_LOSS` | `1000` | 当日已实现亏损达到此值后停止下新单 |
| `IGNORE_DAILY_LOSS` | `0` | 设为 `1` 时，超过 `MAX_DAILY_LOSS` 后仍继续交易；`MAX_DRAWDOWN` 仍会停止机器人。仅在启动时读取，修改后需重启 |
| `MAX_DRAWDOWN` | `0` | 跨日累计已实现亏损达到此值后停止机器人；`0` 为关闭 |
| `MAX_TOTAL_EXPOSURE` | `3000` | 总敞口上限 |
| `MAX_OPEN_MARKETS` | `8` | 同时开放的市场数 |
| `MAX_TICK_MS` | `2000` | 慢循环保护；某次循环超时后撤掉挂单 |
| `STALE_DATA_TIMEOUT` | `5` | 盘口超过多少秒视为过期 |
| `ORDER_HEARTBEAT` | 关闭 | 交易所失联保护：心跳中断 10 秒后撤掉该 Key 的所有订单 |
| `USER_FEED` | 开启 | 用户 WebSocket 推送成交；`0` 只轮询 |
| `BOT_DATA_DIR` | `data/runtime` | 状态与日志存放目录 |
| `SIM_STARTING_BALANCE` | `5000` | 模拟钱包初始余额（由 `TRADING_CAPITAL` 设置） |
| `SIM_QUEUE_AHEAD` | `200` | 假设每张模拟挂单前面排队的份额 |
| `SIM_PLACE_LATENCY_MS` / `SIM_CANCEL_LATENCY_MS` | `250` / `150` | 模拟下单与撤单延迟 |
| `SIM_CHAIN_LATENCY_SECONDS` | `4` | 模拟铸造 / 合并 / 赎回的确认时间 |

## 安全机制

- 发送订单前需通过四道关卡：`TRADING_MODE=LIVE`、`LIVE_TRADING_CONFIRM=YES`、私钥，以及启用（在终端输入 `ARM LIVE` 或使用 `--arm-live`）。前三项在每次发送时都会重新检查。
- 模拟盘与实盘使用不同的适配器和数据目录；适配器与模式不符时循环拒绝运行。
- 每个订单都会被校验（数量、最小价格单位、价格、方向、相对实时买一价的只挂单检查），同一边的第二张挂单会被拒绝。
- 每 30 秒与链上余额核对持仓；连续两次不一致则停止该市场。
- 实盘重启时撤销其市场上的所有挂单，并完成尚未完成的合并或赎回。
- 每个数据目录只允许一个实例运行，本地限制下单频率，发送失败后清理孤儿订单。
- 停用、关闭或退出时撤销所有剩余挂单。

## 文档索引

- 策略规则：[maker_bot/strategy.py](maker_bot/strategy.py)
- 引擎与决策日志：[maker_bot/portfolio.py](maker_bot/portfolio.py)
- 每秒循环：[maker_bot/loop.py](maker_bot/loop.py)
- 风控限额：[maker_bot/risk.py](maker_bot/risk.py)
- 配置与资金计划：[maker_bot/config.py](maker_bot/config.py)
- 实盘交易与签名：[maker_bot/liveadapter.py](maker_bot/liveadapter.py)、[maker_bot/gateway.py](maker_bot/gateway.py)
- RPC 切换与资金钱包推导：[maker_bot/chain.py](maker_bot/chain.py)
- 模拟交易所：[maker_bot/simadapter.py](maker_bot/simadapter.py)、[maker_bot/ledger.py](maker_bot/ledger.py)
- Polymarket 账户数据：[maker_bot/polyaccount.py](maker_bot/polyaccount.py)
- 浏览器终端：[maker_bot/terminal/](maker_bot/terminal/)
- 回放与审计：[maker_bot/backtest.py](maker_bot/backtest.py)、[maker_bot/audit.py](maker_bot/audit.py)
- 英文总览：[README.md](README.md)

## 当前版本

- 分支：`trading-capital`
- 文档最后更新：`2026-12-17`
