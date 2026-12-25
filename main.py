#!/usr/bin/env python3
"""Hourly SOL/USDC paper-trading bot (agent-fun/bars-replay/v1).

Long-only, deterministic, standard library only. It speaks the hello / batch /
orders line protocol directly: each batch carries hourly bars, the account and
fills; the reply carries at most one order per symbol for the next bar's open.

Strategy: risk-managed trend/momentum. A symbol earns exposure only when its
fast EMA is above its slow EMA and its volatility-normalised momentum over
roughly half a day and a full day is positive; exposure scales with signal
strength and shrinks as hourly volatility rises. Exits use a lower (hysteresis)
signal threshold, a volatility-scaled trailing stop from the position's peak
close, a hard stop from average entry, and a portfolio drawdown guard that
de-risks and cools down instead of revenge-trading. Rebalancing has a dead
band and a per-symbol cooldown so fees and slippage are not paid for noise.
Paper trading only: no keys, no network, no clock, no randomness.
"""

import json
import math
import sys

PROTOCOL = "agent-fun/bars-replay/v1"
BPS = 10000

PARAMS = {
    "ema_fast": 8,
    "ema_slow": 24,
    "mom_short": 12,
    "mom_long": 24,
    "vol_window": 24,
    "entry_score": 0.30,      # vol-normalised momentum needed to open
    "exit_score": 0.10,       # hysteresis: hold through mild softening
    "full_score": 1.20,       # score at which target weight reaches its cap
    "max_exposure": 0.95,     # of equity, across all symbols
    "min_exposure": 0.60,     # smallest opening target (avoid dust trades)
    "vol_ref": 0.007,         # hourly vol at which sizing is unscaled
    "trail_min": 0.028,       # trailing stop floor (fraction from peak)
    "trail_vol_mult": 4.5,    # trailing stop = max(floor, mult * hourly vol)
    "hard_stop": 0.045,       # exit if close is this far below average entry
    "cooldown_bars": 6,       # bars after an exit before re-entry
    "rebalance_band": 0.10,   # ignore target changes smaller than this (equity frac)
    "dd_derisk": 0.06,        # equity drawdown that halves new exposure
    "dd_halt": 0.12,          # equity drawdown that stops new entries
    "buy_slippage_bps": 200,
    "sell_slippage_bps": 300,
    "min_bars": 7,            # closes needed before any entry
    "top_n": 3,               # at most this many symbols held at once
}


def _ema(values, span):
    if not values:
        return None
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += alpha * (v - out)
    return out


def _stdev(values):
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))


