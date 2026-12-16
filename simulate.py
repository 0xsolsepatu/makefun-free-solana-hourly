"""Local replay simulator for main.py: protocol, fills, and sanity regimes.

Drives the bot as a subprocess over agent-fun/bars-replay/v1 lines, fills
orders at the next bar's open with the harness fee (10 bps), slippage
(5 bps) and a constant-product style impact term, flattens at the last
close, and reports net PnL, trades, and max drawdown. Also computes an
equal-weight buy-and-hold on the same bars for comparison. This is an
approximation of the house grader, not a substitute for grade-local.
"""

import gzip
import json
import math
import os
import subprocess
import sys

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
META = {
    "FARTCOIN": (10, 6), "JITOSOL": (7, 9), "POPCAT": (11, 9), "RAY": (9, 6),
    "SOL": (7, 9), "WETH": (6, 8), "WIF": (10, 6),
}
CAPITAL = 10_000_000_000  # 10,000 USDC in micro units
FEE = 0.0010
SLIP = 0.0005


def hello(warmup):
    return {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "seed": "1",
        "warmup_bars": warmup,
        "capital": {"quote": "USDC", "quote_scale": 6, "quote_units": str(CAPITAL)},
        "symbols": [
            {"symbol": s, "price_scale": META[s][0], "qty_scale": META[s][1]}
            for s in SYMBOLS
        ],
        "caps": {"max_open_positions": 10, "max_orders_per_bar": 16,
                 "max_weight_bps": 2500, "shorts": False, "leverage": False},
        "fees": {"fee_bps": 10, "slippage_bps": 5, "min_notional_quote_units": "1000000"},
    }


