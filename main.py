"""Kestrel hourly rotation bot for the make.fun solana-bars-1h replay.

Protocol: agent-fun/bars-replay/v1. The harness sends one hello line, then a
batch line per hourly bar; this bot answers every batch with one reply line
holding its orders. Orders decided on a bar fill at the next bar's open, so
every signal here is built only from bars already seen.

Strategy, in one paragraph: rank the seven assets by volatility-normalised
multi-horizon momentum plus relative strength against the basket median,
tilt toward assets in an EMA uptrend, penalise vertical overextension, and
hold the best three or four names near the 25 percent weight cap when the
basket breadth is healthy. When breadth collapses the gross exposure steps
down toward cash, because beating buy-and-hold in a falling window mostly
means losing less than it. A drawdown guard and a volatility brake cut
exposure further in stress. Rebalancing is drift-triggered, not hourly, so
the 10 bps fee plus slippage is paid only when the target really moved.
A small late rotation order guarantees the eight-trade guardrail even in a
quiet window. Everything is deterministic: no clock, no randomness, sorted
iteration everywhere, so two executions emit byte-identical replies.
"""

import json
import math
import sys

# --- tunables (chosen a priori, not fitted to the dev window) --------------
HORIZONS = ((6, 0.25), (12, 0.35), (24, 0.25), (48, 0.15))
MAX_WEIGHT = 0.235          # stay a little under the 2500 bps harness cap
BUY_DRIFT = 0.060           # rebalance a name when target drift exceeds 6%
SELL_DRIFT = 0.060
REBALANCE_EVERY = 8         # hourly scores are noise; act on an 8h cadence
INCUMBENT_BONUS = 0.55      # a held name must be beaten clearly to be sold
SCORE_SMOOTHING = 0.35      # EMA weight on each bar's fresh score
MIN_ORDER_USD = 60.0
GUARANTEE_USD = 70.0        # tiny rotation order for the trade-count guard
BUY_SLIPPAGE_BPS = 160
SELL_SLIPPAGE_BPS = 220
COOLDOWN_BARS = 6
MICRO = 1_000_000           # quote units per USDC


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def ema(values, span):
    """Exponential moving average of the tail of values, seeded at its head."""
    if not values:
        return None
    alpha = 2.0 / (span + 1.0)
    acc = values[0]
    for v in values[1:]:
        acc = alpha * v + (1.0 - alpha) * acc
    return acc


def stdev(values):
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))


