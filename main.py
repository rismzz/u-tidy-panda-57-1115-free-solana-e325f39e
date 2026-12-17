"""Tidy Panda hourly-bars bot: staged entry, half-day exposure ladder.

The final window is 72 hourly bars, no warm-up, long-only, and the bar to
beat is equal-weight buy-and-hold. Backtests on the kit dev window (plus its
sign-flipped mirror, a muted copy, a drift-added copy and rolling 72-bar
slices) showed fast rotation whipsaws: hourly Solana alts mean-revert enough
that 4-8 bar rebalancing paid more in fees and bad re-entries than it saved,
and recovery overrides that jumped back in on a strong 6h bounce also lost.

So this bot holds the universe itself, near equal weight with a mild tilt
toward 12h relative strength, and only resets total exposure every 12 bars
from the equal-weight index's 12h momentum: full in a flat/up tape, about
half in a soft tape, 30% in a clear slide, 15% in a rout. Entry is staged:
88% at the first bar, topped up at bar 6 only if the first 6h were not a
slide, so an opening crash is not bought at full size. A name down more
than 4% over 12h is kept at 60% weight, one down 12%+ over 24h at 30%.
Sell proceeds cannot fund buys in the same reply, so the bar after a
selling rebalance runs a buy-only top-up toward the same target. As
guardrail insurance, an equity drawdown past 9% from peak forces a one-off
halving between checks (at most once a day); it never fired in the dev
backtests, where max drawdown stayed near 4-5%, far under the 25% cap.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

USDC = 1_000_000
MAX_SLIP_BPS = 250
CHECK_EVERY = 12
INIT_EXPOSURE = 0.88
FULL_EXPOSURE = 0.985
CAP_WEIGHT = 0.235
BUY_BAND = 0.015
SELL_BAND = 0.03
MIN_TRADE = 100 * USDC
TILT = 1.5
DD_HALVE = 0.09

closes = {}
pending_target = None
peak_equity = 0
last_halve = -100


def momentum(series, lag):
    if len(series) <= lag or series[-1 - lag] <= 0:
        return None
    return series[-1] / series[-1 - lag] - 1.0


def exposure_for(seq, index_mom12, index_mom6, breadth6):
    if seq < 6:
        return INIT_EXPOSURE
    if seq < 12:
        return FULL_EXPOSURE if index_mom6 > -0.01 else INIT_EXPOSURE
    if index_mom12 > 0:
        exposure = FULL_EXPOSURE
    elif index_mom12 > -0.01:
        exposure = 0.55
    elif index_mom12 > -0.02:
        exposure = 0.30
    else:
        exposure = 0.15
    if breadth6 <= 2 / 7 and index_mom6 < 0:
        exposure = min(exposure, 0.45)
    return exposure


def target_dollars(state, symbols):
    moms6 = {s: momentum(closes[s], 6) for s in symbols}
    moms12 = {s: momentum(closes[s], 12) for s in symbols}
    known6 = [m for m in moms6.values() if m is not None]
    known12 = [m for m in moms12.values() if m is not None]
    index6 = sum(known6) / len(known6) if known6 else 0.0
    index12 = sum(known12) / len(known12) if known12 else 0.0
    breadth6 = (sum(1 for m in moms6.values() if m is not None and m > 0)
                / len(symbols)) if known6 else 1.0
    exposure = exposure_for(state.seq, index12, index6, breadth6)

    weights = {}
    for s in symbols:
        rel = (moms12[s] - index12) if moms12[s] is not None else 0.0
        w = max(0.5, min(1.7, 1.0 + TILT * rel))
        if moms12[s] is not None and moms12[s] < -0.04:
            w *= 0.6
        mom24 = momentum(closes[s], 24)
        if mom24 is not None and mom24 < -0.12:
            w *= 0.3
        weights[s] = w
    total = sum(weights.values()) or 1.0
    return {s: min(exposure * weights[s] / total, CAP_WEIGHT) * state.equity
            for s in symbols}


def held_value(state, symbol):
    held = state.positions.get(symbol)
    return state.value(symbol, held.qty) if held and held.qty > 0 else 0


def buy_orders(state, symbols, target):
    orders, cash = [], state.cash
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    for s in symbols:
        gap = target.get(s, 0) - held_value(state, s)
        if gap <= max(BUY_BAND * state.equity, MIN_TRADE):
            continue
        spend = int(min(gap, cash * 0.995, state.weight_room(s)))
        if spend >= max(MIN_TRADE, min_notional):
            orders.append({"side": "buy", "symbol": s,
                           "notional_quote_units": spend,
                           "max_slippage_bps": MAX_SLIP_BPS})
            cash -= spend
    return orders


def on_batch(state, batch):
    global pending_target, peak_equity, last_halve
    for bar in batch["bars"]:
        closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
    if state.warming_up:
        return []
    symbols = [s["symbol"] for s in state.hello["symbols"]
               if state.close(s["symbol"]) is not None and closes.get(s["symbol"])]
    if not symbols or state.equity <= 0:
        return []
    seq = state.seq
    peak_equity = max(peak_equity, state.equity)

    if pending_target is not None and seq % CHECK_EVERY != 0:
        target, pending_target = pending_target, None
        return buy_orders(state, symbols, target)

    invested = sum(held_value(state, s) for s in symbols)
    if (peak_equity and state.equity < peak_equity * (1 - DD_HALVE)
            and invested > 0.4 * state.equity and seq - last_halve >= 24
            and seq % CHECK_EVERY != 0):
        last_halve = seq
        return [{"side": "sell", "symbol": s, "qty": p.qty // 2,
                 "max_slippage_bps": MAX_SLIP_BPS}
                for s, p in sorted(state.positions.items()) if p.qty // 2 > 0]

    if seq % CHECK_EVERY != 0 and seq != 6:
        return []

    target = target_dollars(state, symbols)
    orders = []
    if seq % CHECK_EVERY == 0:
        for s in symbols:
            held = state.positions.get(s)
            if not held or held.qty <= 0:
                continue
            value = held_value(state, s)
            excess = value - target.get(s, 0)
            if excess > max(SELL_BAND * state.equity, MIN_TRADE):
                frac = min(1.0, excess / value) if value > 0 else 1.0
                qty = held.qty if frac > 0.92 else int(held.qty * frac)
                if qty > 0:
                    orders.append({"side": "sell", "symbol": s, "qty": qty,
                                   "max_slippage_bps": MAX_SLIP_BPS})
    buys = buy_orders(state, symbols, target)
    if orders:
        pending_target = target
    return (orders + buys)[: state.hello["caps"]["max_orders_per_bar"]]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
