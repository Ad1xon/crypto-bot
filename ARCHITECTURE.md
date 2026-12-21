# Architecture — Crypto-Quant

A modular, asynchronous algorithmic trading system targeting **Hyperliquid L1
perpetual futures** (BTC, ETH, SOL). Signal generation is driven by
microstructure analysis (Smart Money Concepts) combined with options market
data (Gamma Exposure from Deribit), macro event filtering, and NLP sentiment
scoring.

---

## High-Level Data Flow

```mermaid
flowchart TD
    subgraph Data Ingestion
        HL[Hyperliquid WebSocket] -->|L2Book 20-level, Trades| Streamer(HyperliquidStreamer)
        Streamer -->|BBO, CVD, OFI| Logger(TickLogger)
        Logger -->|Parquet| Storage[(Local Storage)]
        Deribit[Deribit REST] -->|GEX snapshot| GEXFile[(data/live_gex.json)]
    end

    subgraph Signal Pipeline
        Streamer -->|tick| Engine(LiveSignalEngine)
        Engine -->|CVD + OFI| Detector(MicrostructureDetector)
        Engine -->|price, VWAP| Confluence(SuperConfluenceFilter)
        GEXFile -->|strike map| GEX(GexRiskManager)
        GEX --> Confluence
        Macro(MacroCalendarFilter) -->|blackout gate| Engine
        Sentiment(CryptoSentimentAnalyzer) -->|net_score| Sizer(PositionSizer)
        Confluence -->|verdict| Engine
    end

    subgraph Execution & Risk Guards
        Engine -->|valid signal| Broker(CCXTBroker / PaperTrader)
        Broker -->|signed order| HL_Exec[Hyperliquid Exchange]
        Broker -.->|alert| Discord(Discord Webhook)
        Broker --> SigLog(SignalLogger)
        Broker --> State[(data/live_state.json)]
        Broker -.->|circuit breaker / SL| KillSwitch[Emergency Kill-Switch]
    end

    subgraph Visualizer
        Streamer -.->|book updates| CLI(Rich CLIDashboard)
        Macro -.->|macro status| CLI
        Sentiment -.->|FinBERT score| CLI
    end

    classDef main fill:#1e1e2e,stroke:#89b4fa,stroke-width:2px,color:#cdd6f4;
    classDef storage fill:#313244,stroke:#a6e3a1,stroke-width:2px,color:#cdd6f4;
    classDef ext fill:#11111b,stroke:#f38ba8,stroke-width:2px,color:#cdd6f4;

    class Streamer,Engine,Detector,Confluence,GEX,Broker,Logger,CLI,Sizer,Macro,Sentiment,SigLog main;
    class Storage,GEXFile,State storage;
    class HL,HL_Exec,Discord,Deribit,KillSwitch ext;
```

---

## Module Reference

### `config/settings.py`

Single source of configuration truth. All config objects are **frozen
dataclasses** loaded once at process start from the `.env` file.

`AppConfig` composes:
- `HyperliquidWSConfig` — WebSocket URL (testnet/mainnet) and symbol
- `ReconnectPolicy` — exponential back-off parameters
- `TickLoggerConfig` — Parquet flush tuning
- `DeribitConfig` — REST base URL
- `AlertingConfig` — Discord webhook URL
- `BrokerConfig` — credentials (constructed lazily via `build_broker()` so
  paper-trading processes never require live API keys)

**Decision**: Lazy `BrokerConfig` construction means a missing API key raises a
`RuntimeError` at the point of first use, not at import time, allowing
paper-trading and backtesting without credentials.

---

### `data_ingestion/`

**`HyperliquidStreamer`** — a single persistent WebSocket connection to
Hyperliquid. Subscribes to two channels:

- `l2Book` — full 20-level depth snapshot on every update
- `trades` — individual trade events for CVD calculation

It dispatches events to `LiveSignalEngine` and `TickLogger`. It makes **no
trading decisions**.

**`TickLogger`** — non-blocking async writer. Buffers BBO and trade events in
memory queues and flushes them as Parquet files on a configurable interval.
Designed to never slow down the WebSocket receive loop.

**Decision**: Separating I/O (streamer) from persistence (tick logger) keeps
each class focused and testable independently.

---

### `cpp_core/` (C++ extension `crypto_core`)

