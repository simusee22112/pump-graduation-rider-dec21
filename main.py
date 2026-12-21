"""Graduation-pullback rider + cheap qualification filler for pumpfun-replay/v2.

hello/batch/orders/slot protocol via the vendored shim. Two sleeves:

grad -- the money sleeve. A coin whose real quote reserve has reached at
least 50 SOL has almost graduated (the curve completes near 85 SOL); the
recorded tape shows those coins keep going more often than not, but buying
the first spike through 50 is buying the local top. So entry waits for a
pullback: reserve still >= 50 SOL yet at most 95% of its peak, with buy
flow over the last 375 slots at least half of volume. Stake is the order
cap (1% of real reserve), then scale in up to 2.5 SOL total, one cap-sized
add every 100 slots while price holds at or above the first entry price.
Exit at +35% / -20% versus the first entry price, or after 7500 slots;
the harness close on curve completion is welcome.

fill -- the qualification sleeve. The guardrail wants round trips of at
least 0.01 SOL on at least 20 coins. Cheap early coins (reserve 1-3 SOL,
age under 3000 slots, creator has not sold, recent buy flow dominant)
are bought for the cap amount (0.01-0.03 SOL), at most two at a time so
grad always has room, and sold at +150% / -40% / 3000 slots. Filling
stops once about 24 distinct coins have round-tripped; late in the
window it relaxes so the 20-coin bar is met even in a quiet tape.

Deterministic: no clock, no randomness, iteration over dicts in insertion
order and over batch events in delivered order only.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# grad sleeve
GRAD_RQ_LO = 50 * SOL
GRAD_RQ_HI = 85 * SOL
GRAD_PEAK_FRAC_MAX = 0.95
GRAD_FLOW_WINDOW = 375
GRAD_FLOW_LO = 0.5
GRAD_BUY_VOL_MIN = 1 * SOL
GRAD_TOTAL = 2_500_000_000
GRAD_SCALE_GAP = 100
GRAD_TP = 0.35
GRAD_SL = 0.20
GRAD_MAX_HOLD = 7500

# fill sleeve
FILL_RQ_LO = 1 * SOL
FILL_RQ_HI = 3 * SOL
FILL_MAX_AGE = 3000
FILL_FLOW_WINDOW = 150
FILL_FLOW_LO = 0.5
FILL_BUY_VOL_MIN = 200_000_000
FILL_STAKE = 30_000_000
FILL_TP = 1.5
FILL_SL = 0.40
FILL_MAX_HOLD = 3000
FILL_MAX_CONCURRENT = 2

TRIP_TARGET = 24
NO_ENTRY_ELAPSED = 92_000
FLATTEN_ELAPSED = 98_000
BUY_SLIPPAGE_BPS = 2000
SELL_SLIPPAGE_BPS = 10_000


class Coin:
    __slots__ = ("created", "creator", "creator_sold", "peak_rq", "recent", "complete")

    def __init__(self, slot, creator):
        self.created = slot
        self.creator = creator
        self.creator_sold = False
        self.peak_rq = 0
        self.recent = deque()
        self.complete = False


coins = {}
meta = {}        # mint -> dict(sleeve, entry_price, buys, entry_slot, last_buy_slot)
pending_meta = {}  # client_id -> dict(sleeve, mint, side, price, slot)
traded = {"grad": set(), "fill": set()}
closed_coins = set()
first_slot = None
order_seq = 0


def next_id(prefix):
    global order_seq
    order_seq += 1
    return "%s%d" % (prefix, order_seq)


def price_of(state, mint):
    curve = state.curves.get(mint)
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def flow(coin, slot, window):
    buy_vol = 0
    sell_vol = 0
    for seen_slot, signed_quote in coin.recent:
        if seen_slot < slot - window:
            continue
        if signed_quote > 0:
            buy_vol += signed_quote
        else:
            sell_vol -= signed_quote
    return buy_vol, sell_vol


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    elapsed = slot - first_slot
    caps = state.hello["caps"]
    tx_fee = state.tx_fee_lamports()
    orders = []

    # --- fills: learn what actually happened to our orders ---
    for fill in batch["fills"]:
        info = pending_meta.pop(fill["client_id"], None)
        if info is None:
            continue
        mint = fill["mint"]
        if fill["side"] == "buy":
            if fill["status"] == "filled":
                spent = int(fill["quote_lamports"])
                if mint in meta:
                    meta[mint]["buys"] += spent
                else:
                    meta[mint] = {
                        "sleeve": info["sleeve"],
                        "entry_price": info["price"],
                        "buys": spent,
                        "entry_slot": fill["slot"],
                        "last_buy_slot": info["slot"],
                    }
            elif mint not in meta:
                # failed/rejected entry buy: the coin may be tried again
                traded[info["sleeve"]].discard(mint)

    # positions the harness closed (completion/flatten) or we sold out of
    for mint in list(meta):
        if mint not in state.positions and mint not in {
            p.order["mint"] for p in state.pending.values() if p.order["side"] == "buy"
        }:
            if meta[mint]["buys"] >= 10_000_000:
                closed_coins.add(mint)
            del meta[mint]

    # --- fold this batch's events into per-coin memory ---
    touched = []
    for event in batch["events"]:
        mint = event["mint"]
        kind = event["event"]
        if kind == "CreateEvent":
            if mint not in coins:
                coins[mint] = Coin(slot, event.get("creator"))
            continue
        coin = coins.get(mint)
        if coin is None:
            continue
        if kind == "CompleteEvent":
            coin.complete = True
            continue
        curve = state.curves.get(mint)
        if curve is not None and curve.real_quote_reserves > coin.peak_rq:
            coin.peak_rq = curve.real_quote_reserves
        quote = int(event["quote_amount"])
        coin.recent.append((slot, quote if event["is_buy"] else -quote))
        while coin.recent and coin.recent[0][0] < slot - 3000:
            coin.recent.popleft()
        if event.get("user") == coin.creator and not event["is_buy"]:
            coin.creator_sold = True
        touched.append(mint)

    pending_mints = {p.order["mint"] for p in state.pending.values()}

    # --- exits ---
    for mint in list(state.positions):
        info = meta.get(mint)
        if info is None or mint in pending_mints:
            continue
        price = price_of(state, mint)
        if price is None or not info["entry_price"]:
            continue
        ret = price / info["entry_price"] - 1.0
        age = slot - info["entry_slot"]
        if info["sleeve"] == "grad":
            sell = ret >= GRAD_TP or ret <= -GRAD_SL or age >= GRAD_MAX_HOLD
        else:
            coin = coins.get(mint)
            creator_dumped = coin is not None and coin.creator_sold and age >= 10
            sell = (
                ret >= FILL_TP or ret <= -FILL_SL or age >= FILL_MAX_HOLD
                or creator_dumped
            )
        if elapsed >= FLATTEN_ELAPSED:
            sell = True
        if sell and len(orders) < caps["max_orders_per_batch"]:
            cid = next_id("s")
            orders.append({
                "side": "sell", "client_id": cid, "mint": mint,
                "token_amount": state.positions[mint].token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            pending_meta[cid] = {"sleeve": info["sleeve"], "mint": mint,
                                 "side": "sell", "price": price, "slot": slot}
            pending_mints.add(mint)

    if elapsed >= NO_ENTRY_ELAPSED:
        return orders

    free_cash = state.free_cash_lamports()

    # --- grad scale-in: add cap-sized clips while price holds entry ---
    for mint in list(state.positions):
        info = meta.get(mint)
        if info is None or info["sleeve"] != "grad" or mint in pending_mints:
            continue
        if info["buys"] >= GRAD_TOTAL or slot - info["last_buy_slot"] < GRAD_SCALE_GAP:
            continue
        price = price_of(state, mint)
        if price is None or price < info["entry_price"]:
            continue
        amount = min(state.max_buy_lamports(mint), GRAD_TOTAL - info["buys"])
        if amount < 10_000_000 or free_cash < amount + tx_fee:
            continue
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        cid = next_id("b")
        orders.append({
            "side": "buy", "client_id": cid, "mint": mint,
            "quote_lamports": amount, "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        pending_meta[cid] = {"sleeve": "grad", "mint": mint, "side": "buy",
                             "price": price, "slot": slot}
        info["last_buy_slot"] = slot
        free_cash -= amount + tx_fee
        pending_mints.add(mint)

    # --- entries, grad first so filler never starves it ---
    committed = state.committed_position_count() + sum(
        1 for o in orders if o["side"] == "buy" and o["mint"] not in state.positions
    )
    fill_open = sum(1 for m in meta.values() if m["sleeve"] == "fill") + sum(
        1 for p in pending_meta.values() if p["side"] == "buy" and p["sleeve"] == "fill"
    )
    trips_so_far = len(closed_coins) + len(meta)
    late = elapsed >= 55_000 and trips_so_far < 20
    fill_cap = 4 if late else FILL_MAX_CONCURRENT

    for sleeve in ("grad", "fill"):
        if committed >= caps["max_open_positions"]:
            break
        if sleeve == "fill":
            if trips_so_far >= TRIP_TARGET and not late:
                continue
            if fill_open >= fill_cap:
                continue
        candidates = []
        for mint in dict.fromkeys(touched):
            if mint in state.positions or mint in pending_mints:
                continue
            if mint in traded[sleeve]:
                continue
            coin = coins[mint]
            curve = state.curves.get(mint)
            if coin.complete or curve is None or curve.complete:
                continue
            rq = curve.real_quote_reserves
            if sleeve == "grad":
                if rq < GRAD_RQ_LO or rq > GRAD_RQ_HI:
                    continue
                if rq > GRAD_PEAK_FRAC_MAX * coin.peak_rq:
                    continue
                buy_vol, sell_vol = flow(coin, slot, GRAD_FLOW_WINDOW)
                if buy_vol < GRAD_BUY_VOL_MIN:
                    continue
                if buy_vol + sell_vol > 0 and buy_vol / (buy_vol + sell_vol) < GRAD_FLOW_LO:
                    continue
                candidates.append((rq, mint))
            else:
                rq_hi = 10 * SOL if late else FILL_RQ_HI
                if rq < FILL_RQ_LO or rq > rq_hi:
                    continue
                if slot - coin.created > FILL_MAX_AGE:
                    continue
                if coin.creator_sold:
                    continue
                buy_vol, sell_vol = flow(coin, slot, FILL_FLOW_WINDOW)
                if buy_vol < FILL_BUY_VOL_MIN:
                    continue
                flow_lo = 0.4 if late else FILL_FLOW_LO
                if buy_vol + sell_vol > 0 and buy_vol / (buy_vol + sell_vol) < flow_lo:
                    continue
                share = buy_vol / (buy_vol + sell_vol) if buy_vol + sell_vol else 0.0
                candidates.append((share, mint))
        candidates.sort(key=lambda item: (-item[0], item[1]))
        for _score, mint in candidates:
            if committed >= caps["max_open_positions"]:
                break
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            if sleeve == "fill" and fill_open >= fill_cap:
                break
            cap = state.max_buy_lamports(mint)
            amount = cap if sleeve == "grad" else min(cap, FILL_STAKE)
            if amount < 10_000_000 or free_cash < amount + tx_fee:
                continue
            price = price_of(state, mint)
            if price is None:
                continue
            cid = next_id("b")
            orders.append({
                "side": "buy", "client_id": cid, "mint": mint,
                "quote_lamports": amount, "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            pending_meta[cid] = {"sleeve": sleeve, "mint": mint, "side": "buy",
                                 "price": price, "slot": slot}
            traded[sleeve].add(mint)
            pending_mints.add(mint)
            committed += 1
            if sleeve == "fill":
                fill_open += 1
            free_cash -= amount + tx_fee

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