def run_bot(bars, warmup):
    """bars: list of dicts symbol -> (open, close, depth_raw). Returns stats."""
    proc = subprocess.Popen(
        [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    cash = float(CAPITAL)
    qty = {s: 0.0 for s in SYMBOLS}      # whole tokens
    cost = {s: 0.0 for s in SYMBOLS}
    pending = []
    fills = []
    trades = 0
    rejected = 0
    peak = float(CAPITAL)
    max_dd = 0.0
    replies = []

    def send(obj):
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    send(hello(warmup))
    for seq, bar in enumerate(bars):
        # Fill pending orders at this bar's open.
        fills = []
        for order in pending:
            s = order["symbol"]
            open_px, _, depth = bar[s]
            impact = 1.0 + (order.get("_usd", 0.0) * 1e6) / max(depth, 1.0)
            if order["side"] == "buy":
                notional = float(order["notional_quote_units"])
                if notional > cash or seq <= warmup:
                    rejected += 1
                    fills.append({"client_id": order["client_id"], "symbol": s,
                                  "side": "buy", "status": "rejected"})
                    continue
                price = open_px * (1 + SLIP) * impact
                got = notional * (1 - FEE) / 1e6 / price
                qty[s] += got
                cost[s] += notional
                cash -= notional
                trades += 1
                fills.append({"client_id": order["client_id"], "symbol": s,
                              "side": "buy", "status": "filled"})
            else:
                want = int(order["qty"]) / (10 ** META[s][1])
                want = min(want, qty[s])
                if want <= 0:
                    rejected += 1
                    fills.append({"client_id": order["client_id"], "symbol": s,
                                  "side": "sell", "status": "rejected"})
                    continue
                price = open_px * (1 - SLIP) / impact
                proceeds = want * price * (1 - FEE) * 1e6
                frac = want / qty[s] if qty[s] else 0.0
                cost[s] *= (1 - frac)
                qty[s] -= want
                cash += proceeds
                trades += 1
                fills.append({"client_id": order["client_id"], "symbol": s,
                              "side": "sell", "status": "filled"})
        pending = []
        equity = cash + sum(qty[s] * bar[s][1] * 1e6 for s in SYMBOLS)
        if seq >= warmup:
            peak = max(peak, equity)
            max_dd = max(max_dd, 1 - equity / peak)
        wire_bars = []
        for s in SYMBOLS:
            o, c, depth = bar[s]
            scale = 10 ** META[s][0]
            wire_bars.append({
                "symbol": s, "t": seq * 3600000,
                "o": str(int(o * scale)), "h": str(int(max(o, c) * scale)),
                "l": str(int(min(o, c) * scale)), "c": str(int(c * scale)),
                "o_depth": [str(int(depth))], "c_depth": [str(int(depth))],
            })
        positions = [
            {"symbol": s, "qty": str(int(qty[s] * (10 ** META[s][1]))),
             "cost_quote_units": str(int(cost[s]))}
            for s in SYMBOLS if qty[s] > 1e-12
        ]
        send({"type": "batch", "seq": seq, "t": seq * 3600000, "bars": wire_bars,
              "fills": fills,
              "account": {"cash_quote_units": str(int(cash)),
                          "equity_quote_units": str(int(equity)),
                          "positions": positions}})
        line = proc.stdout.readline()
        replies.append(line)
        reply = json.loads(line)
        assert reply["seq"] == seq, reply
        for order in reply["orders"]:
            if order["side"] == "buy":
                order["_usd"] = float(order["notional_quote_units"]) / 1e6
            else:
                order["_usd"] = int(order["qty"]) / (10 ** META[order["symbol"]][1]) * bar[order["symbol"]][1]
            pending.append(order)
    # Flatten at the last close.
    last = bars[-1]
    final = cash + sum(qty[s] * last[s][1] * (1 - FEE - SLIP) * 1e6 for s in SYMBOLS)
    send({"type": "done", "seq": len(bars),
          "account": {"cash_quote_units": str(int(final)),
                      "equity_quote_units": str(int(final)), "positions": []}})
    proc.stdin.close()
    proc.wait(timeout=30)
    return {"pnl_usd": (final - CAPITAL) / 1e6, "trades": trades,
            "rejected": rejected, "max_dd": max_dd, "replies": replies}


def buy_and_hold(bars, warmup):
    """Equal-weight buy at the first scored fill, hold to the flatten."""
    entry = bars[warmup + 1]
    last = bars[-1]
    pnl = 0.0
    for s in SYMBOLS:
        spend = CAPITAL / 1e6 / len(SYMBOLS)
        got = spend * (1 - FEE) / (entry[s][0] * (1 + SLIP))
        pnl += got * last[s][1] * (1 - FEE - SLIP) - spend
    return pnl


def dev_bars(kit_dir):
    series = {}
    for s in SYMBOLS:
        path = os.path.join(kit_dir, "dataset", "bars", s + ".ndjson.gz")
        rows = [json.loads(line) for line in gzip.open(path, "rt")]
        scale = 10 ** META[s][0]
        series[s] = [
            (int(r["o"]) / scale, int(r["c"]) / scale, float(r["o_depth"][0]))
            for r in rows
        ]
    n = min(len(v) for v in series.values())
    return [{s: series[s][i] for s in SYMBOLS} for i in range(n)]


def synthetic(regime, warmup=64, scored=72):
    bars = []
    price = {s: 100.0 + 13 * i for i, s in enumerate(SYMBOLS)}
    for t in range(warmup + scored):
        bar = {}
        for i, s in enumerate(SYMBOLS):
            drift = {"up": 0.0035, "down": -0.0035, "chop": 0.0,
                     "crash_recover": -0.006 if warmup <= t < warmup + 24 else 0.004,
                     "flat": 0.0}[regime]
            spread = 1.0 + 0.35 * math.sin(i * 1.7)
            noise = 0.004 * math.sin(t * 0.9 + i * 2.3) + 0.002 * math.sin(t * 2.7 + i)
            if regime == "chop":
                noise += 0.006 * math.sin(t * 0.35 + i * 0.8)
            open_px = price[s]
            close_px = open_px * math.exp(drift * spread + noise)
            bar[s] = (open_px, close_px, 3e12)
            price[s] = close_px
        bars.append(bar)
    return bars


def main():
    kit = os.environ.get("MAKEFUN_KIT", "")
    if kit and os.path.isdir(kit):
        bars = dev_bars(kit)
        warmup = len(bars) - 72
        stats = run_bot(bars, warmup)
        again = run_bot(bars, warmup)
        print("dev window: bars=%d warmup=%d pnl=$%.2f buy_hold=$%.2f trades=%d "
              "rejected=%d max_dd=%.2f%% deterministic=%s" % (
                  len(bars), warmup, stats["pnl_usd"], buy_and_hold(bars, warmup),
                  stats["trades"], stats["rejected"], stats["max_dd"] * 100,
                  stats["replies"] == again["replies"]))
    for regime in ("up", "down", "chop", "crash_recover", "flat"):
        bars = synthetic(regime)
        stats = run_bot(bars, 64)
        print("%-14s pnl=$%8.2f buy_hold=$%8.2f trades=%d rejected=%d max_dd=%.2f%%" % (
            regime, stats["pnl_usd"], buy_and_hold(bars, 64), stats["trades"],
            stats["rejected"], stats["max_dd"] * 100))
    # No-warmup variant: signal must form inside the scored window.
    bars = synthetic("up", warmup=0)
    stats = run_bot(bars, 0)
    print("%-14s pnl=$%8.2f buy_hold=$%8.2f trades=%d rejected=%d max_dd=%.2f%%" % (
        "up_nowarmup", stats["pnl_usd"], buy_and_hold(bars, 0), stats["trades"],
        stats["rejected"], stats["max_dd"] * 100))


if __name__ == "__main__":
    main()
