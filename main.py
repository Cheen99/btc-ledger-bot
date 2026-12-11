#!/usr/bin/env python3
"""BTC Ledger bot: trend-following allocation across ETH/SOL/RAY quoted in BTC.

Protocol (agent-fun/btc-ledger/v1): one JSON candle line in on stdin, exactly one
JSON decision line out on stdout, flushed, until stdin closes.
  in : {"asset":"ETH","t":<close ms>,"open":"…","high":"…","low":"…","close":"…","volume":"0"}
       prices are decimal integer strings in pBTC (10^-12 BTC) per whole unit.
  out: {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}
       N a whole number 20..100, percent of total holdings.

Strategy (see STRATEGY.md): stay in BTC almost all the time; commit only to a
strong, persistent, volatility-clearing uptrend in the leading asset. Per asset an
EMA(12)/EMA(48) trend score must clear a volatility-scaled bar for 20 consecutive
15-minute steps before a first buy of 30-35% of holdings; a second 30% chunk
pyramids in only while the position is profitable and the trend stays strong (max
2 positions, 70% per asset, 90% total). Exits are a trend break, a 4.5% trailing
stop, or a 4% hard stop; entries are blocked while equity sits >2% below its peak.
The score is final BTC x (1 - worst drawdown) and every trade costs 0.3%, so the
bot trades a handful of times per window at most and protects equity peaks. If no
trade has filled by step 235 it makes one small round trip so the entry is
prize-eligible. Fully deterministic: the decision is a pure function of the lines
seen. Parameters were chosen on block-bootstrap/regime simulations of the practice
window, not fitted to its path (see STRATEGY.md).
"""

import json
import sys

STEP_MS = 15 * 60_000
HOLD = {"action": "hold"}

# --- strategy parameters (15-minute steps; 96 steps = 1 day) ---
EMA_FAST = 12           # 3h
EMA_SLOW = 48           # 12h
WARMUP_STEPS = 24       # no entries before this many closes for the asset
ENTRY_SCORE = 0.008     # ema_fast/ema_slow - 1 needed to enter (plus vol term)
ADD_SCORE = 0.007       # trend score needed to pyramid a second chunk
EXIT_SCORE = -0.003     # trend score below which a position is closed
TRAIL_STOP = 0.045      # close this far below the position's peak close -> exit
HARD_STOP = 0.04        # position value this far below its cost -> exit
COOLDOWN_STEPS = 12     # steps after an exit before re-entering the same asset
FIRST_CHUNK = {"ETH": 35, "SOL": 35, "RAY": 30}   # pct of holdings, first buy
ADD_CHUNK = 30                                     # pct of holdings, pyramid buy
ASSET_CAP = 0.70        # max weight of one asset (fraction of holdings)
TOTAL_CAP = 0.90        # max total invested weight
FALLBACK_STEP = 235     # if nothing has traded by here, force one small round trip
FALLBACK_HOLD_STEPS = 12


class AssetState:
    __slots__ = ("closes", "ema_fast", "ema_slow", "ema_gate", "qty", "cost", "peak_close",
                 "pending", "last_exit_step", "entered_step", "score", "recent",
                 "above_bar")

    def __init__(self):
        self.closes = 0
        self.ema_fast = None
        self.ema_slow = None
        self.ema_gate = None
        self.qty = 0.0            # units held (float; ledger itself is exact integers)
        self.cost = 0.0           # BTC spent acquiring the current position (incl. fee effect)
        self.peak_close = 0.0     # highest close since entry, for the trailing stop
        self.pending = None       # (side, pct, spend_or_qty, decided_t)
        self.last_exit_step = -10 ** 9
        self.entered_step = -10 ** 9
        self.score = 0.0          # latest trend score, for leader comparison
        self.recent = []          # last closes, for the volatility estimate
        self.above_bar = 0        # consecutive steps the score cleared the entry bar


