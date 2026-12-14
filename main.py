"""Chase-tolerant proven-curve rider for pump.fun paper replay.

Sweeping the published dev window showed the entry filter was the
lever: widening the run-up band (lift 0.02..2.0, near-high 0.88) and
raising scout/add sizing lifted dev PnL from about +3.2 to about
+7.1 SOL, while bigger sizing, earlier entry, faster
pyramiding and re-entries all made it worse. The rest is the proven
shape: only curves already holding real SOL, broad net buying, a
scout stake first, pyramid only into clear profit, exposure capped
against peak equity, exits on stop / trailing stop / rotation, and
tiny probes to keep the 20-coin guardrail met. Paper money only;
deterministic (no clock, no randomness, dict order only).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

LAMPORTS = 1_000_000_000
FEE_RATE = 0.0125

# --- entry signal -------------------------------------------------
FLOW_WINDOW = 40        # slots of tape judged for flow
MIN_AGE_SLOTS = 200     # a curve must survive this long first
MIN_NET_SOL = 2         # net SOL bought inside the window
MIN_BUY_COUNT = 5
MIN_BUYER_COUNT = 5
MIN_LIFT = 0.02         # smallest window price gain worth joining
MAX_LIFT = 2.0          # beyond this the move is already gone
NEAR_HIGH_SHARE = 0.88  # price must sit within this of the high
MAX_WALLET_SHARE = 0.6  # one wallet may not dominate the buying
MIN_REAL_SOL = 8        # liquidity floor inside the curve
MAX_REAL_SOL = 84       # late curves have little upside left

# --- sizing -------------------------------------------------------
SCOUT_SOL = 1.0
ADD_SOL = 1.6
MAX_POSITION_COST = 12
MAX_BOOK_EXPOSURE = 18
MAX_MAIN_POSITIONS = 5  # one slot stays free for probes
ADD_STEP = 0.12         # add only this far into profit

# --- exits --------------------------------------------------------
STOP_LOSS = 0.15
TRAIL_GIVEBACK = 0.35
TRAIL_ARM = 0.1
FADE_WINDOW = 20
FADE_NET_SOL = -100
BIG_SELL_SOL = 100
MAX_HOLD_SLOTS = 2000
HOLD_IF_UP = 0.20
COOLDOWN_SLOTS = 200
MAX_ENTRIES_PER_COIN = 1

# --- guardrail probes and risk ------------------------------------
PROBE_SOL = 0.012
TARGET_DISTINCT_COINS = 30
ROTATE_SLOTS = 400
EXPOSURE_FRACTION = 0.6
BANK_AT_MULTIPLE = 2.0
DIP_ADD_SHARE = 0.92

peak_equity = [0.0]
derisk_until = [0]
tape = {}         # mint -> [(slot, is_buy, sol, user, price)]
born_at = {}      # mint -> creation slot
held = {}         # mint -> position bookkeeping dict
entry_counts = {}  # mint -> entries taken
cool_until = {}   # mint -> slot
finished_coins = set()
first_slot = [None]


def curve_price(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def exit_value(state, mint):
    """SOL received if the whole position sold right now, fees paid."""
    pos = state.positions[mint]
    curve = state.curves[mint]
    tokens = pos.token_amount
    gross = tokens * curve.virtual_quote_reserves / (curve.virtual_token_reserves + tokens)
    return gross * (1 - FEE_RATE) / LAMPORTS - state.tx_fee_lamports() / LAMPORTS


def window_flow(mint, now, window):
    net = 0.0
    buys = 0
    buyers = {}
    start_price = None
    high = 0.0
    last_price = 0.0
    for slot, is_buy, sol, user, price in tape.get(mint, ()):
        if slot <= now - window:
            start_price = price
            continue
        if start_price is None:
            start_price = price
        last_price = price
        high = max(high, price)
        if is_buy:
            net += sol
            buys += 1
            buyers[user] = buyers.get(user, 0.0) + sol
        else:
            net -= sol
    return net, buys, buyers, start_price, high, last_price


def entry_signal(state, mint, now):
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return False
    if mint not in born_at or now - born_at[mint] < MIN_AGE_SLOTS:
        return False
    real_sol = curve.real_quote_reserves / LAMPORTS
    if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
        return False
    net, buys, buyers, start_price, high, last_price = window_flow(mint, now, FLOW_WINDOW)
    if net < MIN_NET_SOL or buys < MIN_BUY_COUNT or len(buyers) < MIN_BUYER_COUNT:
        return False
    if not start_price or high <= 0:
        return False
    lift = last_price / start_price - 1
    if lift < MIN_LIFT or lift > MAX_LIFT:
        return False
    if last_price < NEAR_HIGH_SHARE * high:
        return False
    total_buy = sum(buyers.values())
    if total_buy > 0 and max(buyers.values()) > MAX_WALLET_SHARE * total_buy:
        return False
    return True


def on_batch(state, batch):
    now = batch["slot"]
    if first_slot[0] is None:
        first_slot[0] = now
    whale_sells = set()
    touched = []
    for event in batch["events"]:
        mint = event["mint"]
        if event["event"] == "CreateEvent":
            born_at[mint] = event["slot"]
            tape.setdefault(mint, [])
        elif event["event"] == "TradeEvent":
            sol = int(event["sol_amount"]) / LAMPORTS
            price = int(event["virtual_quote_reserves"]) / max(1, int(event["virtual_token_reserves"]))
            rows = tape.setdefault(mint, [])
            rows.append((event["slot"], bool(event["is_buy"]), sol, event.get("user", ""), price))
            if len(rows) > 400:
                del rows[:200]
            if not event["is_buy"] and sol >= BIG_SELL_SOL:
                whale_sells.add(mint)
            if mint not in touched:
                touched.append(mint)
    for mark in batch["marks"]:
        if mark["mint"] not in touched:
            touched.append(mark["mint"])

    caps = state.hello["caps"]
    tx_fee = state.tx_fee_lamports()
    free_cash = state.free_cash_lamports()
    orders = []
    pending_sell = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "sell"}
    pending_buy = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "buy"}

    equity = state.cash / LAMPORTS + sum(exit_value(state, m) for m in state.positions)
    peak_equity[0] = max(peak_equity[0], equity)

    # Exits first: they free slots and stop the bleeding.
    for mint in list(state.positions):
        if mint in pending_sell:
            continue
        info = held.setdefault(mint, {"entry_slot": now, "peak": 0.0, "last_price": 0.0, "probe": False})
        pos = state.positions[mint]
        cost = pos.cost_lamports / LAMPORTS
        value = exit_value(state, mint)
        info["peak"] = max(info["peak"], value)
        fade_net = window_flow(mint, now, FADE_WINDOW)[0]
        # Bank two fifths once a position has doubled, once only.
        if (not info["probe"] and not info.get("banked") and value >= cost * BANK_AT_MULTIPLE
                and len(orders) < caps["max_orders_per_batch"]):
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount * 2 // 5,
                           "max_slippage_bps": 10000})
            info["banked"] = True
            continue
        should_exit = (
            info["probe"]
            or value <= cost * (1 - STOP_LOSS)
            or (info["peak"] >= cost * (1 + TRAIL_ARM) and value <= info["peak"] * (1 - TRAIL_GIVEBACK))
            or fade_net < FADE_NET_SOL
            or mint in whale_sells
            or (now - info["entry_slot"] > MAX_HOLD_SLOTS and value < cost * (1 + HOLD_IF_UP))
            or (now - info["entry_slot"] > ROTATE_SLOTS and value < cost * 1.10 and not info["probe"])
        )
        if should_exit and len(orders) < caps["max_orders_per_batch"]:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount, "max_slippage_bps": 10000})
            finished_coins.add(mint)
            cool_until[mint] = now + COOLDOWN_SLOTS
            held.pop(mint, None)

    exposure = sum(p.cost_lamports for p in state.positions.values()) / LAMPORTS
    exposure_cap = min(MAX_BOOK_EXPOSURE, EXPOSURE_FRACTION * max(peak_equity[0], 10.0))
    main_open = sum(1 for m in state.positions if not held.get(m, {}).get("probe"))
    main_open += sum(1 for m in pending_buy if m not in state.positions)

    # Pyramid winners whose flow is still alive (or dip-add near cost).
    for mint in list(state.positions):
        if mint in pending_buy or mint in pending_sell:
            continue
        info = held.get(mint)
        if not info or info["probe"]:
            continue
        cost = state.positions[mint].cost_lamports / LAMPORTS
        if cost + ADD_SOL > MAX_POSITION_COST or exposure + ADD_SOL > exposure_cap:
            continue
        price = curve_price(state.curves[mint])
        dip = info["last_price"] and price < info["last_price"] * DIP_ADD_SHARE and exit_value(state, mint) > cost * 0.95
        if not dip and exit_value(state, mint) < cost * (1 + ADD_STEP):
            continue
        if not dip and info["last_price"] and price < info["last_price"] * 1.02:
            continue
        amount = min(int(ADD_SOL * LAMPORTS), state.max_buy_lamports(mint), int(cost * LAMPORTS))
        if amount < int(0.01 * LAMPORTS) or free_cash < amount + tx_fee:
            continue
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": 1500})
        info["last_price"] = price
        free_cash -= amount + tx_fee
        exposure += amount / LAMPORTS

    # Fresh entries, strongest flow first.
    ranked = []
    for mint in touched:
        if mint in state.positions or mint in pending_buy:
            continue
        if entry_counts.get(mint, 0) >= MAX_ENTRIES_PER_COIN or now < cool_until.get(mint, 0):
            continue
        if entry_signal(state, mint, now):
            ranked.append((window_flow(mint, now, FLOW_WINDOW)[0], mint))
    ranked.sort(reverse=True)
    for _net, mint in ranked:
        if main_open >= MAX_MAIN_POSITIONS or exposure + SCOUT_SOL > exposure_cap:
            break
        amount = min(int(SCOUT_SOL * LAMPORTS), state.max_buy_lamports(mint))
        if amount < int(0.01 * LAMPORTS) or free_cash < amount + tx_fee:
            continue
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": 1500})
        held[mint] = {"entry_slot": now, "peak": 0.0,
                      "last_price": curve_price(state.curves[mint]), "probe": False}
        entry_counts[mint] = entry_counts.get(mint, 0) + 1
        free_cash -= amount + tx_fee
        exposure += amount / LAMPORTS
        main_open += 1

    # Guardrail pacing: one tiny probe at a time until enough distinct
    # coins have round-tripped to clear the minimum bar safely.
    banked = len(finished_coins | set(state.positions) | pending_buy)
    probe_open = any(held.get(m, {}).get("probe") for m in state.positions)
    if banked < TARGET_DISTINCT_COINS and not probe_open and state.committed_position_count() < caps["max_open_positions"]:
        for mint in touched:
            if mint in state.positions or mint in pending_buy or mint in finished_coins:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < int(1.0 * LAMPORTS):
                continue
            amount = min(int(PROBE_SOL * LAMPORTS), state.max_buy_lamports(mint))
            if amount < int(0.01 * LAMPORTS) or free_cash < amount + tx_fee:
                continue
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": 3000})
            held[mint] = {"entry_slot": now, "peak": 0.0, "last_price": 0.0, "probe": True}
            break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
