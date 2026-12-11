# Strategy: patient convex trend-following

## The problem the score sets

The score is `final BTC × (1 − worst drawdown)` over a 3-day window of 15-minute
candles (288 steps), trading ETH, SOL and RAY quoted in BTC. Every trade costs
0.3%, every trade must be at least 20% of total holdings, orders fill at the next
candle's open, and leftover positions are force-sold at the end. An entry with no
filled trade takes no prize.

Two consequences drive the design:

- **Churn is fatal.** The kit's momentum baseline (buy 20% on any up candle, sell
  on any down candle) makes 440 trades on the practice window and scores 0.62 —
  fees and whipsaw destroy it. Any viable bot trades a handful of times.
- **Drawdown is charged twice.** A dip from the equity peak cuts both the final
  BTC and the `(1 − D)` multiplier. In a window where alts bleed against BTC,
  the winning move is mostly to sit in BTC (score ≈ 0.997 after one eligibility
  round trip); in a window where alts run, committed trend exposure is what
  places. The bot therefore behaves like a convex option: near-cash by default,
  meaningfully invested only in a strong, persistent uptrend.

## How it decides

Per asset it keeps EMA(12) and EMA(48) of the BTC-quoted close (3h / 12h) and a
trend score `EMA12/EMA48 − 1`.

**Entry** (all must hold):
- trend score above a volatility-scaled bar: `0.008 + 1.0 × σ`, where σ is the
  standard deviation of the last 32 fifteen-minute returns — the move must be
  large relative to that asset's own noise (RAY is ~1.5× as volatile as ETH);
- the score has cleared that bar for **20 consecutive steps** (5 hours) — this
  persistence filter was the single most valuable component in simulation,
  removing most counter-trend fakeouts;
- the asset is the **leader** (strongest trend score of the three) and fewer than
  2 positions are open;
- equity is not more than 2% below its peak (no catching knives after damage);
- at least 24 closes seen (warmup), and 12 steps since the last exit in that asset.

First buy: 35% of holdings (30% for RAY). **Pyramiding**: one more 30% chunk if
the trend score stays above 0.007 and the position is at least 1.5% in profit —
winners get bigger, losers never do. Caps: 70% in one asset, 90% total.

**Exit** (any): trend score below −0.003, close 4.5% below the position's peak
close (trailing stop), or position value 4% below cost (hard stop). Exits sell
the whole position.

**Eligibility**: if no trade has filled by step 235, buy 20% ETH and sell it
12 steps later unless a real trend has taken over, so the entry always has at
least one filled trade.

The bot simulates its own ledger (BTC balance, quantities, pending orders and
their next-open fills) so buy sizes never exceed the BTC actually available.
It is fully deterministic — a pure function of the candle lines — and answers
every line, including malformed ones, with exactly one JSON decision.

## How the parameters were chosen

Not fitted to the practice path. The practice window (Dec 1–4) was an
alt-friendly regime (BTC −11% in USD; ETH/SOL/RAY +7–10% quoted in BTC), so
tuning on it alone would overfit to being long. Instead the bot was evaluated
on thousands of synthetic 288-step windows: demeaned block-bootstrap of the
practice returns (preserving cross-asset correlation) plus a random per-window
drift (common alt-vs-BTC drift σ=2%/day, idiosyncratic σ=1.5%/day), spanning
crash (−6%/day), flat, and moon (+6%/day) regimes. A first version (loose
entries, tight stops) bled ~2.5% in neutral windows; each structural change —
volatility-scaled entry bar, leader-only concentration, profit-gated pyramiding,
the 20-step persistence filter, the drawdown entry block — was kept only if it
improved the distribution across regimes on fresh seeds.

## Results (exact-rules replay)

Practice window: **score 1.0139** (final 1.0290 BTC, worst drawdown 1.47%,
3 trades, 0.24% total fees), vs hold 1.0000 (ineligible, no trade), momentum
baseline 0.6209, buy-and-hold ETH 100% 1.0689 (the practice window rewarded
being fully long from step 0, which no causal strategy can know).

Synthetic windows (means): fresh-seed regime mix 0.996 (median 0.995, p90
1.025); crash −6%/day 0.995; flat 0.986; moon +6%/day 1.077. A near-cash
variant averages 0.997 everywhere but never exceeds ~1.00; this bot gives up
~1% in flat chop for real upside capture when alts trend, which is the trade a
top-3 payout curve rewards.