**`crypto_core.OrderBook`** — a C++17 L2 order book exposed to Python through
pybind11. It parses Hyperliquid `l2Book` messages directly (string `px`/`sz`),
keeps 20 levels per side in fixed-size arrays (no allocations per update), and
updates multi-level **OFI**, **CVD** (with the daily UTC reset), mid price,
spread and microprice on every message.

It only maintains state and calculates metrics: no trading decisions and no
exchange calls, so it belongs to the data-ingestion layer. `HyperliquidStreamer`
gets it from `data_ingestion/order_book.py`, which falls back to a pure-Python
book with the same interface when the extension isn't built. See
[`docs/cpp_core.md`](docs/cpp_core.md) for build steps and benchmark results.

**Decision**: Book parsing runs on every WebSocket message on the asyncio loop.
Moving it to C++ takes the per-level parsing out of the interpreter and makes a
20-level OFI cheap enough to compute on every update.

---

### `quant_models/`

The analytical core. No module here ever calls an exchange API.

**`MicrostructureDetector`** — vectorised pandas signal detector.
Classifies each tick as `BULLISH_ABSORPTION`, `BEARISH_ABSORPTION`, or `NONE`
based on three simultaneous conditions:
1. CVD diverges significantly from price (z-score threshold)
2. OFI smoothed confirms passive limit-order flow on the opposing side
3. Price holds despite directional CVD pressure

**`SuperConfluenceFilter`** — the **canonical entry gate**, shared by both the
live engine and the event backtester (DRY). Evaluates:
- VWAP side alignment (price relative to VWAP)
- Nearest-strike GEX sign alignment (dealer gamma regime)

**`GexRiskManager`** — loads the Deribit GEX JSON snapshot from disk. Rejects
stale data (> 30 s old) with a `CRITICAL` log. Exposes `evaluate_signal()` for
direct GEX-only checks and `get_gex_map()` for passing the full map to
`SuperConfluenceFilter`.

**`PositionSizer`** — Half-Kelly criterion sizing, hard-capped at 5% of
account equity. Risk is scaled by a `gex_modifier` (0.8–1.2 by GEX magnitude)
and a sentiment modifier (0.5–1.2) derived from FinBERT `net_score` relative
to signal direction.

**`MacroCalendarFilter`** — fetches this week's USD high-impact events from the
ForexFactory JSON feed. Blocks trading +/-15 minutes around each event.
Re-fetched automatically when the UTC date changes.

**`CryptoSentimentAnalyzer`** — fetches RSS feeds (CoinTelegraph, CoinDesk)
and classifies headlines with **ProsusAI/FinBERT** (lazily loaded). Its
`net_score` is passed with each approved signal into `PositionSizer`.

---

### `execution/`

**`LiveSignalEngine`** — the central decision loop. Receives tick events from
`HyperliquidStreamer`, runs `MicrostructureDetector`, validates through
`SuperConfluenceFilter`, and routes signals to the configured execution engine.

**`PaperTrader`** — an `ExecutionEngine` implementation that simulates fills
without touching the exchange. State is persisted to disk between restarts.

**`CCXTBroker`** — CCXT-backed live execution engine for Hyperliquid L1.
Features:
- Cryptographic L1 EIP-712 signing with Agent Wallet (no withdrawal permissions)
- Clock synchronization via `load_time_difference()` and `adjustForTimeDifference`
- 0.1% slippage tolerance budget and configurable default leverage
- Hard limit order size clamp (`MAX_ORDER_SIZE_BTC`)
- Dual-format bracket orders (native Hyperliquid trigger SL/TP)
- Safe fallback bracket order cancellation (`fetch_open_orders` + `cancel_order`)
- Real-time equity drawdown circuit breaker (monitors Unrealized PnL in `update_tick`)
- Consecutive error loop circuit breaker (immediate cooldown trigger)
- REST ground truth reconciliation (`_reconcile_positions_with_exchange`)
- Supports testnet via `USE_TESTNET=True`

**`SignalLogger`** — appends structured signal events (entry, exit, PnL) to
both a Parquet log and `app.log`.

**`DiscordAlerter`** — sends webhook payloads on fills, circuit-breaker
triggers, and connectivity events.

---

### `research/`

**`event_backtester.py`** — a pure tick-level event-driven backtest engine.
Processes ticks in chronological order, checks exits before entries on the same
tick to avoid look-ahead bias, and applies the same `SuperConfluenceFilter`
used in production. Returns a `PerformanceReport` with Profit Factor, max
drawdown, Sharpe, and per-trade records.

