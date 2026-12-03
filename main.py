"""Selective mean-reversion bot for agent-fun/bars-replay/v1 (Variant B).

Long-only mean reversion against a slow close average, sized per asset.
Entries require a dip that clears both a z-score band and a minimum bps gap
so the ~42 bps round-trip cost can be overcome. A falling-reference filter,
two-loss pause, quiet-range gate and one-bar spike gate keep activity
selective. Exits favour recovery to the reference (not a tight take-profit),
with a holding cap, trailing giveback and hard stop as backstops.
"""

from __future__ import annotations

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

BPS = 10_000
MAX_SLIPPAGE_BPS = 300
MIN_SLICE_QUOTE = 50_000_000
VOL_BARS = 60
RANGE_BARS = 60
TREND_LOOKBACK = 120
TREND_MAX_DROP_BPS = 100
LOSS_STREAK_PAUSE = 2
SPIKE_MULT = 3.5

# Measured on the kit's frozen 24h window: NVDAX mean-reversion paid;
# QQQX/SPYX rarely clear the round-trip; TSLAX sleeve was net red. Trade
# NVDAX (with a deep-dip pyramid) and a strict TSLAX sleeve only.
ASSET = {
    "NVDAX": {
        "ref": 180,
        "z": 2.1,
        "min_dip_bps": 68,
        "weight_bps": 3200,
        "max_hold": 45,
        "trail_bps": 65,
        "quiet_bps": 48,
        "exit_ref_bps": 4,
        "stop_bps": 100,
        "enabled": True,
        "pyramid": True,
    },
    "QQQX": {
        "ref": 260,
        "z": 1.55,
        "min_dip_bps": 36,
        "weight_bps": 2200,
        "max_hold": 70,
        "trail_bps": 45,
        "quiet_bps": 28,
        "exit_ref_bps": 8,
        "stop_bps": 110,
        "enabled": False,
        "pyramid": False,
    },
    "SPYX": {
        "ref": 300,
        "z": 1.4,
        "min_dip_bps": 30,
        "weight_bps": 1500,
        "max_hold": 80,
        "trail_bps": 35,
        "quiet_bps": 20,
        "exit_ref_bps": 10,
        "stop_bps": 100,
        "enabled": False,
        "pyramid": False,
    },
    "TSLAX": {
        "ref": 180,
        "z": 2.4,
        "min_dip_bps": 90,
        "weight_bps": 1800,
        "max_hold": 40,
        "trail_bps": 60,
        "quiet_bps": 55,
        "exit_ref_bps": 5,
        "stop_bps": 110,
        "enabled": True,
        "pyramid": False,
    },
}


class Book:
    __slots__ = (
        "closes",
        "entry_seq",
        "entry_cost",
        "peak",
        "loss_streak",
        "paused",
        "buy_notional_pending",
        "adds",
    )

    def __init__(self):
        self.closes = []
        self.entry_seq = None
        self.entry_cost = 0
        self.peak = 0
        self.loss_streak = 0
        self.paused = False
        self.buy_notional_pending = 0
        self.adds = 0


books = {}


def _book(symbol):
    b = books.get(symbol)
    if b is None:
        books[symbol] = b = Book()
    return b


def _mean(xs):
    return sum(xs) / len(xs)


def _stdev(xs):
    n = len(xs)
    if n < 2:
        return 0.0
    m = _mean(xs)
    return math.sqrt(sum((x - m) * (x - m) for x in xs) / n)


def _ref_ma(closes, ref_n):
    if len(closes) < ref_n:
        return None
    return _mean(closes[-ref_n:])


def _vol(closes):
    if len(closes) < VOL_BARS + 1:
        return None
    window = closes[-(VOL_BARS + 1) :]
    rets = []
    for i in range(1, len(window)):
        prev = window[i - 1]
        if prev <= 0:
            return None
        rets.append((window[i] - prev) / prev)
    return _stdev(rets)


def _range_bps(closes):
    if len(closes) < RANGE_BARS:
        return None
    w = closes[-RANGE_BARS:]
    lo = min(w)
    if lo <= 0:
        return None
    return (max(w) - lo) * BPS / lo


def _trend_drop_bps(closes, ref_n, lookback=None):
    lookback = TREND_LOOKBACK if lookback is None else lookback
    if len(closes) < ref_n + 30:
        return 0.0
    look = min(lookback, len(closes) - ref_n)
    if look < 20:
        return 0.0
    now = _mean(closes[-ref_n:])
    then = _mean(closes[-(ref_n + look) : -look])
    if then <= 0:
        return 0.0
    return (then - now) * BPS / then


def _ref_rising(closes, ref_n):
    if len(closes) < ref_n + 20:
        return True
    return _mean(closes[-ref_n:]) > _mean(closes[-(ref_n + 20) : -20])


def _note_fills(batch):
    for fill in batch.get("fills") or []:
        if fill.get("status") != "filled":
            continue
        symbol = fill["symbol"]
        b = _book(symbol)
        notional = int(fill["notional_quote_units"])
        fee = int(fill["fee_quote_units"])
        if fill["side"] == "buy":
            b.buy_notional_pending += notional
            b.entry_cost += notional
        else:
            proceeds = notional - fee
            cost = b.entry_cost if b.entry_cost > 0 else b.buy_notional_pending
            if proceeds - cost < 0:
                b.loss_streak += 1
                if b.loss_streak >= LOSS_STREAK_PAUSE:
                    b.paused = True
            else:
                b.loss_streak = 0
                b.paused = False
            b.entry_cost = 0
            b.buy_notional_pending = 0
            b.entry_seq = None
            b.peak = 0
            b.adds = 0


