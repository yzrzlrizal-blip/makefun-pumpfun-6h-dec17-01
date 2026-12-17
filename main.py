"""Selective breakout scalper for the pump.fun 6H paper replay.

Protocol: the harness sends one hello line, then one batch per slot; each
batch carries that slot's events, fills, marks and account. We answer every
batch with a reply holding our orders for that slot (buys and sells).

What the dev window taught (v1 traded every momentum wiggle and bled fees):
pump.fun coins are negative-expectancy in bulk -- most spike, then bleed
back to their launch price, and the 2-slot fill latency plus ~1.25% curve
fees each way punish chasing. The least-bad entries were quality breakouts:
a coin already up at least 50% from launch, near its peak, with many
distinct buyers and real reserves behind it. So v2 trades rarely and
small, takes profit quickly, trails winners, stops losers at -10%, and
caps the total number of entries so a bad window cannot compound. A
small-stake second tier exists only to make sure the round-trip guardrail
(at least 20 coins) is met if quality breakouts are scarce. Deterministic:
no clock, no randomness, mint tie-breaks on every ranking.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Tier A: quality breakouts.
A_MIN_AGE = 100
A_MAX_AGE = 12_000
A_MIN_TRADES = 30
A_MIN_USERS = 25
A_MIN_REAL = 8 * SOL
A_MIN_RUN = 1.5
A_MAX_RUN = 6.0
A_OFF_PEAK = 0.95
A_STAKE = 120_000_000         # 0.12 SOL
A_STAKE_STRONG = 200_000_000  # 0.20 SOL when the breakout is stronger
A_MIN_STAKE = 30_000_000

# Tier B: small filler entries for the round-trip guardrail, later on.
B_START_SLOT = 15_000         # slots after the first batch
B_MAX_ENTRIES = 25
B_MIN_AGE = 100
B_MAX_AGE = 12_000
B_MIN_TRADES = 20
B_MIN_USERS = 15
B_MIN_REAL = 3 * SOL
B_MIN_RUN = 1.3
B_OFF_PEAK = 0.92
B_STAKE = 20_000_000          # 0.02 SOL

MAX_ENTRIES = 55
BUY_SLIPPAGE_BPS = 1000

# Exits, as ratios against average cost.
TAKE_PROFIT = 1.35
TRAIL_ARM = 1.12
TRAIL_GIVEBACK = 0.82
STOP_LOSS = 0.90
MAX_HOLD_SLOTS = 700
STALE_SLOTS = 900
SELL_SLIPPAGE_BPS = 1500


class Track:
    """What we remember about one mint across batches."""

    __slots__ = ("born", "first_price", "peak", "trades", "users",
                 "last_trade_slot", "entered", "entry_slot", "peak_since_entry")

    def __init__(self, slot, price):
        self.born = slot
        self.first_price = price
        self.peak = price
        self.trades = 0
        self.users = set()
        self.last_trade_slot = slot
        self.entered = False
        self.entry_slot = None
        self.peak_since_entry = 0.0


tracks = {}
first_slot = None
entries_made = 0
tier_b_made = 0


def curve_price(curve):
    """Lamports per token unit from the virtual reserves, or None."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def remember(state, batch):
    """Fold this batch's events into per-mint memory; return touched mints."""
    touched = []
    seen = set()
    for event in batch["events"]:
        mint = event["mint"]
        price = curve_price(state.curves.get(mint))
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
        if event["event"] == "TradeEvent":
            track.trades += 1
            track.last_trade_slot = batch["slot"]
            user = event.get("user")
            if user:
                track.users.add(user)
        if mint not in seen:
            seen.add(mint)
            touched.append(mint)
    return touched


def exit_orders(state, slot):
    """Sell orders for held positions whose exit rule fired this slot."""
    orders = []
    selling = {p.order["mint"] for p in state.pending.values()
               if p.order["side"] == "sell"}
    for mint in sorted(state.positions):
        if mint in selling:
            continue
        holding = state.positions[mint]
        price = curve_price(state.curves.get(mint))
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


def qualifies(track, curve, slot, tier):
    """Return (score, stake) if this mint passes the tier's gates, else None."""
    price = curve_price(curve)
    if price is None or track.first_price <= 0 or curve.complete:
        return None
    age = slot - track.born
    run = price / track.first_price
    if tier == "A":
        if not (A_MIN_AGE <= age <= A_MAX_AGE and track.trades >= A_MIN_TRADES
                and len(track.users) >= A_MIN_USERS
                and curve.real_quote_reserves >= A_MIN_REAL
                and A_MIN_RUN <= run <= A_MAX_RUN
                and price >= track.peak * A_OFF_PEAK):
            return None
        strong = len(track.users) >= 40 or run >= 2.5
        stake = A_STAKE_STRONG if strong else A_STAKE
        score = run + len(track.users) / 100.0
        return score, stake
    if not (B_MIN_AGE <= age <= B_MAX_AGE and track.trades >= B_MIN_TRADES
            and len(track.users) >= B_MIN_USERS
            and curve.real_quote_reserves >= B_MIN_REAL
            and B_MIN_RUN <= run <= A_MAX_RUN
            and price >= track.peak * B_OFF_PEAK):
        return None
    return run, B_STAKE


def on_batch(state, batch):
    global first_slot, entries_made, tier_b_made
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    touched = remember(state, batch)
    caps = state.hello["caps"]
    orders = exit_orders(state, slot)

    free_slots = caps["max_open_positions"] - state.committed_position_count()
    free_cash = state.free_cash_lamports()
    tx_fee = state.tx_fee_lamports()
    room = caps["max_orders_per_batch"] - len(orders)
    elapsed = slot - first_slot

    tiers = ["A"]
    if elapsed >= B_START_SLOT and tier_b_made < B_MAX_ENTRIES:
        tiers.append("B")
    for tier in tiers:
        if free_slots <= 0 or room <= 0 or entries_made >= MAX_ENTRIES:
            break
        candidates = []
        for mint in touched:
            track = tracks.get(mint)
            curve = state.curves.get(mint)
            if track is None or curve is None or track.entered:
                continue
            if mint in state.positions:
                continue
            got = qualifies(track, curve, slot, tier)
            if got is None:
                continue
            score, want = got
            stake = min(state.max_buy_lamports(mint), want)
            floor = A_MIN_STAKE if tier == "A" else B_STAKE
            if stake < floor:
                continue
            candidates.append((-score, mint, stake))
        candidates.sort()
        for _neg, mint, stake in candidates:
            if free_slots <= 0 or room <= 0 or entries_made >= MAX_ENTRIES:
                break
            if tier == "B" and tier_b_made >= B_MAX_ENTRIES:
                break
            if free_cash < stake + tx_fee:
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
            track.peak_since_entry = curve_price(state.curves.get(mint)) or 0.0
            entries_made += 1
            if tier == "B":
                tier_b_made += 1
            free_cash -= stake + tx_fee
            free_slots -= 1
            room -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
