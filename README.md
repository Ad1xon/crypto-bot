# Crypto-Quant

[![CI](https://github.com/Ad1xon/crypto-bot/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/Ad1xon/crypto-bot/actions/workflows/ci.yml)
[![Docker image](https://img.shields.io/badge/ghcr.io-ad1xon%2Fcrypto--bot-2496ED?logo=docker&logoColor=white)](https://github.com/Ad1xon/crypto-bot/pkgs/container/crypto-bot)

A modular, asynchronous algorithmic trading system for **Hyperliquid L1
perpetual futures**. Signal generation uses Smart Money Concept microstructure
analysis (CVD/OFI absorption) gated by Deribit Gamma Exposure, macro event
blackout windows, and FinBERT sentiment scoring.

The L2 order book, CVD and OFI are maintained by a small **C++17 extension**
(`crypto_core`, pybind11) that parses and applies an `l2Book` message about 2.1x
faster than the original Python parsing on recorded mainnet data. See
[docs/cpp_core.md](./docs/cpp_core.md).

Paper-trading by default. Live mode is a single env-var flip.

---

## Architecture

```mermaid
flowchart TD
    subgraph Data Ingestion
        HL[Hyperliquid WebSocket] -->|L2Book 20-level, Trades| Streamer(HyperliquidStreamer)
        Streamer <-->|levels, trades / BBO, CVD, OFI| Core(crypto_core C++ OrderBook)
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

    subgraph Execution
        Engine -->|valid signal| Broker(CCXTBroker / PaperTrader)
        Broker -->|signed order| HL_Exec[Hyperliquid Exchange]
        Broker -.->|alert| Discord(Discord Webhook)
        Broker --> SigLog(SignalLogger)
    end

    subgraph Visualizer
        Streamer -.->|book updates| CLI(Rich CLIDashboard)
        Macro -.->|macro status| CLI
        Sentiment -.->|FinBERT score| CLI
    end

    subgraph Observability
        Engine -.->|/metrics :9100| Prom(Prometheus)
        GEXFile -.->|collector /metrics :9101| Prom
        Prom --> Graf(Grafana)
        Prom --> AM(Alertmanager)
        AM -.->|alerts| Discord
    end

    classDef main fill:#1e1e2e,stroke:#89b4fa,stroke-width:2px,color:#cdd6f4;
    classDef storage fill:#313244,stroke:#a6e3a1,stroke-width:2px,color:#cdd6f4;
    classDef ext fill:#11111b,stroke:#f38ba8,stroke-width:2px,color:#cdd6f4;

    class Streamer,Core,Engine,Detector,Confluence,GEX,Broker,Logger,CLI,Sizer,Macro,Sentiment,SigLog,Prom,Graf,AM main;
    class Storage,GEXFile storage;
    class HL,HL_Exec,Discord,Deribit ext;
```

For a detailed breakdown of every module and the rationale behind each design
decision, see [ARCHITECTURE.md](./ARCHITECTURE.md).

---

## Stack

| Layer          | Technology                                          |
|----------------|-----------------------------------------------------|
| Language       | Python 3.11+ (`src/` layout, PEP 621 packaging)     |
| Hot path       | C++17 + pybind11, built with CMake (order book, CVD, OFI) |
| Exchange       | Hyperliquid L1 (WebSocket + REST via CCXT)          |
| Options data   | Deribit REST (GEX snapshots)                        |
| Async          | `asyncio`                                           |
| Sentiment NLP  | ProsusAI/FinBERT (`transformers`)                   |
| Data storage   | Apache Parquet (`pyarrow`)                          |
| Terminal UI    | `rich`                                              |
| Containers     | Docker (multi-stage, non-root), Docker Compose      |
| Observability  | Prometheus, Grafana, Alertmanager, node-exporter, cAdvisor |
| IaC            | Terraform (`hetznercloud/hcloud`)                   |
| Config mgmt    | Ansible (OS hardening, Docker, compose deploy)      |
| CI/CD          | GitHub Actions, GHCR, Trivy, Hadolint, Dependabot   |
| Quality        | `ruff`, `mypy`, `pytest` + coverage, pre-commit, gitleaks |

---

## Repository layout

```
src/crypto_quant/      application package (config, data_ingestion, execution,
                       quant_models, research, visualizer, observability, main.py)
src/cpp_core/          C++17 order book extension (crypto_core) + CMake build
benchmarks/            l2Book record/replay benchmark (Python vs C++)
tests/                 pytest suite
monitoring/            Prometheus, alert rules, Alertmanager, Grafana provisioning
infra/terraform/       Hetzner Cloud IaC (server, firewall, SSH key, data volume)
ansible/               OS configuration + application deployment (site.yml)
docs/                  ADRs, the alert runbook and cpp_core.md
Dockerfile, docker-compose.yml, Makefile
```

---

## Quickstart with Docker (recommended)

Requires Docker Engine 24+ / Docker Desktop with Compose v2. The image builds the
C++ extension in its builder stage, so no local compiler is needed. A prebuilt image
is available with `docker pull ghcr.io/ad1xon/crypto-bot:latest`.

```bash
git clone https://github.com/Ad1xon/crypto-bot.git
cd crypto-bot
cp .env.example .env                       # edit as needed, paper trading by default

# bot + Deribit GEX collector
docker compose up -d --build
docker compose ps                          # STATUS shows (healthy) once data flows
docker compose logs -f bot                 # JSON logs on stdout

# + monitoring stack (Prometheus, Grafana, Alertmanager, node-exporter, cAdvisor)
mkdir -p secrets && echo "<discord webhook url>" > secrets/discord_webhook_url
docker compose --profile monitoring up -d --build

docker compose --profile monitoring down   # stop everything (data/ is kept)
```

| Service      | URL                          | Notes                                |
|--------------|------------------------------|--------------------------------------|
| Grafana      | http://localhost:3000        | `GRAFANA_ADMIN_*` from `.env`, dashboard *Crypto-Quant / Overview* |
| Prometheus   | http://localhost:9090        | targets, alerts, PromQL              |
| Alertmanager | http://localhost:9093        | routes to Discord                    |
| Bot metrics  | `bot:9100/metrics` (internal) | not published to the host           |

All UIs bind to `127.0.0.1` only. On Linux hosts make the bind mounts writable for
the container user: `sudo chown -R 10001:10001 data logs`.

The container runs headless (`DASHBOARD_ENABLED=false`). For the Rich terminal UI
use the local install below.

---

## Local install (development / Rich dashboard)

```bash
python -m venv venv
venv\Scripts\activate        # Windows
# source venv/bin/activate   # Linux / macOS

pip install --index-url https://download.pytorch.org/whl/cpu "torch>=2.2.0"
pip install -e ".[dev]"
pre-commit install

cp .env.example .env
crypto-quant                 # trading loop + Rich UI   (or: python -m crypto_quant)
crypto-quant-gex             # Deribit GEX collector, separate terminal
python -m crypto_quant.research.event_backtester --symbol btc
```

The C++ extension is optional for local development: without it the streamer falls
back to a pure-Python order book (and logs a warning). To build it (CMake + g++/clang,
on Windows via WSL), see [docs/cpp_core.md](./docs/cpp_core.md#build-and-test). To
compare both implementations on the bundled sample (offline) or on your own recording:

```bash
python benchmarks/bench_orderbook.py run
python benchmarks/bench_orderbook.py record --coins BTC ETH SOL --seconds 120
python benchmarks/bench_orderbook.py run data/l2_recordings/l2book.jsonl
```

---

## Development

```bash
pytest                       # tests
pytest --cov                 # with coverage
ruff check . --fix && ruff format .
mypy src
make help                    # all shortcuts (Git Bash / WSL / Linux)
```

CI (`.github/workflows/ci.yml`) runs lint, mypy, builds the C++ extension, a Python
3.11/3.12 test matrix with coverage, compose/Prometheus/Alertmanager config validation, `terraform validate`,
`ansible-lint`,
Hadolint + Trivy scans, then builds, smoke-tests and pushes the image to
`ghcr.io/ad1xon/crypto-bot` (tags: `sha-<short>`, `latest`, semver on `v*` tags).

---

## Deployment (Hetzner Cloud)

Terraform creates the cloud resources; Ansible configures the OS and deploys the stack
([ADR-0004](./docs/adr/0004-terraform-ansible-separation.md)). Ansible needs a Linux/macOS
control node; on Windows run the `make` targets from WSL.

```bash
# 1. Infrastructure
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars      # set admin_cidrs to your IP
$env:TF_VAR_hcloud_token = "<token>"               # bash: export TF_VAR_hcloud_token=...
terraform init
terraform plan -out=tfplan
terraform apply tfplan
cd ../..

# 2. OS + application (WSL / Linux). .env and secrets/discord_webhook_url are copied from the repo root.
pip install "ansible-core==2.21.6"
make ansible-deps
make ansible-inventory                             # writes ansible/inventory.ini from terraform outputs
make ansible-bootstrap                             # first run only: as root, then disables root login
make ansible-converge                              # any later OS/config change, as deploy, idempotent

terraform -chdir=infra/terraform output grafana_tunnel   # SSH tunnel to Grafana/Prometheus
```

Releases: GitHub Actions -> *Deploy* workflow (manual, `production` environment approval),
which runs `site.yml --tags app -e image_tag=<tag>` and waits for healthchecks. Locally:
`make ansible-deploy TAG=sha-1a2b3c4`. Alerts and responses: [docs/RUNBOOK.md](./docs/RUNBOOK.md).

Why Compose and not Kubernetes: [ADR-0001](./docs/adr/0001-docker-compose-over-kubernetes.md).
Monitoring design: [ADR-0002](./docs/adr/0002-prometheus-grafana-observability.md).
Infrastructure: [ADR-0003](./docs/adr/0003-hetzner-terraform-infrastructure.md),
[ADR-0004](./docs/adr/0004-terraform-ansible-separation.md).

---

## Instruments

| Symbol | Exchange    | Type      | Status  |
|--------|-------------|-----------|---------|
| `BTC`  | Hyperliquid | Perpetual | Active  |
| `ETH`  | Hyperliquid | Perpetual | Planned |
| `SOL`  | Hyperliquid | Perpetual | Planned |

---

## Status

Paper trading. Live execution via `LIVE_MODE=True` targets Hyperliquid testnet
by default (`USE_TESTNET=True`). Flip both flags only after validating the
backtest Profit Factor on historical tick data.

## Known Limitations

- The `crypto_core` benchmark covers order book parsing/update per message only. It is
  not end-to-end latency: `live_engine.py` still rebuilds a `pd.DataFrame` from the tick
  window on every tick to run the detector, and that cost is not measured.
- `hyperliquid_streamer.py` passes `top_imbalance` (best bid size minus best ask size) to
  the signal engine as `ofi`. The multi-level OFI computed in C++ is not used by signals yet.
- `event_backtester.py`: `TradeConfig` defaults to `slippage_bps=0.0` (the CLI passes
  `SLIPPAGE_BPS`, 2 bps by default), slippage is a flat bps cost with no order book impact,
  and the reported Sharpe ratio is per-trade (mean / std of trade PnL), not annualised.
- Infrastructure is sized for a single VPS: one host, no failover, stop-then-start deploys.

## Disclaimer

**This software is for educational and research purposes only.**
Do not risk money which you are afraid to lose. USE THE SOFTWARE AT YOUR OWN RISK. The authors and contributors assume no responsibility for your trading results, execution errors, or any financial losses incurred. Always thoroughly backtest and run in paper-trading mode before deploying any live capital.