DEFAULTS = {
    "ema_fast": EMA_FAST, "ema_slow": EMA_SLOW, "ema_gate": 64,
    "warmup": WARMUP_STEPS, "entry_score": ENTRY_SCORE, "add_score": ADD_SCORE,
    "exit_score": EXIT_SCORE, "trail_stop": TRAIL_STOP, "hard_stop": HARD_STOP,
    "cooldown": COOLDOWN_STEPS, "first_chunk": dict(FIRST_CHUNK),
    "add_chunk": ADD_CHUNK, "asset_cap": ASSET_CAP, "total_cap": TOTAL_CAP,
    "gate_min": -1.0,   # enter only if close/ema_gate - 1 > gate_min (-1 disables)
    "leader_only": True,       # enter only the asset with the strongest trend score
    "max_positions": 2,        # max simultaneous positions
    "add_min_profit": 0.015,   # pyramid only if position value > cost*(1+this)
    "vol_mult": 1.0,           # entry threshold += vol_mult * recent 15m volatility
    "dd_block": 0.02,          # block entries while equity is this far below its peak
    "breadth_min": 1,          # enter only if at least this many assets trend up
    "confirm_steps": 20,       # trend score must clear the entry bar this many steps running
}


class Bot:
    def __init__(self, params=None):
        self.p = dict(DEFAULTS)
        if params:
            self.p.update(params)
        self.assets = {}
        self.btc = 1.0            # BTC balance (starts at 1)
        self.latest_close = {}
        self.step = -1            # index of current step (distinct t values seen)
        self.current_t = None
        self.trades_filled = 0
        self.fallback_step = None  # step at which the eligibility buy was decided
        self.equity_peak = 1.0

    # -- ledger -------------------------------------------------------------
    def equity(self):
        e = self.btc
        for a, st in self.assets.items():
            if st.qty > 0 and a in self.latest_close:
                e += st.qty * self.latest_close[a]
        return e

    def invested_weight(self):
        e = self.equity()
        if e <= 0:
            return 0.0
        return sum(st.qty * self.latest_close.get(a, 0.0)
                   for a, st in self.assets.items()) / e

    def pending_buy_spend(self):
        return sum(p[2] for st in self.assets.values()
                   if st.pending and st.pending[0] == "buy"
                   for p in [st.pending])

    def apply_pending(self, asset, st, t, open_p):
        """Apply this asset's pending order if it fills at this candle's open."""
        if st.pending is None:
            return
        side, pct, amt, decided_t = st.pending
        st.pending = None
        if t != decided_t + STEP_MS:
            return  # asset had no candle at the next step: order rejected
        if side == "buy":
            qty = amt * 0.997 / open_p
            if qty <= 0:
                return
            self.btc -= amt
            if st.qty <= 0:
                st.cost = 0.0
                st.peak_close = open_p
                st.entered_step = self.step
            st.qty += qty
            st.cost += amt
            self.trades_filled += 1
        else:
            qty = min(amt, st.qty)
            if qty <= 0:
                return
            self.btc += qty * open_p * 0.997
            st.qty -= qty
            if st.qty <= 1e-15:
                st.qty = 0.0
                st.cost = 0.0
                st.last_exit_step = self.step
            self.trades_filled += 1

    # -- decision ------------------------------------------------------------
    def decide(self, line):
        try:
            c = json.loads(line) if isinstance(line, str) else line
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        asset, t = c.get("asset"), c.get("t")
        if not isinstance(asset, str) or type(t) is not int:
            return HOLD
        try:
            open_p = int(c["open"]) / 1e12
            close_p = int(c["close"]) / 1e12
        except (KeyError, TypeError, ValueError):
            return HOLD
        if open_p <= 0 or close_p <= 0:
            return HOLD

        if t != self.current_t:
            self.current_t = t
            self.step += 1
        st = self.assets.setdefault(asset, AssetState())
        self.apply_pending(asset, st, t, open_p)
        self.latest_close[asset] = close_p

        # indicators
        st.closes += 1
        kf = 2.0 / (self.p['ema_fast'] + 1)
        ks = 2.0 / (self.p['ema_slow'] + 1)
        st.ema_fast = close_p if st.ema_fast is None else st.ema_fast + kf * (close_p - st.ema_fast)
        st.ema_slow = close_p if st.ema_slow is None else st.ema_slow + ks * (close_p - st.ema_slow)
        kg = 2.0 / (self.p['ema_gate'] + 1)
        st.ema_gate = close_p if st.ema_gate is None else st.ema_gate + kg * (close_p - st.ema_gate)
        score = st.ema_fast / st.ema_slow - 1.0
        st.score = score
        st.recent.append(close_p)
        if len(st.recent) > 33:
            st.recent.pop(0)
        if st.qty > 0:
            st.peak_close = max(st.peak_close, close_p)

        e = self.equity()
        self.equity_peak = max(self.equity_peak, e)
        weight = (st.qty * close_p / e) if e > 0 else 0.0

        # volatility-scaled entry bar: demand a move large vs recent noise
        entry_bar = self.p['entry_score']
        if self.p['vol_mult'] > 0 and len(st.recent) >= 17:
            rets = [st.recent[i] / st.recent[i - 1] - 1.0
                    for i in range(1, len(st.recent))]
            mean = sum(rets) / len(rets)
            vol = (sum((r - mean) ** 2 for r in rets) / len(rets)) ** 0.5
            entry_bar += self.p['vol_mult'] * vol
        st.above_bar = st.above_bar + 1 if score > entry_bar else 0

        # --- exits first: protect the equity peak (drawdown is scored) ---
        if st.qty > 0 and st.pending is None:
            pos_value = st.qty * close_p
            trend_break = score < self.p['exit_score']
            trail_break = close_p < st.peak_close * (1.0 - self.p['trail_stop'])
            hard_break = st.cost > 0 and pos_value < st.cost * (1.0 - self.p['hard_stop'])
            fallback_done = (self.fallback_step is not None
                             and self.step - self.fallback_step >= FALLBACK_HOLD_STEPS
                             and score <= self.p['entry_score'])
            if trend_break or trail_break or hard_break or fallback_done:
                st.pending = ("sell", 100, st.qty, t)
                return {"action": "sell", "pct": 100}

        # --- entries / pyramiding ---
        if st.pending is None and st.closes >= self.p['warmup']:
            cooled = self.step - st.last_exit_step > self.p['cooldown']
            is_leader = all(score >= other.score
                            for name, other in self.assets.items() if name != asset)
            breadth = sum(1 for other in self.assets.values() if other.score > 0)
            n_positions = sum(1 for other in self.assets.values() if other.qty > 0)
            dd_now = 1.0 - e / self.equity_peak if self.equity_peak > 0 else 0.0
            want = 0
            if (st.qty <= 0 and cooled and score > entry_bar
                    and st.above_bar >= self.p['confirm_steps']
                    and breadth >= self.p['breadth_min']
                    and close_p > st.ema_slow and close_p / st.ema_gate - 1.0 > self.p['gate_min']
                    and (is_leader or not self.p['leader_only'])
                    and n_positions < self.p['max_positions']
                    and dd_now < self.p['dd_block']):
                want = self.p['first_chunk'].get(asset, 20)
            elif (st.qty > 0 and score > self.p['add_score'] and weight < self.p['asset_cap'] - 0.10
                    and self.step - st.entered_step >= 8
                    and st.qty * close_p > st.cost * (1.0 + self.p['add_min_profit'])):
                want = self.p['add_chunk']
            if want:
                # respect caps and the BTC actually available to spend
                room_total = self.p['total_cap'] - self.invested_weight()
                want = min(want, int(room_total * 100))
                avail_pct = int((self.btc - self.pending_buy_spend()) / e * 100) if e > 0 else 0
                want = min(want, avail_pct)
                if want >= 20:
                    spend = e * want / 100.0
                    st.pending = ("buy", want, spend, t)
                    return {"action": "buy", "pct": want}

        # --- eligibility fallback: one small round trip if nothing ever traded ---
        if (self.trades_filled == 0 and self.fallback_step is None
                and self.step >= FALLBACK_STEP and asset == "ETH" and st.pending is None):
            avail_pct = int((self.btc - self.pending_buy_spend()) / e * 100) if e > 0 else 0
            if avail_pct >= 20:
                self.fallback_step = self.step
                st.pending = ("buy", 20, e * 0.20, t)
                return {"action": "buy", "pct": 20}

        return HOLD


def main():
    bot = Bot()
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