def _push_bar(bar):
    symbol = bar["symbol"]
    cfg = ASSET.get(symbol)
    b = _book(symbol)
    close = int(bar["c"])
    b.closes.append(float(close))
    ref_n = cfg["ref"] if cfg else 180
    keep = ref_n + TREND_LOOKBACK + 5
    if len(b.closes) > keep:
        b.closes = b.closes[-keep:]
    if b.peak > 0 and close > b.peak:
        b.peak = close


def _should_exit(state, symbol, b, close, ref, cfg):
    if b.entry_seq is None:
        return False
    if state.seq - b.entry_seq >= cfg["max_hold"]:
        return True
    if ref is not None and close >= ref * (1.0 + cfg["exit_ref_bps"] / BPS):
        return True
    if b.peak > 0 and (b.peak - close) * BPS / b.peak >= cfg["trail_bps"]:
        return True
    held = state.positions.get(symbol)
    if held is not None and held.cost > 0:
        value = state.value(symbol, held.qty)
        if value * BPS < held.cost * (BPS - cfg["stop_bps"]):
            return True
    return False


def _should_enter(symbol, b, close, ref, vol, cfg):
    if ref is None or vol is None or ref <= 0:
        return False
    if b.paused:
        if not _ref_rising(b.closes, cfg["ref"]):
            return False
        b.paused = False
        b.loss_streak = 0
    if _trend_drop_bps(b.closes, cfg["ref"]) > TREND_MAX_DROP_BPS:
        return False
    # Faster knife check: reject when the ref itself has slipped hard recently.
    if _trend_drop_bps(b.closes, cfg["ref"], lookback=60) > 45:
        return False
    rng = _range_bps(b.closes)
    if rng is None or rng < cfg["quiet_bps"]:
        return False
    if len(b.closes) >= 2:
        prev = b.closes[-2]
        if prev > 0 and abs(close - prev) / prev > SPIKE_MULT * max(vol, 1e-9):
            return False
    dip = (ref - close) / ref
    return dip >= max(cfg["z"] * vol, cfg["min_dip_bps"] / BPS)


def on_hello(state):
    _ = int(state.hello["seed"])


def on_batch(state, batch):
    _note_fills(batch)
    if state.warming_up:
        for bar in batch["bars"]:
            _push_bar(bar)
        return []

    fresh = set()
    for bar in batch["bars"]:
        _push_bar(bar)
        fresh.add(bar["symbol"])

    caps = state.hello["caps"]
    fees = state.hello["fees"]
    min_notional = int(fees["min_notional_quote_units"])
    max_orders = caps["max_orders_per_bar"]
    max_positions = caps["max_open_positions"]
    max_weight = caps["max_weight_bps"]

    sells = []
    new_entries = []
    add_ons = []

    for symbol in [s["symbol"] for s in state.hello["symbols"]]:
        if symbol not in fresh:
            continue
        cfg = ASSET.get(symbol)
        if cfg is None or not cfg.get("enabled", True):
            continue
        b = _book(symbol)
        close = state.close(symbol)
        if close is None:
            continue
        ref = _ref_ma(b.closes, cfg["ref"])
        vol = _vol(b.closes)
        held = state.positions.get(symbol)

        if held is not None and held.qty > 0:
            if b.entry_seq is None:
                b.entry_seq = state.seq
                b.peak = close
                if b.entry_cost <= 0:
                    b.entry_cost = held.cost
            if close > b.peak:
                b.peak = close
            if _should_exit(state, symbol, b, float(close), ref, cfg):
                sells.append(
                    {
                        "side": "sell",
                        "symbol": symbol,
                        "qty": held.qty,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                )
                continue
            # At most one pyramid add, and only while not clearly underwater.
            if cfg.get("pyramid") and b.adds < 1 and ref is not None and vol is not None and ref > 0:
                value = state.value(symbol, held.qty)
                if held.cost > 0 and value * BPS >= held.cost * (BPS - 20):
                    dip = (ref - float(close)) / ref
                    deep = max(cfg["z"] * vol + 0.0020, (cfg["min_dip_bps"] + 30) / BPS)
                    if dip >= deep and state.weight_room(symbol) >= MIN_SLICE_QUOTE:
                        add_ons.append(symbol)
            continue

        if _should_enter(symbol, b, float(close), ref, vol, cfg):
            new_entries.append(symbol)

    orders = []
    for o in sells:
        if len(orders) >= max_orders:
            break
        orders.append(o)

    room = max_positions - len(state.positions)
    cash = state.cash
    equity = state.equity

    def _buy(symbol, fraction):
        nonlocal cash, room
        if len(orders) >= max_orders or cash <= 0:
            return False
        cfg = ASSET[symbol]
        cap = min(cfg["weight_bps"], max_weight) * equity // BPS
        slice_amt = min(int(cap * fraction), state.weight_room(symbol), cash)
        if slice_amt < max(min_notional, MIN_SLICE_QUOTE):
            return False
        orders.append(
            {
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": int(slice_amt),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }
        )
        cash -= int(slice_amt)
        return True

    for symbol in new_entries:
        if room <= 0:
            break
        if _buy(symbol, 0.70):
            room -= 1
            b = _book(symbol)
            b.entry_seq = state.seq
            b.peak = state.close(symbol) or 0
            b.entry_cost = 0

    for symbol in add_ons:
        if _buy(symbol, 0.35):
            _book(symbol).adds += 1

    return orders


makefun_bars.run(on_batch, on_hello=on_hello)