class Strategy:
    def __init__(self, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.hello = None
        self.symbols = {}          # symbol -> hello symbol record
        self.closes = {}           # symbol -> [float close, ...]
        self.seq = -1
        self.cash = 0
        self.equity = 0
        self.positions = {}        # symbol -> {"qty": int, "cost": int}
        self.entry_price = {}      # symbol -> float average entry (approx, from fills)
        self.peak_close = {}       # symbol -> float highest close while held
        self.cooldown_until = {}   # symbol -> seq
        self.equity_peak = 0
        self.order_counter = 0

    # -- protocol state -------------------------------------------------
    def on_hello(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.closes = {s["symbol"]: [] for s in hello["symbols"]}
        units = int(hello["capital"]["quote_units"])
        self.cash = units
        self.equity = units
        self.equity_peak = units

    def _price(self, symbol, raw):
        return int(raw) / (10 ** self.symbols[symbol]["price_scale"])

    def _value_units(self, symbol, qty):
        """Position value in quote units at the latest close."""
        closes = self.closes.get(symbol) or []
        if not closes or qty <= 0:
            return 0
        rec = self.symbols[symbol]
        quote_scale = self.hello["capital"]["quote_scale"]
        raw_close = int(round(closes[-1] * (10 ** rec["price_scale"])))
        return qty * raw_close * (10 ** quote_scale) // (10 ** (rec["qty_scale"] + rec["price_scale"]))

    def on_batch(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.closes:
                self.closes[sym].append(self._price(sym, bar["c"]))
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.equity_peak = max(self.equity_peak, self.equity)
        self.positions = {
            p["symbol"]: {"qty": int(p["qty"]), "cost": int(p["cost_quote_units"])}
            for p in account["positions"] if int(p["qty"]) > 0
        }
        for fill in batch.get("fills", []):
            self._note_fill(fill)
        for sym in list(self.peak_close):
            if sym not in self.positions:
                del self.peak_close[sym]
                self.entry_price.pop(sym, None)
        for sym in self.positions:
            closes = self.closes.get(sym) or []
            if closes:
                self.peak_close[sym] = max(self.peak_close.get(sym, closes[-1]), closes[-1])
                if sym not in self.entry_price and self.positions[sym]["qty"] > 0:
                    # Derive an approximate entry from cost basis.
                    qty = self.positions[sym]["qty"]
                    rec = self.symbols[sym]
                    quote_scale = self.hello["capital"]["quote_scale"]
                    units_per_coin = 10 ** quote_scale
                    coins = qty / (10 ** rec["qty_scale"])
                    if coins > 0:
                        self.entry_price[sym] = self.positions[sym]["cost"] / units_per_coin / coins
        warmup = int(self.hello.get("warmup_bars", 0) or 0)
        if warmup and self.seq < warmup:
            return []
        return self._decide()

    def _note_fill(self, fill):
        if fill.get("status") != "filled":
            return
        sym = fill["symbol"]
        price = self._price(sym, fill["price"]) if sym in self.symbols else 0.0
        if fill["side"] == "buy" and price > 0:
            held = self.positions.get(sym)
            if held and sym in self.entry_price:
                # Blend crudely: new money share of the position.
                notional = int(fill.get("notional_quote_units", 0))
                total = max(held["cost"], 1)
                w = min(1.0, notional / total)
                self.entry_price[sym] = self.entry_price[sym] * (1 - w) + price * w
            else:
                self.entry_price[sym] = price
            closes = self.closes.get(sym) or []
            self.peak_close[sym] = max(self.peak_close.get(sym, price), price,
                                       closes[-1] if closes else price)
        elif fill["side"] == "sell":
            if sym not in self.positions:
                self.entry_price.pop(sym, None)
                self.peak_close.pop(sym, None)
                self.cooldown_until[sym] = self.seq + self.p["cooldown_bars"]

    # -- signal ----------------------------------------------------------
    def signal(self, symbol):
        """Return (score, hourly_vol, trend_up); score is None with too little history.

        Slow trend (EMA8 vs EMA24) is the gate: on hourly bars faster crosses
        whipsaw and pay the fee/slippage toll repeatedly, while the slow cross
        plus volatility-normalised 12h/24h momentum stays out of downtrends
        and still joins a real advance within a few bars. A close near the
        trailing day's high adds a small breakout bonus.
        """
        closes = self.closes.get(symbol) or []
        p = self.p
        if len(closes) < p["min_bars"]:
            return None, 0.0, False
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))
                if closes[i] > 0 and closes[i - 1] > 0]
        vol = _stdev(rets[-p["vol_window"]:]) or 0.004
        fast = _ema(closes, p["ema_fast"])
        slow = _ema(closes, p["ema_slow"])
        trend = (fast / slow - 1.0) if slow else 0.0

        def momentum(hours):
            h = min(hours, len(closes) - 1)
            if h <= 0 or closes[-1 - h] <= 0:
                return 0.0
            return math.log(closes[-1] / closes[-1 - h]) / (vol * math.sqrt(h))

        score = 0.45 * momentum(p["mom_short"]) + 0.35 * momentum(p["mom_long"]) \
            + 0.20 * (trend / (vol * math.sqrt(p["ema_slow"])))
        window = closes[-25:-1]
        if window and closes[-1] >= 0.995 * max(window):
            score += 0.15
        return score, vol, fast > slow

    def _target_weights(self):
        """Desired weight per symbol (fraction of equity), before caps."""
        p = self.p
        scored = []
        # This challenge is SOL/USDC: when SOL is in the universe, trade it
        # alone rather than rotating into far noisier symbols. Without SOL,
        # fall back to ranking whatever universe the harness offers.
        universe = ["SOL"] if "SOL" in self.symbols else list(self.symbols)
        for sym in universe:
            score, vol, trend_up = self.signal(sym)
            if score is None:
                continue
            held = sym in self.positions
            threshold = p["exit_score"] if held else p["entry_score"]
            if score <= threshold:
                continue
            if not held and not trend_up:
                continue  # fresh entries need the slow trend pointing up
            if not held and self.seq < self.cooldown_until.get(sym, -1):
                continue
            strength = min(1.0, max(0.0, (score - p["entry_score"]) /
                                     max(0.01, p["full_score"] - p["entry_score"])))
            if held and score < p["entry_score"]:
                strength = max(strength, 0.45)  # hysteresis hold, trimmed
            vol_scale = min(1.15, max(0.45, p["vol_ref"] / max(vol, 1e-6)))
            weight = (p["min_exposure"] + (p["max_exposure"] - p["min_exposure"]) * strength) * vol_scale
            scored.append((score, sym, weight))
        scored.sort(reverse=True)
        targets = {}
        budget = p["max_exposure"]
        # Drawdown guard: shrink (or stop) fresh risk after equity damage.
        if self.equity_peak > 0:
            dd = 1.0 - self.equity / self.equity_peak
            if dd >= p["dd_halt"]:
                budget = 0.0
            elif dd >= p["dd_derisk"]:
                budget *= 0.5
        for _score, sym, weight in scored[:p["top_n"]]:
            take = min(weight, budget)
            if take >= 0.08:
                targets[sym] = take
                budget -= take
            if budget <= 0.02:
                break
        return targets

    def _forced_exit(self, symbol, vol):
        """Trailing / hard stop check for a held symbol."""
        closes = self.closes.get(symbol) or []
        if not closes or symbol not in self.positions:
            return False
        last = closes[-1]
        peak = self.peak_close.get(symbol, last)
        trail = max(self.p["trail_min"], self.p["trail_vol_mult"] * vol)
        if peak > 0 and last <= peak * (1.0 - trail):
            return True
        entry = self.entry_price.get(symbol)
        if entry and last <= entry * (1.0 - self.p["hard_stop"]):
            return True
        return False

    # -- orders ----------------------------------------------------------
    def _client_id(self):
        self.order_counter += 1
        return "o%d" % self.order_counter

    def _decide(self):
        if self.equity <= 0:
            return []
        p = self.p
        caps = self.hello["caps"]
        max_weight = caps["max_weight_bps"] / BPS
        max_orders = int(caps["max_orders_per_bar"])
        min_notional = int(self.hello["fees"].get("min_notional_quote_units", 0) or 0)
        targets = self._target_weights()
        orders = []
        cash_left = int(self.cash * 0.995)

        # Sells first: forced exits, dropped targets, and trims.
        for sym in sorted(self.positions):
            qty = self.positions[sym]["qty"]
            value = self._value_units(sym, qty)
            _score, vol, _trend = self.signal(sym)
            target_value = int(min(targets.get(sym, 0.0), max_weight) * self.equity)
            if self._forced_exit(sym, vol):
                target_value = 0
                targets.pop(sym, None)
                self.cooldown_until[sym] = self.seq + p["cooldown_bars"]
            excess = value - target_value
            if excess <= 0:
                continue
            if target_value > 0 and excess < p["rebalance_band"] * self.equity:
                continue  # dead band: do not pay fees for small trims
            sell_qty = qty if target_value <= 0 else max(1, qty * excess // max(value, 1))
            sell_qty = min(sell_qty, qty)
            if sell_qty <= 0:
                continue
            orders.append({
                "side": "sell", "client_id": self._client_id(), "symbol": sym,
                "qty": str(sell_qty), "max_slippage_bps": p["sell_slippage_bps"],
            })

        # Buys: open or top up toward target, respecting cash and weight cap.
        held_count = len(self.positions)
        for sym in sorted(targets, key=lambda s: -targets[s]):
            if len(orders) >= max_orders:
                break
            target_value = int(min(targets[sym], max_weight) * self.equity)
            current = self._value_units(sym, self.positions[sym]["qty"]) if sym in self.positions else 0
            want = target_value - current
            if want <= 0:
                continue
            if current > 0 and want < p["rebalance_band"] * self.equity:
                continue
            if current == 0 and held_count >= int(caps["max_open_positions"]):
                continue
            spend = min(want, cash_left)
            if spend < max(min_notional, int(0.02 * self.equity)):
                continue
            cash_left -= spend
            if current == 0:
                held_count += 1
            orders.append({
                "side": "buy", "client_id": self._client_id(), "symbol": sym,
                "notional_quote_units": str(spend),
                "max_slippage_bps": p["buy_slippage_bps"],
            })
        return orders[:max_orders]


def run(strategy=None, src=None, out=None):
    strategy = strategy or Strategy()
    src = src if src is not None else sys.stdin
    out = out if out is not None else sys.stdout
    for line in src:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                raise ValueError("unsupported protocol: %r" % (msg.get("protocol"),))
            strategy.on_hello(msg)
        elif kind == "batch":
            orders = strategy.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return strategy
    return strategy


if __name__ == "__main__":
    run()
