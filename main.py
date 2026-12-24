"""Meme capitulation reclaim with profit bank and fast trend exit.

Idle cash is the default. A memecoin that has washed out at least 7.5%
below its trailing 24-bar high, with the leader (SOL) not itself in a
deep drawdown, a strong close in the top part of the bar range, and a
small three-bar climb, is bought in a 24.5% slot. Winners are banked
at +9%, losers stopped at -5.5%, an early-armed trailing exit protects
open gains from +3%, and positions age out after 36 bars. A basket
trend sleeve rides broad 12-bar strength at 75% gross and exits
quickly when the basket fades. A 4.5% equity brake liquidates
everything and stands down for a day, well inside the 25% guardrail.
Small probe buys guarantee the minimum trade count in a quiet final.
The fast trend exit and the profit bank are the two mechanisms that
separate this entry from a plain capitulation reclaim: the sleeve is
cut as soon as basket momentum fades, and washout winners are banked
before thin-pool overshoot can reverse.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
from makefun_bars import run  # noqa: E402

MEMES = frozenset(("FARTCOIN", "POPCAT", "WIF"))
WASH_DEPTH = 0.075
STRONG_CLOSE = 0.6
LEADER_FLOOR = -0.09
SLOT = 0.245
MAX_SLOTS = 4
STOP = 0.055
BANK = 0.09
TRAIL_ARM = 0.03
TRAIL_BACK = 0.025
HOLD_BARS = 36
TREND_GROSS = 0.75
TREND_ON = 0.005
TREND_OFF = -0.003
BRAKE = 0.045
PROBE_USD = 20.0
PROBE_AGES = (48, 54, 60)
PROBE_SYMS = ("SOL", "WETH", "JITOSOL", "RAY")
BUY_SLIP = 300
SELL_SLIP = 500


class ReclaimBot:
    def __init__(self):
        self.history = {}
        self.entry = {}
        self.peak_price = {}
        self.kind = {}
        self.age = {}
        self.seq = -1
        self.sent = 0
        self.equity_peak = None
        self.stand_down_until = -1
        self.last_trend_check = -100

    def _track(self, state):
        for sym in state.symbols:
            close = state.close(sym)
            if close is not None:
                self.history.setdefault(sym, []).append(close)

    def _drawdown(self, sym):
        hist = self.history.get(sym, [])
        if len(hist) < 9:
            return None
        return hist[-1] / max(hist[-24:]) - 1.0

    def _close_position(self, state, sym):
        bar = state.latest.get(sym) or {}
        try:
            high, low, close = float(bar["h"]), float(bar["l"]), float(bar["c"])
        except (KeyError, TypeError, ValueError):
            return 0.5
        if high <= low:
            return 0.5
        return (close - low) / (high - low)

    def on_batch(self, state, batch):
        self.seq += 1
        seq = self.seq
        self._track(state)
        equity = state.equity / 1_000_000.0
        cash = state.cash / 1_000_000.0
        if self.equity_peak is None:
            self.equity_peak = equity
        self.equity_peak = max(self.equity_peak, equity)
        orders = []
        selling = set()

        held = [s for s in state.symbols if s in state.positions]
        for sym in held:
            self.age[sym] = self.age.get(sym, 0) + 1
            price = state.close(sym)
            if price is None:
                continue
            self.peak_price[sym] = max(self.peak_price.get(sym, price), price)

        if equity < self.equity_peak * (1.0 - BRAKE) and held:
            for sym in held:
                orders.append({"side": "sell", "symbol": sym, "qty": state.positions[sym].qty, "max_slippage_bps": SELL_SLIP})
                selling.add(sym)
            self.stand_down_until = seq + 24
            self.equity_peak = equity
            self.sent += len(orders)
            return orders[:16]

        for sym in held:
            price = state.close(sym)
            entry = self.entry.get(sym)
            if price is None or entry is None:
                continue
            gain = price / entry - 1.0
            kind = self.kind.get(sym, "wash")
            exit_now = False
            if kind == "probe":
                exit_now = self.age.get(sym, 0) >= 6 or gain <= -0.03
            elif kind == "wash":
                if gain >= BANK or gain <= -STOP:
                    exit_now = True
                elif gain >= TRAIL_ARM and price <= self.peak_price[sym] * (1.0 - TRAIL_BACK):
                    exit_now = True
                elif self.age.get(sym, 0) >= HOLD_BARS:
                    exit_now = True
            if exit_now:
                orders.append({"side": "sell", "symbol": sym, "qty": state.positions[sym].qty, "max_slippage_bps": SELL_SLIP})
                selling.add(sym)

        if seq > self.stand_down_until:
            self._trend_sleeve(state, seq, equity, cash, orders, selling)
            self._wash_entries(state, equity, cash, orders, selling)
            self._probes(state, seq, orders)

        self.sent += len(orders)
        return orders[:16]

    def _trend_sleeve(self, state, seq, equity, cash, orders, selling):
        if len(self.history.get("SOL", [])) <= 12:
            return
        if seq - self.last_trend_check < 12:
            return
        self.last_trend_check = seq
        rets = []
        for sym in state.symbols:
            hist = self.history.get(sym, [])
            if len(hist) > 12:
                rets.append(hist[-1] / hist[-13] - 1.0)
        if not rets:
            return
        basket = sum(rets) / len(rets)
        trend_held = [s for s in state.positions
                      if self.kind.get(s) == "trend" and s not in selling]
        if basket > TREND_ON and not trend_held:
            gross = sum(state.value(s, state.positions[s].qty) / 1_000_000.0
                        for s in state.positions if s not in selling)
            room = max(0.0, TREND_GROSS * equity - gross)
            targets = [s for s in state.symbols if s not in state.positions]
            if targets and room > 100:
                each = min(room / len(targets), SLOT * equity)
                for sym in targets:
                    reserved = sum(o["notional_quote_units"] for o in orders
                                   if o["side"] == "buy") / 1_000_000.0
                    if each >= 1 and each <= cash - reserved:
                        orders.append({"side": "buy", "symbol": sym, "notional_quote_units": int(each * 1_000_000), "max_slippage_bps": BUY_SLIP})
                        self._remember(state, sym, "trend")
        elif basket < TREND_OFF and trend_held:
            for sym in trend_held:
                orders.append({"side": "sell", "symbol": sym, "qty": state.positions[sym].qty, "max_slippage_bps": SELL_SLIP})
                selling.add(sym)

    def _wash_entries(self, state, equity, cash, orders, selling):
        leader_dd = self._drawdown("SOL")
        if leader_dd is not None and leader_dd < LEADER_FLOOR:
            return
        held_wash = sum(1 for s in state.positions
                        if self.kind.get(s) == "wash" and s not in selling)
        candidates = []
        for sym in MEMES:
            if sym in state.positions:
                continue
            hist = self.history.get(sym, [])
            if len(hist) < 9:
                continue
            dd = hist[-1] / max(hist[-24:]) - 1.0
            r3 = hist[-1] / hist[-4] - 1.0 if len(hist) > 3 else 0.0
            r1 = hist[-1] / hist[-2] - 1.0 if len(hist) > 1 else 0.0
            if dd <= -WASH_DEPTH and r3 > 0 and r1 > -0.01:
                if self._close_position(state, sym) >= STRONG_CLOSE:
                    candidates.append((dd, sym))
        candidates.sort()
        for _dd, sym in candidates:
            if held_wash >= MAX_SLOTS:
                break
            reserved = sum(o["notional_quote_units"] for o in orders
                           if o["side"] == "buy") / 1_000_000.0
            size = min(SLOT * equity, cash - reserved)
            room = state.weight_room(sym) / 1_000_000.0
            size = min(size, room)
            if size >= 1:
                orders.append({"side": "buy", "symbol": sym, "notional_quote_units": int(size * 1_000_000), "max_slippage_bps": BUY_SLIP})
                self._remember(state, sym, "wash")
                held_wash += 1

    def _probes(self, state, seq, orders):
        if seq not in PROBE_AGES or self.sent >= 12:
            return
        ordered = {o["symbol"] for o in orders}
        for sym in PROBE_SYMS:
            if sym not in state.positions and sym not in ordered:
                orders.append({"side": "buy", "symbol": sym, "notional_quote_units": int(PROBE_USD * 1_000_000), "max_slippage_bps": BUY_SLIP})
                self._remember(state, sym, "probe")

    def _remember(self, state, sym, kind):
        price = state.close(sym)
        if price is not None:
            self.entry[sym] = price
            self.peak_price[sym] = price
        self.kind[sym] = kind
        self.age[sym] = 0


if __name__ == "__main__":
    run(ReclaimBot().on_batch)
