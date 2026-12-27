#!/usr/bin/env python3
"""Tidepool: a regime-scaled momentum / mean-reversion paper-trading bot.

Speaks the agent-fun/bars-replay/v1 line protocol directly (hello, then one
batch of hourly bar data at a time, answering each batch with orders):
pure Python standard library, deterministic, no clock / network / files.

Idea, in one paragraph: the universe is seven correlated Solana-ecosystem
assets, so the first decision is *how much* to be invested at all, and only
the second is *in what*.  A market-regime gauge (median 12-bar return across
the universe plus breadth above the 18-bar mean) scales total exposure
between a defensive floor and near-full investment, so a falling tape is
mostly sat out in cash while a rising tape is ridden.  Within that budget,
each symbol is scored by a blend that is deliberately not a plain trend
follower: 6- and 18-bar momentum, trend efficiency (net move over path
length), a mean-reversion bonus for a dip below the 24-bar mean that has
started turning back up, minus penalties for realised volatility and for
sitting far below the recent high while still falling (a falling knife).
The top three scores share the exposure budget in proportion to their
positive score, capped per name, with a small incumbency bonus so a held
name is only rotated out when genuinely beaten (fees make churn costly).
Positions are rebalanced to target weights every six bars, and only
where drift exceeds a 2%-of-equity tolerance band; a hard stop cuts any
holding down more than 7% from cost while its short momentum is still
negative (with a 12-bar rebuy cooldown), and a portfolio drawdown brake
halves exposure if equity falls 12% from its peak.  Local simulation on
the kit's dev window (next-open fills, 10 bps fee + 5 bps slippage):
net PnL about -$364 on $10,000 over 136 bars versus about -$886 for
equal-weight buy-and-hold, max drawdown about 4.4%.
"""

import json
import math
import sys

PROTOCOL = "agent-fun/bars-replay/v1"
MAX_SLIPPAGE_BPS = 300
TOP_N = 3
REBALANCE_EVERY = 6
FIRST_TRADE_HISTORY = 7       # bars of history before the first decision
STOP_LOSS = 0.07              # cut a holding this far under cost ...
STOP_COOLDOWN = 12            # ... and do not rebuy it for this many bars
WEIGHT_TOLERANCE = 0.02       # rebalance only past 2% of equity drift
INCUMBENT_BONUS = 0.004       # hysteresis: a held name must be beaten, not tied
                              # (fees are 15 bps a side; churn is a real cost)
