"""Momentum scalper for the pump.fun 6H paper replay.

Protocol: the harness sends one hello line, then one batch per slot; each
batch carries that slot's events, fills, marks and account. We answer every
batch with a reply holding our orders for that slot (buys and sells).

Idea, from looking at the dev window: most fresh coins spike early and then
bleed back toward their launch price, so this bot only buys young coins that
are already moving up on real buy flow, and it leaves fast -- a hard take
profit, a trailing stop once a position has run, a stop loss, and a time
stop. It never re-enters a coin, which also spreads round trips over many
distinct mints. Everything is deterministic: no clock, no randomness, and
candidates are ranked with a mint tie-break so orders never depend on dict
iteration luck.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Entry gates.
MIN_AGE_SLOTS = 15            # let a coin print a few trades first
MAX_AGE_SLOTS = 4500          # only young coins; old ones mostly bleed
MIN_TRADES = 12
MIN_REAL_RESERVE = 2 * SOL    # size cap is 1% of real reserve: >= 0.02 SOL
MIN_RUN = 1.12                # price vs launch price
MAX_RUN = 2.40                # too late past this; chasing tops loses
MIN_BUY_SHARE = 0.60          # share of traded SOL that was buys
MAX_OFF_PEAK = 0.88           # skip coins already 12% off their peak
MAX_STAKE = 350_000_000       # 0.35 SOL per position at most
MIN_STAKE = 20_000_000        # 0.02 SOL; keeps round trips over the 0.01 bar
BUY_SLIPPAGE_BPS = 800

# Exit rules, as ratios against average cost.
TAKE_PROFIT = 1.45
TRAIL_ARM = 1.18              # trailing stop arms after +18%
TRAIL_GIVEBACK = 0.86         # sell 14% below the peak once armed
STOP_LOSS = 0.84
MAX_HOLD_SLOTS = 6000
STALE_SLOTS = 2500            # no trades this long and not winning: leave
SELL_SLIPPAGE_BPS = 1200


class Track:
    """What we remember about one mint across batches."""

    __slots__ = ("born", "first_price", "peak", "trades", "buy_sol",
                 "sell_sol", "last_trade_slot", "entered", "entry_slot",
                 "peak_since_entry", "history")

    def __init__(self, slot, price):
        self.born = slot
        self.first_price = price
        self.peak = price
        self.trades = 0
        self.buy_sol = 0
        self.sell_sol = 0
        self.last_trade_slot = slot
        self.entered = False
        self.entry_slot = None
        self.peak_since_entry = 0.0
        self.history = [(slot, price)]


tracks = {}


def curve_price(curve):
    """Lamports per token unit from the virtual reserves, or None."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def remember(state, batch):
    """Fold this batch's events into our per-mint memory; return touched mints."""
    touched = []
    seen = set()
    for event in batch["events"]:
        mint = event["mint"]
        curve = state.curves.get(mint)
        price = curve_price(curve)
        track = tracks.get(mint)
        if track is None:
            if price is None:
                continue
            track = Track(batch["slot"], price)
            tracks[mint] = track
        if price is not None:
            if track.first_price <= 0:
                track.first_price = price
            track.peak = max(track.peak, price)
            if not track.history or track.history[-1][0] != batch["slot"]:
                track.history.append((batch["slot"], price))
                if len(track.history) > 240:
                    del track.history[:120]
            else:
                track.history[-1] = (batch["slot"], price)
        if event["event"] == "TradeEvent":
            track.trades += 1
            track.last_trade_slot = batch["slot"]
            amount = int(event.get("sol_amount") or 0)
            if event.get("is_buy"):
                track.buy_sol += amount
            else:
                track.sell_sol += amount
        if mint not in seen:
            seen.add(mint)
            touched.append(mint)
    return touched


def price_ago(track, slot, back):
    """Price at or before slot-back from the sampled history, else the oldest."""
    target = slot - back
    chosen = track.history[0][1]
    for at, price in track.history:
        if at > target:
            break
        chosen = price
    return chosen


def pending_sells(state):
    return {p.order["mint"] for p in state.pending.values()
            if p.order["side"] == "sell"}


def exit_orders(state, slot):
    """Sell orders for held positions whose exit rule fired this slot."""
    orders = []
    selling = pending_sells(state)
    for mint in sorted(state.positions):
        if mint in selling:
            continue
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        price = curve_price(curve)
        if price is None or holding.token_amount <= 0 or holding.cost_lamports <= 0:
            continue
        track = tracks.get(mint)
        cost_price = holding.cost_lamports / holding.token_amount
        ratio = price / cost_price
        if track is not None:
            track.peak_since_entry = max(track.peak_since_entry, price)
            held = slot - (track.entry_slot or slot)
            quiet = slot - track.last_trade_slot
        else:
            held = 0
            quiet = 0
        peak_ratio = (track.peak_since_entry / cost_price) if track else ratio
        leave = (
            ratio >= TAKE_PROFIT
            or (peak_ratio >= TRAIL_ARM and track is not None
                and price <= track.peak_since_entry * TRAIL_GIVEBACK)
            or ratio <= STOP_LOSS
            or held >= MAX_HOLD_SLOTS
            or (quiet >= STALE_SLOTS and ratio < 1.05)
        )
        if leave:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
    return orders


def entry_candidates(state, slot, touched):
    """Rank touched mints that pass every entry gate, best first."""
    scored = []
    for mint in touched:
        track = tracks.get(mint)
        curve = state.curves.get(mint)
        if track is None or curve is None or curve.complete or track.entered:
            continue
        if mint in state.positions:
            continue
        age = slot - track.born
        if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
            continue
        if track.trades < MIN_TRADES:
            continue
        if curve.real_quote_reserves < MIN_REAL_RESERVE:
            continue
        price = curve_price(curve)
        if price is None or track.first_price <= 0:
            continue
        run = price / track.first_price
        if run < MIN_RUN or run > MAX_RUN:
            continue
        if price < track.peak * MAX_OFF_PEAK:
            continue
        total = track.buy_sol + track.sell_sol
        buy_share = (track.buy_sol / total) if total > 0 else 0.0
        if buy_share < MIN_BUY_SHARE:
            continue
        momentum = price / price_ago(track, slot, 300)
        if momentum < 1.02:
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_STAKE:
            continue
        score = (momentum - 1.0) * 2.0 + (buy_share - 0.5) + min(run - 1.0, 1.0) * 0.25
        scored.append((-score, mint, cap))
    scored.sort()
    return scored


def on_batch(state, batch):
    slot = batch["slot"]
    touched = remember(state, batch)
    caps = state.hello["caps"]
    orders = exit_orders(state, slot)

    free_slots = caps["max_open_positions"] - state.committed_position_count()
    free_cash = state.free_cash_lamports()
    tx_fee = state.tx_fee_lamports()
    room = caps["max_orders_per_batch"] - len(orders)
    if free_slots > 0 and room > 0:
        for _neg_score, mint, cap in entry_candidates(state, slot, touched):
            if free_slots <= 0 or room <= 0:
                break
            stake = min(cap, MAX_STAKE)
            if stake < MIN_STAKE or free_cash < stake + tx_fee:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": stake,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            track = tracks[mint]
            track.entered = True
            track.entry_slot = slot
            price = curve_price(state.curves.get(mint)) or 0.0
            track.peak_since_entry = price
            free_cash -= stake + tx_fee
            free_slots -= 1
            room -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
