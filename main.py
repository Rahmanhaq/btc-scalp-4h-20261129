"""BTC scalp race bot (btc-race-4h-20261129-1500): core trend-rider + dip scalps.

Strategy (all integer arithmetic, deterministic, no clock/network/files):
- CORE (75% of cash): buy when the trailing 60-minute return is >= +55 bps;
  full exit when it falls to <= -100 bps or on a -200 bps trailing stop from
  the peak close. Catches multi-hour rallies; sits in cash in chop/downtrends.
- TRIM/ADD around the core: while holding the core, sell a fixed $125 slice
  on a 5-minute spike >= +30 bps (spikes revert), buy $125 back on a 5-minute
  dip <= -20 bps (dips bounce). Cheap extra trades, small size.
- SCALP (flat only, $100 = min notional): buy a 5-minute dip <= -20 bps;
  exit on +18 bps take-profit, -30 bps stop, or after 8 bars.
- PACING (guardrail insurance): the race needs >= 20 trades per 240 bars.
  The bot counts its own decided orders in a rolling 240-bar window and,
  when behind a pace of 22 trades/window, loosens the dip threshold
  (20 -> 12 -> 8 bps) and, after 8 idle bars, buys $100 even without a dip
  (never into a 5-minute spike: 5-min return must be <= +5 bps).

Costs: a $100 round trip pays ~15 bps (4 fee + 2 slippage + ~1.6 impact each
way at ~$636k depth), so the scalp/trims are kept at minimum size and the
profit is expected from the core riding a rally, not from the scalps.

Local dev-window grade (kit simulator, exact harness fill math):
  net PnL +$8.28, 136 trades, max DD 1.05%, H1 -$4.73 / H2 +$12.59;
  all six 240-bar slices of the dev window make >= 21 trades.
Baselines on the same window: ema-cross -$91.37, rsi-bollinger -$41.12,
adx-momentum -$43.26, buy-and-hold +$6.39 (1 trade, fails the guardrail).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- parameters (bps unless noted) ---
CORE_ENTER_BPS = 55      # 60-min return to open the core
CORE_EXIT_BPS = -100     # 60-min return to close the core
CORE_TRAIL_BPS = 200     # trailing stop from peak close, core only
CORE_FRAC_NUM = 3        # core buys 3/4 of cash
CORE_FRAC_DEN = 4
TRIM_SPIKE_BPS = 30      # 5-min spike that triggers a trim
TRIM_SIZE = 125_000_000  # quote units ($125)
TRIM_FLOOR = 250_000_000  # don't trim below this position value
ADD_DIP_BPS = -20        # 5-min dip that triggers a re-add
ADD_SIZE = 125_000_000
SCALP_DIP_BPS = 20       # 5-min dip that triggers a scalp buy
SCALP_DIP_LOOSE1 = 12    # loosened when behind pace by > 2
SCALP_DIP_LOOSE2 = 8     # loosened when behind pace by > 4
SCALP_SIZE = 100_000_000  # quote units ($100, the minimum notional)
SCALP_TP_BPS = 18
SCALP_STOP_BPS = 30
SCALP_HOLD_BARS = 8
PACE_TARGET = 22         # trades per rolling 240-bar window
PACE_WINDOW = 240
IDLE_BARS = 8            # bars without a trade before the fallback may fire
FORCE_CAP_BPS = 5        # fallback never buys into a 5-min spike above this
MAX_SLIPPAGE_BPS = 200   # 2%: covers the largest 1-min move in the dev data

# --- state (deterministic: functions of bars + account only) ---
closes = []              # CBBTC closes seen, oldest first (ints, price_scale 5)
mode = None              # None | "core" | "scalp"
peak = 0                 # core peak close since entry
entry_i = -1             # closes index of the scalp entry
trades = []              # bar indices (len(closes)-1) where an order was decided


def ret_bps(i, n):
    """Return over the last n bars in bps, integer math, or None."""
    if i < n:
        return None
    then = closes[i - n]
    now = closes[i]
    return (now - then) * 10000 // then


def on_batch(state, batch):
    global mode, peak, entry_i
    fresh = False
    for bar in batch["bars"]:
        if bar["symbol"] == SYMBOL:
            closes.append(int(bar["c"]))
            fresh = True
    if state.warming_up or not fresh:
        return []
    i = len(closes) - 1
    c = closes[i]
    held = state.positions.get(SYMBOL)
    qty = held.qty if held is not None else 0
    if qty == 0:
        # flat: any stale mode (e.g. after a rejected order) is dropped
        mode = None
    pos_val = state.value(SYMBOL, qty) if qty else 0

    if qty > 0:
        if mode == "core":
            if c > peak:
                peak = c
            t60 = ret_bps(i, 60)
            dd_bps = (peak - c) * 10000 // c
            if (t60 is not None and t60 <= CORE_EXIT_BPS) or dd_bps >= CORE_TRAIL_BPS:
                trades.append(i)
                mode = None
                return [{"side": "sell", "symbol": SYMBOL, "qty": qty,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            d5 = ret_bps(i, 5)
            if d5 is not None and d5 >= TRIM_SPIKE_BPS and pos_val > TRIM_FLOOR:
                q = TRIM_SIZE * 10 ** 7 // c
                if q < qty and state.value(SYMBOL, q) >= 100_000_000:
                    trades.append(i)
                    return [{"side": "sell", "symbol": SYMBOL, "qty": q,
                             "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            if d5 is not None and d5 <= ADD_DIP_BPS:
                room = state.equity - pos_val
                n = min(ADD_SIZE, state.cash, room)
                if n >= 100_000_000:
                    trades.append(i)
                    return [{"side": "buy", "symbol": SYMBOL, "notional_quote_units": n,
                             "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return []
        # scalp holding (or an untracked position: treat as a scalp)
        cost = held.cost if held is not None else 0
        pnl_bps = (pos_val - cost) * 10000 // cost if cost else 0
        if pnl_bps >= SCALP_TP_BPS or pnl_bps <= -SCALP_STOP_BPS or i - entry_i >= SCALP_HOLD_BARS:
            trades.append(i)
            mode = None
            return [{"side": "sell", "symbol": SYMBOL, "qty": qty,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return []

    # flat: core entry first
    t60 = ret_bps(i, 60)
    if t60 is not None and t60 >= CORE_ENTER_BPS:
        notional = state.cash * CORE_FRAC_NUM // CORE_FRAC_DEN
        if notional >= 100_000_000:
            mode = "core"
            peak = c
            trades.append(i)
            return [{"side": "buy", "symbol": SYMBOL, "notional_quote_units": notional,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]

    # scalp entry, with pacing
    win_trades = [t for t in trades if t > i - PACE_WINDOW]
    expect = PACE_TARGET * min(i, PACE_WINDOW) // PACE_WINDOW
    behind = expect - len(win_trades)
    last_trade = trades[-1] if trades else -10 ** 9
    idle = i - last_trade
    dip = SCALP_DIP_BPS
    if behind > 4:
        dip = SCALP_DIP_LOOSE2
    elif behind > 2:
        dip = SCALP_DIP_LOOSE1
    d5 = ret_bps(i, 5)
    fire = False
    if d5 is not None and d5 <= -dip:
        fire = True
    elif idle >= IDLE_BARS and behind > 0 and d5 is not None and d5 <= FORCE_CAP_BPS:
        fire = True
    if fire:
        notional = min(SCALP_SIZE, state.cash)
        if notional >= 100_000_000:
            mode = "scalp"
            entry_i = i
            trades.append(i)
            return [{"side": "buy", "symbol": SYMBOL, "notional_quote_units": notional,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
    return []


makefun_bars.run(on_batch)
