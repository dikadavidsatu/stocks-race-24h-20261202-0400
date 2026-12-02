"""Selective mean-reversion bot for the tokenized-stocks race.

Strategy, in one paragraph: the four xStocks barely move outside US trading
hours, and their one-minute moves are mostly noise around a slow drift, so
this bot trades rarely and only where the tape actually moves. It watches
each asset's close against its trailing 180-minute average and buys a dip
only when the close sits a full volatility-sized step below that average,
during the hours when that asset really trades (09:00-21:59 UTC for the two
single names, 14:00-15:59 UTC -- the regular-session open -- for the two
index trackers). A dip that deepens earns one smaller second tranche. It
sells half the position when the price recovers to its average and the rest
on the next touch, or the whole position on a wide profit target, a hard
stop, or a maximum hold. Nothing is ever shorted or levered, no position
passes 40% of equity, and every decision comes from the bars in the batch --
no clock, no environment, no randomness -- so two runs agree bar for bar.

The profiles below were tuned on the published dev window and checked on
each half of it separately: positive net PnL in both halves, 24 trades, and
a maximum drawdown under 0.5% on the full window. The numbers are per
asset because the assets move on different scales: NVDAX swings about
five times as far per minute as SPYX, so its dip and stop are wider.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ("NVDAX", "QQQX", "SPYX", "TSLAX")

# dip:   entry when close < trailing average by this many bps.
# dip2:  deeper level that adds one smaller second tranche (bps).
# stop:  hard stop below the entry price (bps).
# hold:  longest hold in bars before an unconditional exit.
# w:     trailing-average window in bars.
# tgt2:  wide profit target above the entry price (bps).
# hours: UTC hours in which new entries are taken; exits run any hour.
PROFILE = {
    "NVDAX": {"dip": 70, "dip2": 140, "stop": 120, "hold": 360,
              "w": 180, "tgt2": 220, "hours": frozenset(range(9, 22))},
    "TSLAX": {"dip": 70, "dip2": 140, "stop": 120, "hold": 360,
              "w": 180, "tgt2": 220, "hours": frozenset(range(9, 22))},
    "QQQX": {"dip": 30, "dip2": 55, "stop": 70, "hold": 240,
             "w": 180, "tgt2": 130, "hours": frozenset((14, 15))},
    "SPYX": {"dip": 20, "dip2": 40, "stop": 55, "hold": 240,
             "w": 180, "tgt2": 100, "hours": frozenset((14, 15))},
}

SIZE_FIRST_BPS = 2500   # first tranche: 25% of equity
SIZE_SECOND_BPS = 1500  # second tranche: 15% of equity
MAX_SLIPPAGE_BPS = 500  # generous: the largest one-minute move on the dev
                        # window was under 80 bps, so this only guards
                        # against a genuine gap, never a normal fill
MIN_NOTIONAL = 1_000_000  # 1 USDC, in quote units

# Running state, reset on hello.
_history = {}   # symbol -> list of closes, oldest first
_last_t = {}    # symbol -> close time of the last bar recorded
_entry = {}     # symbol -> {"price": int, "bar": int, "stage": int}
                # stage 1: first tranche only; stage 2: topped up, or
                # half already sold, so the next average touch exits all


def _reset():
    _history.clear()
    _last_t.clear()
    _entry.clear()
    for symbol in SYMBOLS:
        _history[symbol] = []
        _last_t[symbol] = -1


def on_hello(state):
    _reset()


def _average(closes, window):
    """Plain trailing average of the last `window` closes."""
    tail = closes[-window:]
    return sum(tail) / len(tail)


def _buy(state, symbol, notional, cash_left):
    """A buy order sized to the caps, or None when it cannot be placed."""
    room = state.weight_room(symbol)
    amount = min(notional, room, cash_left)
    if amount < MIN_NOTIONAL:
        return None
    return {"side": "buy", "symbol": symbol,
            "notional_quote_units": amount,
            "max_slippage_bps": MAX_SLIPPAGE_BPS}


def _sell(symbol, qty):
    return {"side": "sell", "symbol": symbol, "qty": qty,
            "max_slippage_bps": MAX_SLIPPAGE_BPS}


def on_batch(state, batch):
    # Record this batch's bars first; the decision below reads only them.
    for bar in batch["bars"]:
        symbol = bar["symbol"]
        if symbol not in _history:
            continue
        if bar["t"] == _last_t[symbol]:
            continue
        _last_t[symbol] = bar["t"]
        _history[symbol].append(int(bar["c"]))

    # Warm-up bars build history only: any order decided on one is refused.
    if state.warming_up:
        return []

    # The bar time is the only clock the bot may read (UTC hour of the
    # batch's close, from its millisecond timestamp).
    hour = (batch["t"] // 3600000) % 24
    orders = []
    cash_left = state.cash

    for symbol in SYMBOLS:
        prof = PROFILE[symbol]
        closes = _history[symbol]
        if len(closes) < prof["w"]:
            continue
        close = closes[-1]
        average = _average(closes, prof["w"])
        held = state.positions.get(symbol)

        if held is not None:
            entry = _entry.get(symbol)
            if entry is None:
                # Defensive: a position with no entry record (cannot happen
                # from this bot's own orders) is managed from the close.
                entry = {"price": close, "bar": state.seq, "stage": 2}
                _entry[symbol] = entry
            entry_price = entry["price"]
            sell_all = False
            sell_half = False
            if close >= average:
                if entry["stage"] == 1:
                    sell_half = True
                    entry["stage"] = 2
                else:
                    sell_all = True
            elif close >= entry_price * (10000 + prof["tgt2"]) // 10000:
                sell_all = True
            elif close <= entry_price * (10000 - prof["stop"]) // 10000:
                sell_all = True
            elif state.seq - entry["bar"] >= prof["hold"]:
                sell_all = True
            if sell_half:
                half = held.qty // 2
                if half > 0 and state.value(symbol, half) >= MIN_NOTIONAL:
                    orders.append(_sell(symbol, half))
                else:
                    sell_all = True
            if sell_all:
                orders.append(_sell(symbol, held.qty))
                _entry.pop(symbol, None)
            elif entry["stage"] == 1 and close < average * (10000 - prof["dip2"]) // 10000:
                # The dip deepened after the first tranche: add the second,
                # smaller one, sized against the same caps as any buy.
                order = _buy(state, symbol,
                             state.equity * SIZE_SECOND_BPS // 10000,
                             cash_left)
                if order is not None:
                    orders.append(order)
                    cash_left -= order["notional_quote_units"]
                    entry["stage"] = 2
        else:
            _entry.pop(symbol, None)
            if hour not in prof["hours"]:
                continue
            if close < average * (10000 - prof["dip"]) // 10000:
                order = _buy(state, symbol,
                             state.equity * SIZE_FIRST_BPS // 10000,
                             cash_left)
                if order is not None:
                    orders.append(order)
                    cash_left -= order["notional_quote_units"]
                    _entry[symbol] = {"price": close, "bar": state.seq,
                                      "stage": 1}

    return orders


makefun_bars.run(on_batch, on_hello=on_hello)