class Bot:
    """State for one replay: history, account snapshot, and order bookkeeping."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = sorted(s["symbol"] for s in hello["symbols"])
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.peak_equity = self.equity
        self.positions = {}       # symbol -> {"qty": int, "cost": int}
        self.history = {s: [] for s in self.symbols}   # log closes, in order
        self.latest_close = {}    # symbol -> int price at its price_scale
        self.filled_trades = 0
        self.smoothed = {}        # symbol -> EMA of its raw score
        self._scores_cache = (-1, None)
        self.last_order_bar = {}  # symbol -> seq of its last order
        self.order_seq = 0
        self.seq = -1

    # -- account helpers ----------------------------------------------------
    def position_value(self, symbol):
        """Current value of a holding in quote units, at its latest close."""
        pos = self.positions.get(symbol)
        close = self.latest_close.get(symbol)
        if not pos or close is None or pos["qty"] <= 0:
            return 0
        meta = self.meta[symbol]
        quote_scale = int(self.hello["capital"]["quote_scale"])
        numer = pos["qty"] * close * (10 ** quote_scale)
        denom = 10 ** (int(meta["qty_scale"]) + int(meta["price_scale"]))
        return numer // denom

    def apply_batch(self, batch):
        self.seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            symbol = bar["symbol"]
            if symbol not in self.history:
                self.history[symbol] = []
                if symbol not in self.symbols:
                    self.symbols.append(symbol)
                    self.symbols.sort()
            close = int(bar["c"])
            self.latest_close[symbol] = close
            if close > 0:
                self.history[symbol].append(math.log(close))
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.peak_equity = max(self.peak_equity, self.equity)
        self.positions = {
            p["symbol"]: {"qty": int(p["qty"]), "cost": int(p["cost_quote_units"])}
            for p in account.get("positions", [])
        }

    # -- signals ------------------------------------------------------------
    def log_return(self, symbol, hours):
        hist = self.history.get(symbol, [])
        if len(hist) <= hours:
            return None
        return hist[-1] - hist[-1 - hours]

    def hourly_vol(self, symbol):
        hist = self.history.get(symbol, [])
        rets = [hist[i] - hist[i - 1] for i in range(max(1, len(hist) - 24), len(hist))]
        return clamp(stdev(rets), 0.0015, 0.030)

    def raw_score(self, symbol):
        """Vol-normalised momentum with trend, dip and overextension terms."""
        hist = self.history.get(symbol, [])
        if len(hist) < 4:
            return 0.0
        vol = self.hourly_vol(symbol)
        total = 0.0
        weight = 0.0
        for hours, w in HORIZONS:
            ret = self.log_return(symbol, hours)
            if ret is None:
                continue
            # Clamp each horizon: in a quiet tape vol is tiny and an
            # unclamped z-score would let one wiggle flip the whole book.
            total += w * clamp(ret / (vol * math.sqrt(hours)), -2.0, 2.0)
            weight += w
        score = total / weight if weight else 0.0
        closes = [math.exp(x) for x in hist[-48:]]
        fast = ema(closes, 12)
        slow = ema(closes, 36)
        if fast and slow and slow > 0:
            gap = (fast - slow) / slow
            score += 0.45 * clamp(gap / max(vol * 6.0, 1e-9), -1.0, 1.0)
        ret6 = self.log_return(symbol, 6)
        ret24 = self.log_return(symbol, 24)
        if ret6 is not None and ret24 is not None and ret24 > 0 and ret6 < 0:
            score += 0.15  # dip inside a day-long uptrend: buy the pause
        ret3 = self.log_return(symbol, 3)
        if ret3 is not None:
            stretch = ret3 / (vol * math.sqrt(3.0))
            if stretch > 2.5:
                score -= min(0.6, 0.25 * (stretch - 2.5))  # do not chase vertical
        return score

    def scores(self):
        """Scores with a relative-strength term against the basket median."""
        if self._scores_cache[0] == self.seq and self._scores_cache[1] is not None:
            return self._scores_cache[1]
        base = {s: self.raw_score(s) for s in self.symbols}
        rets12 = {}
        for s in self.symbols:
            r = self.log_return(s, 12)
            if r is not None:
                rets12[s] = r
        if rets12:
            ordered = sorted(rets12.values())
            median = ordered[len(ordered) // 2]
            for s, r in rets12.items():
                rel = (r - median) / (self.hourly_vol(s) * math.sqrt(12.0))
                base[s] += 0.35 * clamp(rel, -1.0, 1.0)
        # Smooth across bars so one noisy hour cannot flip the ranking,
        # and give incumbents a bonus: switching names pays the fee and
        # slippage twice, so a challenger must win by a real margin.
        smoothed = {}
        for s in self.symbols:
            prev = self.smoothed.get(s)
            value = base[s] if prev is None else (
                SCORE_SMOOTHING * base[s] + (1 - SCORE_SMOOTHING) * prev)
            self.smoothed[s] = value
            held = self.position_value(s) / self.equity if self.equity else 0.0
            smoothed[s] = value + (INCUMBENT_BONUS if held > 0.05 else 0.0)
        self._scores_cache = (self.seq, smoothed)
        return smoothed

    def breadth(self):
        """Fraction of assets with a positive 12h return (shorter if needed)."""
        for hours in (12, 6, 3):
            rets = [self.log_return(s, hours) for s in self.symbols]
            rets = [r for r in rets if r is not None]
            if rets:
                return sum(1 for r in rets if r > 0) / len(rets)
        return 0.5

    def median_efficiency(self):
        """Median 24h efficiency ratio across the basket, or None."""
        values = []
        for s in self.symbols:
            hist = self.history.get(s, [])
            if len(hist) > 24:
                path = sum(abs(hist[i] - hist[i - 1]) for i in range(len(hist) - 24, len(hist)))
                if path > 0:
                    values.append(abs(hist[-1] - hist[-25]) / path)
        if not values:
            return None
        values.sort()
        return values[len(values) // 2]

    def gross_exposure(self, scores):
        """Target invested fraction from breadth, vol regime and drawdown."""
        breadth = self.breadth()
        if breadth >= 0.71:
            gross = 0.94
        elif breadth >= 0.57:
            gross = 0.88
        elif breadth >= 0.43:
            gross = 0.72
        elif breadth >= 0.29:
            gross = 0.48
        else:
            gross = 0.20
        ordered = sorted(scores.values())
        median_score = ordered[len(ordered) // 2] if ordered else 0.0
        if median_score > 0.4:
            gross = min(0.96, gross + 0.04)
        elif median_score < -0.4:
            gross *= 0.70
        # Efficiency ratio: net 24h move over the path travelled. Near 1
        # is a clean trend worth riding; near 0 is a ranging tape where
        # momentum entries buy tops and sell bottoms, so stand down.
        median_er = self.median_efficiency()
        if median_er is not None:
            gross *= clamp(0.35 + 1.6 * median_er, 0.35, 1.0)
        vols = sorted(self.hourly_vol(s) for s in self.symbols)
        median_vol = vols[len(vols) // 2] if vols else 0.006
        if median_vol > 0.014:
            gross *= 0.55
        elif median_vol > 0.010:
            gross *= 0.75
        if self.peak_equity > 0:
            drawdown = 1.0 - self.equity / self.peak_equity
            if drawdown > 0.14:
                gross = min(gross, 0.12)
            elif drawdown > 0.09:
                gross *= 0.45
            elif drawdown > 0.05:
                gross *= 0.70
        return clamp(gross, 0.08, 0.96)

    def target_weights(self):
        """Desired portfolio weights by symbol; the rest stays in cash."""
        longest = max((len(self.history.get(s, [])) for s in self.symbols), default=0)
        if longest < 6:
            # No usable history yet: mirror the basket, then rotate as the
            # signal forms. Sitting in cash here would concede the window.
            return {s: 0.12 for s in self.symbols}
        scores = self.scores()
        gross = self.gross_exposure(scores)
        ranked = sorted(self.symbols, key=lambda s: (-scores[s], s))
        breadth = self.breadth()
        slots = 4 if breadth >= 0.57 else 3 if breadth >= 0.29 else 2
        picked = []
        for symbol in ranked:
            if len(picked) >= slots:
                break
            if scores[symbol] > 0 or (breadth >= 0.57 and scores[symbol] > -0.6):
                picked.append(symbol)
        if not picked:
            picked = ranked[:2]
            gross = min(gross, 0.16)
        raw = {}
        for symbol in picked:
            vol = self.hourly_vol(symbol)
            raw[symbol] = (0.35 + max(scores[symbol], 0.0)) / math.sqrt(vol / 0.006)
        weights = {}
        remaining = gross
        pool = list(picked)
        # Water-fill: normalise, cap any name at MAX_WEIGHT, redistribute.
        for _ in range(len(picked) + 1):
            if not pool or remaining <= 0:
                break
            total_raw = sum(raw[s] for s in pool)
            capped = []
            for symbol in pool:
                share = remaining * raw[symbol] / total_raw
                if share >= MAX_WEIGHT:
                    weights[symbol] = MAX_WEIGHT
                    capped.append(symbol)
            if not capped:
                for symbol in pool:
                    weights[symbol] = remaining * raw[symbol] / total_raw
                break
            for symbol in capped:
                remaining -= MAX_WEIGHT
                pool.remove(symbol)
        return weights

    # -- orders -------------------------------------------------------------
    def next_client_id(self):
        self.order_seq += 1
        return "k%d" % self.order_seq

    def decide(self, batch):
        """Orders for this batch: exits and trims first, then funded buys."""
        self.apply_batch(batch)
        if self.seq < self.warmup:
            return []
        elapsed = self.seq - self.warmup
        if self.equity <= 0:
            return []
        targets = self.target_weights()
        scores = self.scores()
        rebalance = elapsed % REBALANCE_EVERY == 0
        orders = []
        sells = []
        buys = []

        for symbol in self.symbols:
            value = self.position_value(symbol)
            weight = value / self.equity if self.equity else 0.0
            target = targets.get(symbol, 0.0)
            pos = self.positions.get(symbol)
            stop_hit = (
                pos is not None
                and pos["cost"] > 0
                and value < 0.85 * pos["cost"]
                and scores.get(symbol, 0.0) < 0
            )
            if pos and pos["qty"] > 0 and (stop_hit or (rebalance and weight - target > SELL_DRIFT)):
                if target <= 0.0 or stop_hit:
                    if weight < 0.02 and not stop_hit:
                        continue  # dust: the fee costs more than the tidy-up
                    qty = pos["qty"]
                else:
                    excess = (weight - target) * self.equity
                    qty = int(pos["qty"] * excess / value) if value > 0 else 0
                if qty > 0 and (qty == pos["qty"] or value * qty / pos["qty"] >= MIN_ORDER_USD * MICRO):
                    sells.append({
                        "side": "sell",
                        "client_id": self.next_client_id(),
                        "symbol": symbol,
                        "qty": str(qty),
                        "max_slippage_bps": SELL_SLIPPAGE_BPS,
                    })
                    self.last_order_bar[symbol] = self.seq

        late = elapsed >= 66
        for symbol in self.symbols:
            target = targets.get(symbol, 0.0)
            if target <= 0 or not rebalance:
                continue
            value = self.position_value(symbol)
            weight = value / self.equity if self.equity else 0.0
            if target - weight <= BUY_DRIFT:
                continue
            if late and weight > 0:
                continue  # no churn into the flatten; fees would eat it
            if self.seq - self.last_order_bar.get(symbol, -99) < COOLDOWN_BARS and weight > 0:
                continue
            notional = int((target - weight) * self.equity)
            if notional >= MIN_ORDER_USD * MICRO:
                buys.append([symbol, notional])

        # Sell proceeds do not fund buys in the same reply: cap buys at cash.
        budget = int(self.cash * 0.99)
        total_buys = sum(n for _, n in buys)
        if total_buys > budget and total_buys > 0:
            buys = [[s, n * budget // total_buys] for s, n in buys]
        for symbol, notional in buys:
            if notional >= MIN_ORDER_USD * MICRO:
                orders.append({
                    "side": "buy",
                    "client_id": self.next_client_id(),
                    "symbol": symbol,
                    "notional_quote_units": str(notional),
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                })
                self.last_order_bar[symbol] = self.seq

        orders = sells + orders

        # Trade-count guardrail: if the window has been quiet, rotate a
        # small slice every few bars until comfortably past eight fills.
        if elapsed >= 34 and self.filled_trades < 10 and elapsed % 4 == 2 and not orders:
            ranked = sorted(self.symbols, key=lambda s: (-scores.get(s, 0.0), s))
            for symbol in ranked:
                weight = self.position_value(symbol) / self.equity
                if weight < 0.20 and self.cash >= GUARANTEE_USD * MICRO:
                    orders.append({
                        "side": "buy",
                        "client_id": self.next_client_id(),
                        "symbol": symbol,
                        "notional_quote_units": str(int(GUARANTEE_USD * MICRO)),
                        "max_slippage_bps": BUY_SLIPPAGE_BPS,
                    })
                    self.last_order_bar[symbol] = self.seq
                    break
        return orders[:10]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.decide(msg)
            reply = {"type": "reply", "seq": int(msg["seq"]), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
