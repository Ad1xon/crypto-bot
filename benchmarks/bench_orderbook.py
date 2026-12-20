"""Benchmark the order book implementations on recorded Hyperliquid l2Book messages.

Compares, per message, the work the streamer does before metrics/logging:
  * legacy      - the parsing from the old HyperliquidStreamer._handle_orderbook
  * python      - PyOrderBook (pure-Python fallback)
  * crypto_core - C++ OrderBook (also computes OFI on all 20 levels)

This measures order book parsing/update time for an already json.loads-ed message,
not end-to-end latency (network, signal evaluation and order placement are not included).

Usage:
    python benchmarks/bench_orderbook.py run        # offline, uses benchmarks/l2book_sample.jsonl
    python benchmarks/bench_orderbook.py record --coins BTC ETH SOL --seconds 120
    python benchmarks/bench_orderbook.py run data/l2_recordings/l2book.jsonl

l2book_sample.jsonl holds 30 real l2Book messages (10 each for BTC, ETH, SOL) taken from a
public Hyperliquid mainnet recording made with the `record` command on 2026-11-16.
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import math
import pathlib
import platform
import statistics
import time
from collections.abc import Callable
from typing import Any, Final

from crypto_quant.data_ingestion.order_book import OrderBookLike, PyOrderBook

HL_WS_URL: Final[str] = "wss://api.hyperliquid.xyz/ws"
DEFAULT_OUT_DIR: Final[pathlib.Path] = pathlib.Path("data/l2_recordings")
DEFAULT_SAMPLE: Final[pathlib.Path] = pathlib.Path(__file__).with_name("l2book_sample.jsonl")
# Each timed pass covers at least this many messages, so one perf_counter_ns pair
# (tens of ns) is spread over the whole pass instead of being added to every message.
MIN_MSGS_PER_PASS: Final[int] = 20_000

Message = dict[str, Any]  # one l2Book "data" payload, as json.loads returns it
Bbo = tuple[float, float, float, float]
Handler = Callable[[Message], Bbo]


async def record(coins: list[str], seconds: float, out: pathlib.Path) -> int:
    import websockets

    out.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + seconds
    count = 0
    async with websockets.connect(HL_WS_URL) as ws:
        for coin in coins:
            await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "l2Book", "coin": coin}}))
        with out.open("w", encoding="utf-8") as f:
            while (remaining := deadline - time.monotonic()) > 0:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                except TimeoutError:
                    break
                msg = json.loads(raw)
                if msg.get("channel") != "l2Book":
                    continue
                f.write(json.dumps(msg["data"]) + "\n")
                count += 1
    return count


def load_messages(path: pathlib.Path) -> list[Message]:
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def legacy_handler() -> Handler:
    """Copy of the parsing the streamer did before crypto_core."""

    def handle(data: Message) -> Bbo:
        levels = data.get("levels", [[], []])
        bids = [(float(lvl.get("px", 0)), float(lvl.get("sz", 0))) for lvl in levels[0][:20]]
        asks = [(float(lvl.get("px", 0)), float(lvl.get("sz", 0))) for lvl in levels[1][:20]] if len(levels) > 1 else []
        best_bid = bids[0] if bids else (0.0, 0.0)
        best_ask = asks[0] if asks else (0.0, 0.0)
        return best_bid[0], best_bid[1], best_ask[0], best_ask[1]

    return handle


def book_handler(make_book: Callable[[], OrderBookLike]) -> Handler:
    books: dict[str, OrderBookLike] = {}

    def handle(data: Message) -> Bbo:
        # One book per coin, otherwise OFI would compare e.g. a BTC snapshot with an ETH one.
        book = books.get(data["coin"])
        if book is None:
            book = books[data["coin"]] = make_book()
        book.update_hyperliquid(data["levels"], data["time"])
        _ = book.spread, book.mid_price, book.top_imbalance, book.cvd  # fields the streamer reads too
        return book.best_bid_price, book.best_bid_size, book.best_ask_price, book.best_ask_size

    return handle


def time_handler(make: Callable[[], Handler], messages: list[Message], repeats: int) -> list[float]:
    """Mean nanoseconds per message for each of `repeats` timed passes.

    A pass replays the messages (repeated up to MIN_MSGS_PER_PASS) through a fresh handler and
    is timed as a whole. One extra pass runs first as a warm-up and is discarded. GC is off
    while timing, the same as in timeit.
    """
    batch = messages * math.ceil(MIN_MSGS_PER_PASS / len(messages))
    samples: list[float] = []
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        for i in range(repeats + 1):
            handle = make()
            t0 = time.perf_counter_ns()
            for msg in batch:
                handle(msg)
            elapsed = time.perf_counter_ns() - t0
            if i > 0:
                samples.append(elapsed / len(batch))
    finally:
        if gc_was_enabled:
            gc.enable()
    return samples


def count_mismatches(handlers: dict[str, Handler], messages: list[Message]) -> dict[str, int]:
    """How many messages give a different BBO than the legacy handler."""
    reference = handlers["legacy"]
    mismatches = {name: 0 for name in handlers if name != "legacy"}
    for msg in messages:
        expected = reference(msg)
        for name in mismatches:
            if handlers[name](msg) != expected:
                mismatches[name] += 1
    return mismatches


def run(path: pathlib.Path, repeats: int) -> None:
    if not path.is_file():
        raise SystemExit(f"{path} not found, record some data first: python benchmarks/bench_orderbook.py record")
    messages = load_messages(path)
    if not messages:
        raise SystemExit(f"{path} has no messages")

    makers: dict[str, Callable[[], Handler]] = {
        "legacy": legacy_handler,
        "python": lambda: book_handler(PyOrderBook),
    }
    try:
        import crypto_core

        makers["crypto_core"] = lambda: book_handler(crypto_core.OrderBook)
        print(f"crypto_core {crypto_core.__version__} from {crypto_core.__file__}")
    except ImportError:
        print("crypto_core not installed, skipping the C++ order book\n")

    mismatches = count_mismatches({name: make() for name, make in makers.items()}, messages)
    results = {name: time_handler(make, messages, repeats) for name, make in makers.items()}
    legacy_median = statistics.median(results["legacy"])

    per_pass = len(messages) * math.ceil(MIN_MSGS_PER_PASS / len(messages))
    print(f"{len(messages)} messages from {path}, replayed to {per_pass} per pass, {repeats} timed passes")
    print(f"Python {platform.python_version()} on {platform.machine()} ({platform.system()})\n")
    print("| implementation | median [us/msg] | min [us/msg] | max [us/msg] | msgs/s | speedup | BBO mismatches |")
    print("|---|---:|---:|---:|---:|---:|---:|")
    for name, samples in results.items():
        median = statistics.median(samples)
        print(
            f"| {name} | {median / 1e3:.2f} | {min(samples) / 1e3:.2f} | {max(samples) / 1e3:.2f} "
            f"| {1e9 / median:,.0f} | {legacy_median / median:.2f}x | {mismatches.get(name, 0)} |"
        )
    print("\nPer-pass mean time per message; speedup is legacy median / implementation median.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    rec = sub.add_parser("record", help="record l2Book messages from Hyperliquid mainnet (public, no keys)")
    rec.add_argument("--coins", nargs="+", default=["BTC", "ETH", "SOL"])
    rec.add_argument("--seconds", type=float, default=120.0)
    rec.add_argument("--out", type=pathlib.Path, default=DEFAULT_OUT_DIR / "l2book.jsonl")

    bench = sub.add_parser("run", help="replay a recording through all order books")
    bench.add_argument("path", type=pathlib.Path, nargs="?", default=DEFAULT_SAMPLE)
    bench.add_argument("--repeats", type=int, default=20)

    args = parser.parse_args()
    if args.command == "record":
        out = args.out
        n = asyncio.run(record(args.coins, args.seconds, out))
        print(f"recorded {n} l2Book messages to {out}")
    else:
        run(args.path, args.repeats)


if __name__ == "__main__":
    main()