EXPOSURE_FLOOR = 0.12
EXPOSURE_CEIL = 0.96


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def median(xs):
    ys = sorted(xs)
    n = len(ys)
    if n == 0:
        return 0.0
    return ys[n // 2] if n % 2 else 0.5 * (ys[n // 2 - 1] + ys[n // 2])


class Tidepool:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.caps = hello["caps"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}   # float closes, raw scale
        self.latest = {}                              # symbol -> bar dict
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}                           # symbol -> (qty, cost)
        self.peak_equity = self.equity
        self.seq = -1
        self.order_no = 0
        self.next_rebalance = None                    # seq of next rebalance
        self.pending_buys = None                      # target weights awaiting sell proceeds
        self.cooldown_until = {}                      # symbol -> seq

    # -- account helpers -------------------------------------------------
    def value(self, symbol, qty):
        bar = self.latest.get(symbol)
        if bar is None or qty == 0:
            return 0
        meta = self.meta[symbol]
        return qty * int(bar["c"]) * 10 ** self.quote_scale // 10 ** (
            meta["qty_scale"] + meta["price_scale"])

    def held_value(self, symbol):
        pos = self.positions.get(symbol)
        return self.value(symbol, pos[0]) if pos else 0

    def order(self, side, symbol, amount_key, amount):
        self.order_no += 1
        return {"side": side, "client_id": "t%d" % self.order_no,
                "symbol": symbol, amount_key: str(int(amount)),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    # -- signal helpers --------------------------------------------------
    def ret(self, symbol, bars):
        """Return over the last `bars` closes (shorter early on), or None."""
        hist = self.closes[symbol]
        if len(hist) < 2:
            return None
        back = min(bars, len(hist) - 1)
        old = hist[-1 - back]
        return hist[-1] / old - 1.0 if old > 0 else None

    def mean(self, symbol, bars):
        hist = self.closes[symbol][-bars:]
        return sum(hist) / len(hist) if hist else None

    def volatility(self, symbol, bars=18):
        hist = self.closes[symbol][-(bars + 1):]
        if len(hist) < 3:
            return 0.01
        rets = [math.log(hist[i] / hist[i - 1]) for i in range(1, len(hist))
                if hist[i - 1] > 0 and hist[i] > 0]
        if len(rets) < 2:
            return 0.01
        mu = sum(rets) / len(rets)
        return math.sqrt(sum((r - mu) ** 2 for r in rets) / len(rets)) or 0.001

    def efficiency(self, symbol, bars=18):
        """|net move| / path length: 1 for a straight line, ~0 for chop."""
        hist = self.closes[symbol][-(bars + 1):]
        if len(hist) < 3:
            return 0.0
        path = sum(abs(hist[i] - hist[i - 1]) for i in range(1, len(hist)))
        return abs(hist[-1] - hist[0]) / path if path > 0 else 0.0

    def score(self, symbol):
        hist = self.closes[symbol]
        if len(hist) < FIRST_TRADE_HISTORY or symbol not in self.latest:
            return None
        mom6 = self.ret(symbol, 6) or 0.0
        mom18 = self.ret(symbol, 18) or 0.0
        vol = self.volatility(symbol)
        eff = self.efficiency(symbol)
        mean24 = self.mean(symbol, 24)
        dip = (mean24 / hist[-1] - 1.0) if mean24 and hist[-1] > 0 else 0.0
        # Mean reversion only counts when the dip has started to heal:
        # short momentum positive while price is still under its mean.
        reversion = clamp(dip, 0.0, 0.08) if mom6 > 0 else 0.0
        recent_high = max(hist[-36:])
        drawdown = 1.0 - hist[-1] / recent_high if recent_high > 0 else 0.0
        knife = clamp(drawdown - 0.10, 0.0, 0.25) if mom6 < 0 else 0.0
        return (1.6 * mom6 + 1.1 * mom18
                + 0.05 * eff * (1.0 if mom18 >= 0 else -1.0)
                + 0.9 * reversion
                - 1.4 * vol
                - 0.8 * knife)

    def regime_exposure(self):
        """How much of equity to invest, from the whole universe's tape."""
        mids, above, counted = [], 0, 0
        for symbol in self.symbols:
            r12 = self.ret(symbol, 12)
            if r12 is None:
                continue
            mids.append(r12)
            mean18 = self.mean(symbol, 18)
            if mean18:
                counted += 1
                if self.closes[symbol][-1] > mean18:
                    above += 1
        if not mids:
            return EXPOSURE_FLOOR
        breadth = above / counted if counted else 0.5
        exposure = 0.52 + 14.0 * median(mids) + 0.45 * (breadth - 0.5)
        exposure = clamp(exposure, EXPOSURE_FLOOR, EXPOSURE_CEIL)
        # Portfolio drawdown brake.
        if self.peak_equity > 0:
            dd = 1.0 - self.equity / self.peak_equity
            if dd > 0.18:
                exposure = min(exposure, 0.15)
            elif dd > 0.12:
                exposure *= 0.5
        return exposure

    def target_weights(self):
        scored = []
        for symbol in self.symbols:
            if self.seq < self.cooldown_until.get(symbol, -1):
                continue
            s = self.score(symbol)
            if s is not None:
                if symbol in self.positions:
                    s += INCUMBENT_BONUS
                scored.append((s, symbol))
        scored.sort(key=lambda x: (-x[0], x[1]))
        top = scored[:TOP_N]
        if not top:
            return {}
        exposure = self.regime_exposure()
        cap = self.caps["max_weight_bps"] / 10000.0
        # Shift scores positive so even the weakest of the top three gets a
        # slice, but stronger scores still get materially more.
        floor = min(s for s, _ in top)
        weights = {sym: (s - floor) + 0.02 for s, sym in top}
        total = sum(weights.values())
        return {sym: min(cap, exposure * w / total)
                for sym, w in weights.items()}

    # -- order construction ----------------------------------------------
    def sells_toward(self, targets):
        orders = []
        for symbol in sorted(self.positions):
            qty, _cost = self.positions[symbol]
            value = self.held_value(symbol)
            if value <= 0:
                continue
            target_value = targets.get(symbol, 0.0) * self.equity
            excess = value - target_value
            if excess <= WEIGHT_TOLERANCE * self.equity:
                continue
            sell_qty = qty if target_value <= 0 else int(qty * excess / value)
            if sell_qty > 0:
                orders.append(self.order("sell", symbol, "qty", sell_qty))
        return orders

    def buys_toward(self, targets):
        orders = []
        cash = self.cash
        cap_value = self.caps["max_weight_bps"] * self.equity // 10000
        for symbol in sorted(targets, key=lambda s: -targets[s]):
            want = int(targets[symbol] * self.equity) - self.held_value(symbol)
            room = cap_value - self.held_value(symbol)
            amount = min(want, room, cash)
            # Keep a sliver of cash back for fees / rounding at the fill.
            amount = int(amount * 0.995)
            if amount < self.min_notional:
                continue
            orders.append(self.order("buy", symbol, "notional_quote_units", amount))
            cash -= amount
        return orders

    def stop_losses(self):
        orders = []
        for symbol in sorted(self.positions):
            qty, cost = self.positions[symbol]
            value = self.held_value(symbol)
            if cost <= 0 or value <= 0:
                continue
            if value < (1.0 - STOP_LOSS) * cost and (self.ret(symbol, 6) or 0.0) < 0:
                orders.append(self.order("sell", symbol, "qty", qty))
                self.cooldown_until[symbol] = self.seq + STOP_COOLDOWN
        return orders

    # -- protocol ---------------------------------------------------------
    def on_batch(self, batch):
        self.seq = int(batch["seq"])
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.closes:
                self.latest[symbol] = bar
                self.closes[symbol].append(float(bar["c"]))
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
                          for p in account["positions"]}
        self.peak_equity = max(self.peak_equity, self.equity)

        if self.seq < self.warmup:
            return []                      # warm-up bar: history only
        history = max((len(h) for h in self.closes.values()), default=0)
        if history < FIRST_TRADE_HISTORY:
            return []

        # Buys queued behind yesterday's sells land first, with the
        # proceeds now sitting in cash.
        if self.pending_buys is not None:
            targets, self.pending_buys = self.pending_buys, None
            return self.buys_toward(targets)[: self.caps["max_orders_per_bar"]]

        stops = self.stop_losses()
        if stops:
            # Re-enter at the next rebalance, not on the stop bar itself.
            if self.next_rebalance is None or self.next_rebalance <= self.seq:
                self.next_rebalance = self.seq + 2
            return stops[: self.caps["max_orders_per_bar"]]

        if self.next_rebalance is None:
            self.next_rebalance = self.seq
        if self.seq < self.next_rebalance:
            return []
        self.next_rebalance = self.seq + REBALANCE_EVERY
        targets = self.target_weights()
        sells = self.sells_toward(targets)
        if sells:
            self.pending_buys = targets   # buys next bar, funded by sells
            return sells[: self.caps["max_orders_per_bar"]]
        return self.buys_toward(targets)[: self.caps["max_orders_per_bar"]]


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
            if msg.get("protocol") != PROTOCOL:
                raise SystemExit("unexpected protocol: %r" % (msg.get("protocol"),))
            bot = Tidepool(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": int(msg["seq"]),
                                  "orders": orders}, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unknown message type: %r" % (kind,))


if __name__ == "__main__":
    main()
