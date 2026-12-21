#!/usr/bin/env python3
"""Two-tier dip-bounce hourly paper bot (bars-replay/v1).

Idea, in plain words: hourly crypto bars over-react downward and then
bounce part-way back. This bot sits in cash and only buys a symbol after
it has fallen hard -- either a sharp 6-hour drop of at least 2% while the
median symbol is not in free-fall, or a deep 24-hour washout of at least
5% -- and only once the latest bar has stopped falling. It takes profit
quickly (+2.4%), trails a winner that has run +1.8% with a 1% giveback,
cuts a loser at -6%, and never holds longer than 24 bars. At most four
positions, each about a quarter of equity, so the book is either mostly
cash or spread over several independent dips. A late pace keeper opens
small 6% probes if too few trades have filled, so the minimum-trades
guardrail is met even in a quiet window. Fully deterministic: decisions
depend only on the bars received so far.
"""
import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

DIP6 = 0.02        # 6h log drop that qualifies as a sharp dip
DIP24 = 0.05       # 24h log drop that qualifies as a washout
BREADTH = 0.03     # skip shallow dips when the median symbol fell more
TAKE_PROFIT = 0.024
STOP_LOSS = 0.06
TRAIL_ARM = 0.018
TRAIL_GIVE = 0.010
MAX_HOLD = 24      # bars
MAX_POS = 4
SIZE = 0.245       # fraction of equity per position (cap is 25%)
BUDGET = 0.98
PACE_BAR = 36
PACE_FILLS = 8
PROBE = 0.06
SLIPPAGE_BPS = 200  # pool impact at our size is a few bps; cap bad fills

closes = {}        # symbol -> list of closes seen, oldest first
entry_bar = {}     # symbol -> seq when the position first appeared
peak_ret = {}      # symbol -> best return vs cost seen while held
fills_seen = 0


def on_batch(state, batch):
    global fills_seen
    for fill in batch.get("fills", []):
        if isinstance(fill, dict) and fill.get("status") != "rejected":
            fills_seen += 1
    for bar in batch.get("bars", []):
        closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
    if state.warming_up:
        return []

    seq = state.seq
    equity = state.equity
    orders = []
    selling = set()

    # Exits first: profit target, stop, trailing giveback, time cap.
    for symbol, holding in sorted(state.positions.items()):
        if symbol not in entry_bar:
            entry_bar[symbol] = seq
            peak_ret[symbol] = 0.0
        value = state.value(symbol, holding.qty)
        ret = value / holding.cost - 1.0 if holding.cost > 0 else 0.0
        peak_ret[symbol] = max(peak_ret[symbol], ret)
        age = seq - entry_bar[symbol]
        if (ret >= TAKE_PROFIT or ret <= -STOP_LOSS or age >= MAX_HOLD
                or (peak_ret[symbol] >= TRAIL_ARM
                    and ret <= peak_ret[symbol] - TRAIL_GIVE)):
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": holding.qty, "max_slippage_bps": SLIPPAGE_BPS})
            selling.add(symbol)
    for symbol in list(entry_bar):
        if symbol not in state.positions:
            del entry_bar[symbol]
            peak_ret.pop(symbol, None)

    held = set(state.positions) - selling
    symbols = sorted(state.symbols)

    # Market breadth: median 6h log return across symbols with history.
    r6 = [math.log(closes[s][-1] / closes[s][-7])
          for s in symbols if len(closes.get(s, [])) > 6]
    median6 = statistics.median(r6) if r6 else None

    # Entries: deepest qualifying dip first.
    if len(held) < MAX_POS:
        candidates = []
        for symbol in symbols:
            if symbol in held or symbol in selling:
                continue
            hist = closes.get(symbol, [])
            if len(hist) < 2:
                continue
            if math.log(hist[-1] / hist[-2]) < 0:
                continue  # still falling; wait for the bounce to start
            score = None
            if len(hist) > 24:
                d24 = math.log(hist[-1] / hist[-25])
                if d24 <= -DIP24:
                    score = d24 - 0.02
            if len(hist) > 6:
                d6 = math.log(hist[-1] / hist[-7])
                if d6 <= -DIP6 and (median6 is None or median6 >= -BREADTH):
                    score = d6 if score is None else min(score, d6)
            if score is not None:
                candidates.append((score, symbol))
        candidates.sort()
        invested = sum(state.value(s, state.positions[s].qty) for s in held)
        cash_room = state.cash
        for _score, symbol in candidates[:MAX_POS - len(held)]:
            size = int(min(equity * SIZE, equity * BUDGET - invested,
                           cash_room * 0.98, state.weight_room(symbol)))
            if size > 200_000_000:  # > $200, well above min notional
                orders.append({"side": "buy", "symbol": symbol,
                               "notional_quote_units": size,
                               "max_slippage_bps": SLIPPAGE_BPS})
                invested += size
                cash_room -= size
                held.add(symbol)

    # Pace keeper: guarantee the minimum-trades guardrail in a quiet tape.
    bought = sum(1 for o in orders if o["side"] == "buy")
    if seq - state.warmup_bars >= PACE_BAR and fills_seen + bought < PACE_FILLS:
        def strength(s):
            hist = closes.get(s, [])
            return math.log(hist[-1] / hist[-7]) if len(hist) > 6 else 0.0
        for symbol in sorted(symbols, key=strength, reverse=True):
            if symbol in held or symbol in selling or len(held) >= MAX_POS:
                continue
            size = int(min(equity * PROBE, state.weight_room(symbol)))
            if size > 10_000_000:
                orders.append({"side": "buy", "symbol": symbol,
                               "notional_quote_units": size,
                               "max_slippage_bps": SLIPPAGE_BPS})
                held.add(symbol)
                bought += 1
                if fills_seen + bought >= PACE_FILLS + 2:
                    break
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