---

### `visualizer/`

**`CLIDashboard`** — a Rich-powered full-screen terminal UI that renders the
live L2 orderbook (20 levels), BBO, Spread, OFI, CVD, and — via background
async tasks — the current macro blackout status and FinBERT sentiment score.

---

## Key Architectural Decisions

### 1. Hyperliquid over Centralised Exchanges
Bybit and Binance were rejected due to European KYC restrictions and inferior
API latency profiles. Hyperliquid L1 offers permissionless on-chain perpetuals
with a WebSocket feed from their Tokyo-hosted matching engine.

> **Latency note**: the matching engine runs in AWS `ap-northeast-1`. For
> latency-sensitive strategies, production deployment should target a Tokyo VPS
> (AWS/Vultr/DigitalOcean), not a European data centre.

### 2. Deribit GEX as an External Signal
BTC options are predominantly traded on Deribit. Dealer gamma exposure (GEX) at
each strike determines the "gravitational pull" levels where market makers hedge
their delta. The system uses this as a regime filter, not as a primary signal.
A negative GEX environment (dealers are short gamma) means explosive moves are
more likely — entry criteria are tightened in that regime.

### 3. SuperConfluenceFilter as the Shared Predicate (DRY)
The entry gate runs in both live (`live_engine.py`) and backtest
(`event_backtester.py`) environments. Having a single implementation in
`quant_models/super_confluence.py` ensures that backtest results faithfully
represent what the live system would do — no parameter drift between research
and production.

### 4. Half-Kelly Sizing with Hard Caps
Pure Kelly maximises long-run expected log-wealth but produces drawdowns
unacceptable in practice. Half-Kelly halves the fraction, trading some expected
growth for significantly lower variance. The additional 5% equity hard cap
prevents runaway sizing during winning streaks when the Kelly fraction may
temporarily recommend an oversized position.

### 5. Event-Driven Backtest (No Vector Look-Ahead)
The backtester processes ticks one at a time in a `for` loop, mirroring the
live event loop. Exit conditions are checked before entry conditions on each
tick. This eliminates the most common source of backtest optimism (look-ahead
bias) where vectorised approaches accidentally use future data.

### 6. Frozen Dataclass Config (No Mutable Global State)
All configuration objects are `frozen=True` dataclasses. This prevents accidental
mutation of config at runtime and makes config objects trivially serialisable
and testable.

### 7. Paper Trading by Default
`LIVE_MODE=False` in `.env`. The paper trader (`PaperTrader`) implements the
same `ExecutionEngine` interface as `CCXTBroker`, so switching to live is a
single environment variable flip — no code changes required.

### 8. CI/CD Pipeline
GitHub Actions runs two independent jobs:
- **`quality`**: `ruff format --check .` then `ruff check .`
- **`test`**: builds the `crypto_core` C++ extension with CMake, then `pytest` with asyncio mode

`.pre-commit-config.yaml` enforces the same checks locally before commits
reach the remote.

---

## Instruments

| Symbol | Exchange    | Type      | Status  |
|--------|-------------|-----------|---------|
| `BTC`  | Hyperliquid | Perpetual | Active  |
| `ETH`  | Hyperliquid | Perpetual | Planned |
| `SOL`  | Hyperliquid | Perpetual | Planned |

GEX data source: Deribit (BTC and ETH options, USD-settled).

---

## Deployment

Current setup, see the Deployment section in `README.md` and ADR-0001/0003/0004.

| Component     | Setup                                                                      |
|---------------|----------------------------------------------------------------------------|
| Runtime       | Docker image (multi-stage, non-root) published to GHCR                     |
| Host          | Single Hetzner Cloud VM (`cx22`, `fsn1` by default), created by Terraform  |
| Configuration | Ansible: OS hardening, Docker install, compose deploy                      |
| Orchestration | Docker Compose, `restart: unless-stopped`, stop-then-start deploys         |
| Secrets       | `.env` on the host (not in the image), Discord webhook as a Compose secret |
| Monitoring    | Prometheus + Grafana, Alertmanager to Discord, JSON logs to stdout         |

Setting the Terraform `location` to `sin` (Singapore, the Hetzner location closest to
Hyperliquid's Tokyo validators) lowers network latency, but it is not the default.
