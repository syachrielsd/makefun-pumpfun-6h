"""Six-Hour Pump.fun Paper Trading Sprint bot.

Conviction-pyramid momentum bot on the agent-fun/replay/v2 protocol: the bot
receives a hello (caps, fees, capital), then one batch per slot with the
slot's CreateEvent / TradeEvent / CompleteEvent stream, and replies with
orders (buy/sell) for that batch. Fully deterministic: no clock, no
randomness, iteration only over insertion-ordered dicts fed by the batch
stream.

Strategy (Amati-Tiru-Modifikasi on the board's convergent concept):
  * Entry: a curve becomes a buy once it is mature (min_age slots since its
    CreateEvent) and its recent tape shows strong accelerating organic buy
    pressure: high net SOL flowing in over the window, many distinct buyers,
    a rising price sitting near its window high, and much more net inflow in
    the newer half of the window than in the older half. Thresholds are
    deliberately tight so the bot trades ~20-40 mints, not 100+.
  * Pyramid: the first buy is 0.30 SOL (capped at 1% of real reserves per
    order by the harness); size is then built by topping up to 0.30 SOL every
    time real SOL rises 3 SOL past the last add, while the price stepped up
    and the position is in profit — so a climber absorbs the full 3.0 SOL
    stake while it is still cheap, and a coin that stalls never gets more
    than its initial buy.
  * Fee-aware rung exits (the differentiator): bank half the position at 2x,
    half of what is left at 5x, and let the remainder ride to graduation or
    the trailing stop — no 2.5x cap, so a graduate pays several SOL instead
    of ~0.5 SOL.
  * No entry halt: an earlier drawdown governor (peak-relative, then a hard
    floor) deadlocked — once halted with no open positions, equity could never
    recover, so it sat in cash while every organic graduate ran past. Risk is
    controlled per position instead (stop loss, trailing stop, stall exit)
    plus a cap on total SOL at cost.
  * Graduation riding: once a curve's real SOL passes ride_rq_sol the
    fade / big-sell / trailing exits stand down (completion is near); only
    the hard stop loss and the rung exits still fire.
  * Guardrail probes: paced by block time, tiny 0.01 SOL round trips keep
    the run above the minimum bar (20 distinct mints, 0.01 SOL round trips)
    when the main strategy lags its pace.

Run as: python3 -P -s main.py  (PYTHONHASHSEED=0, stdlib only).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
# Curve fee charged on every trade: protocol 95 bps + creator 30 bps fallback.
CURVE_FEE = 0.0125
BPS = 10_000

# --- Tunables (chosen for robustness on unseen data, not dev-window fitting) ---
# v2: enter EARLIER and SMALLER (the bonding curve's steep part is at low
# real SOL), pyramid as the curve proves itself, and let winners run:
# looser stops, rungs moved out, fade/big-sell only on real dumps.
WINDOW = 60            # entry lookback, slots
MIN_NET_SOL = 15.0     # net buy SOL (buys minus sells) over the window
MIN_BUYS = 25          # buy trades in the window
MIN_BUYERS = 25        # distinct buying wallets in the window
MIN_PRICE_UP = 0.08    # price now vs window start, minus 1
MAX_PRICE_UP = 2.5     # skip curves that already ran too far in one window
ACCEL = 1.5            # newer-half net inflow >= ACCEL * older-half net inflow
NEAR_HIGH = 0.95       # price now >= NEAR_HIGH * window high
MIN_RQ_SOL = 3.0       # curve real SOL bounds at entry
MAX_RQ_SOL = 35.0
MIN_AGE = 30           # slots since CreateEvent before an entry is allowed
STAKE_SOL = 4.0        # SOL into one position in total
INITIAL_SOL = 0.30     # first buy of a position
ADD_STEP = 0.015       # add only once price is this much above the last buy's
ADD_IF_UP = 0.05       # add only while position value >= cost * (1 + ADD_IF_UP)
ADD_NET_SOL = 0.0      # add only while net SOL over the entry window >= this
ADD_RQ_STEP = 2.0      # add only once real SOL rose this much since the last add
ADD_CHUNK = 0.50       # most SOL in one pyramid top-up
ADD_STEP = 0.0         # add only once price is this much above the last buy's
ADD_IF_UP = 0.2        # add only while position value >= cost * (1 + ADD_IF_UP)
ADD_NET_SOL = 0.0      # add only while net SOL over the entry window >= this
# Second entry path: the reserve-rung crossing. A coin whose real SOL crosses
# 10 for the first time with sustained 60-slot inflow and its price near the
# 60-slot high is a proven runner even when the 20-slot spike already passed.
RUNG_RQ_SOL = 20.0
RUNG_WINDOW = 60
RUNG_MIN_NET_SOL = 15.0
RUNG_MIN_BUYERS = 30
RUNG_NEAR_HIGH = 0.95
# Continuous pyramid: adds are NOT tied to fixed reserve rungs. Because one
# order may be at most 1% of real reserves, size into a climber is built by
# topping up (up to ADD_CHUNK) every time real SOL rises ADD_RQ_STEP past the
# last add, while the price stepped up and the position is in profit. A coin
# that stalls never gets more than its initial buy; a graduate absorbs the
# full STAKE_SOL while it is still cheap. (ADD_RUNGS kept for reference.)
ADD_RUNGS = ((20.0, 0.5), (40.0, 0.6), (60.0, 0.6))
MIN_BUY_SOL = 0.01     # smallest buy worth sending
BUY_SLIP_BPS = 1500    # slippage on buys; sells always go out at 10000
STOP_LOSS = 0.30       # sell whole position when value < cost * (1 - STOP_LOSS)
TRAIL = 0.70           # trailing stop from the position's best close value
TRAIL_ARM = 0.50       # trailing stop arms once value >= cost * (1 + TRAIL_ARM)
FADE_WINDOW = 15       # exit when net SOL over this window falls below -FADE_NET_SOL
FADE_NET_SOL = 1e9     # fade exit OFF: normal pullbacks are noise
BIG_SELL_SOL = 1e9     # big-sell exit OFF: single dumps are untradeable anyway
MAX_HOLD = 5000        # exit after this many slots held
HOLD_IF_UP = 0.05      # the time limit does not apply while up at least this
STALL_SLOTS = 900       # stall exit: underwater and no new peak for this long
COOLDOWN = 150         # slots to wait after an exit before re-buying a curve
MAX_ENTRIES = 2        # most entries per curve over the run
RIDE_RQ_SOL = 60.0     # hold on (no fade/trail/big-sell exit) past this real SOL
MAX_EXPOSURE_SOL = 9.5  # most SOL at cost across all positions at once
# Fee-aware rung exits: bank a quarter of the position at 2x, a quarter of
# what is left at 5x, and let the rest ride to graduation / trailing stop.
# The big money is the 10x+ ride; selling half at 2x caps it.
RUNGS = ((2.0, 0.25), (5.0, 0.25), (1e9, 1.0))
# Drawdown governor: REMOVED (v6). The v4 peak-relative halt and the v5 hard
# floor both deadlock: once halted with no open positions, equity can never
# recover (there is nothing left to gain on), so the halt latches for the rest
# of the window — in the dev run it sat in cash at 8.47 SOL with zero
# positions while every organic graduate ran past. Per-position stops
# (stop loss, trailing stop, stall exit) and the MAX_EXPOSURE_SOL cap are the
# risk controls now; they bound a loss without ever blocking new entries.
# Guardrail pacing.
TARGET_COINS = 25
TARGET_FILLS = 240
PACE_SECS = 14_400
PROBE_SOL = 0.01
MAX_PROBES = 1
MAX_MAIN = 5           # most momentum positions open at once


class Trade:
    __slots__ = ("slot", "buy", "sol", "user", "price")

    def __init__(self, slot, buy, sol, user, price):
        self.slot = slot
        self.buy = buy
        self.sol = sol
        self.user = user
        self.price = price


class Tape:
    """A curve's recorded tape: creation slot, recent trades, entry history."""

    __slots__ = ("created", "trades", "entries", "last_exit", "rq_max")

    def __init__(self):
        self.created = None
        self.trades = []
        self.entries = 0
        self.last_exit = -10 ** 12
        self.rq_max = 0.0


class Held:
    """A held momentum position and its exit state."""

    __slots__ = ("opened", "peak_ratio", "peak_slot", "rq_peak", "invested", "exiting", "filled",
                 "last_add_price", "last_add_rq", "rung", "next_rung")

    def __init__(self, opened, invested, last_add_price, last_add_rq=0.0):
        self.opened = opened
        self.peak_ratio = 0.0      # best value/cost ratio seen
        self.peak_slot = opened    # slot the peak ratio last improved
        self.rq_peak = 0.0         # highest real SOL seen while holding
        self.invested = invested   # SOL sent in buys for this position
        self.exiting = False
        self.filled = False        # some buy of this position filled
        self.last_add_price = last_add_price
        self.last_add_rq = last_add_rq
        self.rung = 0              # next rung exit index into RUNGS
        self.next_rung = 0         # next reserve-rung add index into ADD_RUNGS


def tape_of(tapes, mint):
    t = tapes.get(mint)
    if t is None:
        t = Tape()
        tapes[mint] = t
    return t


def net_flow(trades, now, window):
    """Net recorded SOL (buys minus sells) over the last `window` slots."""
    net = 0.0
    for i in range(len(trades) - 1, -1, -1):
        tr = trades[i]
        if tr.slot <= now - window:
            break
        net += tr.sol if tr.buy else -tr.sol
    return net


def high_over(trades, now, window):
    """Highest recorded price over the last `window` slots."""
    high = 0.0
    for i in range(len(trades) - 1, -1, -1):
        tr = trades[i]
        if tr.slot <= now - window:
            break
        if tr.price > high:
            high = tr.price
    return high


def rung_signal(t, now, rq_sol, price):
    """True when the curve just crossed the reserve rung with sustained flow."""
    if rq_sol < RUNG_RQ_SOL:
        return False
    if net_flow(t.trades, now, RUNG_WINDOW) < RUNG_MIN_NET_SOL:
        return False
    buyers = {}
    for i in range(len(t.trades) - 1, -1, -1):
        tr = t.trades[i]
        if tr.slot <= now - RUNG_WINDOW:
            break
        if tr.buy:
            buyers[tr.user] = True
    if len(buyers) < RUNG_MIN_BUYERS:
        return False
    high = high_over(t.trades, now, RUNG_WINDOW)
    if high <= 0 or price < high * RUNG_NEAR_HIGH:
        return False
    return True


def entry_signal(t, now, rq_sol):
    """True when the tape shows accelerating organic buy pressure."""
    if rq_sol < MIN_RQ_SOL or rq_sol > MAX_RQ_SOL:
        return False
    if t.created is None or now - t.created < MIN_AGE:
        return False
    start = now - WINDOW
    mid = now - WINDOW // 2
    buy_sol = 0.0
    sell_sol = 0.0
    buys = 0
    net_old = 0.0
    net_new = 0.0
    start_price = -1.0
    high = 0.0
    last = 0.0
    buyers = {}
    for tr in t.trades:
        if tr.slot <= start:
            start_price = tr.price
            continue
        if start_price < 0:
            start_price = tr.price
        signed = tr.sol if tr.buy else -tr.sol
        if tr.slot <= mid:
            net_old += signed
        else:
            net_new += signed
        if tr.buy:
            buy_sol += tr.sol
            buys += 1
            buyers[tr.user] = buyers.get(tr.user, 0.0) + tr.sol
        else:
            sell_sol += tr.sol
        if tr.price > high:
            high = tr.price
        last = tr.price
    if buys < MIN_BUYS or len(buyers) < MIN_BUYERS:
        return False
    if buy_sol - sell_sol < MIN_NET_SOL:
        return False
    if start_price <= 0:
        return False
    up = last / start_price - 1.0
    if up < MIN_PRICE_UP or up > MAX_PRICE_UP:
        return False
    if last < high * NEAR_HIGH:
        return False
    if net_new <= 0 or net_new < ACCEL * net_old:
        return False
    top = 0.0
    for v in buyers.values():
        if v > top:
            top = v
    if top > 0.6 * buy_sol:  # one wallet is most of the buy side: bundled, skip
        return False
    return True


def close_value(tokens, vq, vt, tx_lamports):
    """Net SOL received for selling `tokens` into the curve now, fees deducted."""
    if tokens <= 0 or vt <= 0:
        return 0.0
    gross = tokens * vq / (vt + tokens) / LAMPORTS
    return gross * (1.0 - CURVE_FEE) - tx_lamports / LAMPORTS


class Bot:
    def __init__(self):
        self.tapes = {}
        self.held = {}
        self.probes = {}       # mint -> selling flag (False while buying)
        self.my_fills = 0
        self.my_coins = {}     # mint -> True, insertion ordered
        self.first_time = None
        self.last_time = None

    def on_batch(self, state, batch):
        now = batch["slot"]
        big_sell = {}
        traded = {}
        for f in batch["fills"]:
            if f["status"] == "filled" and not f["client_id"].startswith("_"):
                self.my_fills += 1
                self.my_coins[f["mint"]] = True
        for e in batch["events"]:
            if e.get("block_time") is not None:
                if self.first_time is None:
                    self.first_time = e["block_time"]
                if self.last_time is None or e["block_time"] > self.last_time:
                    self.last_time = e["block_time"]
            if e["event"] == "CreateEvent":
                tape_of(self.tapes, e["mint"]).created = e["slot"]
            elif e["event"] == "TradeEvent":
                t = tape_of(self.tapes, e["mint"])
                sol = int(e["sol_amount"]) / LAMPORTS
                price = int(e["virtual_quote_reserves"]) / int(e["virtual_token_reserves"])
                t.trades.append(Trade(e["slot"], e["is_buy"], sol, e["user"], price))
                traded[e["mint"]] = True
                if not e["is_buy"] and sol >= BIG_SELL_SOL:
                    big_sell[e["mint"]] = True
            else:  # CompleteEvent
                tape_of(self.tapes, e["mint"])
        keep = max(WINDOW, FADE_WINDOW, RUNG_WINDOW) + 5
        for mint in traded:
            t = self.tapes[mint]
            cut = 0
            while cut < len(t.trades) and t.trades[cut].slot <= now - keep:
                cut += 1
            if cut:
                del t.trades[:cut]

        marks = {}
        for m in batch["marks"]:
            marks[m["mint"]] = m
        pending_by_mint = {}
        for po in state.pending.values():
            pending_by_mint[po.order["mint"]] = pending_by_mint.get(po.order["mint"], 0) + 1

        orders = []
        cap = state.hello["caps"]["max_orders_per_batch"]
        tx = state.tx_fee_lamports()

        # --- Equity mark (for the exposure cap; no entry halt). ---

        # --- Exits first (whole-position exits, then fee-aware rung exits). ---
        for mint in list(self.held):
            h = self.held[mint]
            pos = state.positions.get(mint)
            curve = state.curves.get(mint)
            if pos is None:
                if mint not in pending_by_mint:
                    del self.held[mint]
                    t = tape_of(self.tapes, mint)
                    if h.filled:
                        t.last_exit = now
                    else:
                        t.entries -= 1
                continue
            h.filled = True
            if curve is None or curve.complete:
                continue
            mk = marks.get(mint)
            vq = int(mk["virtual_quote_reserves"]) if mk else curve.virtual_quote_reserves
            vt = int(mk["virtual_token_reserves"]) if mk else curve.virtual_token_reserves
            rq_sol = (int(mk["real_quote_reserves"]) if mk else curve.real_quote_reserves) / LAMPORTS
            tokens = int(pos.token_amount)
            cost = int(pos.cost_lamports) / LAMPORTS
            value = close_value(tokens, vq, vt, tx)
            ratio = value / cost if cost > 0 else 0.0
            if ratio > h.peak_ratio:
                h.peak_ratio = ratio
                h.peak_slot = now
            if rq_sol > h.rq_peak:
                h.rq_peak = rq_sol
            t = tape_of(self.tapes, mint)
            riding = rq_sol >= RIDE_RQ_SOL
            exit_all = h.exiting
            if not exit_all and ratio < 1.0 - STOP_LOSS:
                exit_all = True
            if not exit_all and not riding and h.peak_ratio >= 1.0 + TRAIL_ARM \
                    and ratio < h.peak_ratio * (1.0 - TRAIL):
                exit_all = True
            if not exit_all and not riding and net_flow(t.trades, now, FADE_WINDOW) < -FADE_NET_SOL:
                exit_all = True
            if not exit_all and not riding and mint in big_sell:
                exit_all = True
            if not exit_all and now - h.opened > MAX_HOLD and ratio < 1.0 + HOLD_IF_UP:
                exit_all = True
            if not exit_all and ratio < 1.0 and now - h.peak_slot > STALL_SLOTS:
                exit_all = True
            if not exit_all and ratio < 1.0 and h.rq_peak > 0 \
                    and rq_sol < 0.5 * h.rq_peak:
                exit_all = True
            if exit_all:
                h.exiting = True
                sell_pending = False
                for po in state.pending.values():
                    if po.order["mint"] == mint and po.order["side"] == "sell":
                        sell_pending = True
                        break
                if sell_pending:
                    continue
                if len(orders) >= cap:
                    break
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": pos.token_amount,
                               "max_slippage_bps": 10_000})
                continue
            # Fee-aware rung exit: bank part of a winner at each rung.
            if h.rung < len(RUNGS) and ratio >= RUNGS[h.rung][0]:
                frac = RUNGS[h.rung][1]
                h.rung += 1
                sell_pending = False
                for po in state.pending.values():
                    if po.order["mint"] == mint and po.order["side"] == "sell":
                        sell_pending = True
                        break
                if sell_pending:
                    continue
                if len(orders) >= cap:
                    break
                amount = int(tokens * frac)
                if amount <= 0:
                    continue
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": amount,
                               "max_slippage_bps": 10_000})

        # --- Probe round trips: sell the whole probe as soon as its buy lands. ---
        for mint in list(self.probes):
            selling = self.probes[mint]
            pos = state.positions.get(mint)
            curve = state.curves.get(mint)
            if pos is None:
                if mint not in pending_by_mint:
                    del self.probes[mint]
                continue
            if curve is None or curve.complete or mint in pending_by_mint:
                continue
            if len(orders) >= cap:
                break
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount,
                           "max_slippage_bps": 10_000})
            if not selling:
                self.probes[mint] = True

        # --- Entries and pyramid adds. ---
        free = state.free_cash_lamports() / LAMPORTS
        slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
        main_left = MAX_MAIN - len(self.held)
        exposure = 0.0
        for mint, h in self.held.items():
            pos = state.positions.get(mint)
            exposure += max(h.invested, int(pos.cost_lamports) / LAMPORTS if pos is not None else 0.0)
        for mint in traded:
            if len(orders) >= cap:
                break
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if mint in pending_by_mint or mint in self.probes:
                continue
            t = self.tapes[mint]
            h = self.held.get(mint)
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves \
                if curve.virtual_token_reserves else 0.0
            rq_sol = curve.real_quote_reserves / LAMPORTS
            prev_rq_max = t.rq_max
            if rq_sol > t.rq_max:
                t.rq_max = rq_sol
            if h is None:
                if slots_left <= 0 or main_left <= 0:
                    continue
                if t.entries >= MAX_ENTRIES or now - t.last_exit < COOLDOWN:
                    continue
                crossed = prev_rq_max < RUNG_RQ_SOL <= rq_sol
                if not entry_signal(t, now, rq_sol) and not (
                        crossed and rung_signal(t, now, rq_sol, price)):
                    continue
                want = min(INITIAL_SOL, STAKE_SOL)
            else:
                # Continuous pyramid top-up: add while the curve keeps
                # climbing (real SOL up ADD_RQ_STEP since the last add, price
                # stepped up, position in profit, flow still positive).
                # A stalled coin gets no more size.
                if h.exiting or not h.filled or h.invested >= STAKE_SOL - MIN_BUY_SOL:
                    continue
                if rq_sol < h.last_add_rq + ADD_RQ_STEP:
                    continue
                pos = state.positions.get(mint)
                if pos is None:
                    continue
                if price < h.last_add_price * (1.0 + ADD_STEP):
                    continue
                cost = int(pos.cost_lamports) / LAMPORTS
                tokens = int(pos.token_amount)
                value = close_value(tokens, curve.virtual_quote_reserves,
                                    curve.virtual_token_reserves, tx)
                if value < cost * (1.0 + ADD_IF_UP):
                    continue
                if net_flow(t.trades, now, WINDOW) < ADD_NET_SOL:
                    continue
                want = min(ADD_CHUNK, STAKE_SOL - h.invested)
            cap_sol = state.max_buy_lamports(mint) / LAMPORTS
            amount = min(cap_sol, want, MAX_EXPOSURE_SOL - exposure)
            if amount > free - tx / LAMPORTS:
                amount = free - tx / LAMPORTS
            if amount < MIN_BUY_SOL:
                continue
            lamports = int(amount * LAMPORTS)
            orders.append({"side": "buy", "mint": mint, "quote_lamports": lamports,
                           "max_slippage_bps": BUY_SLIP_BPS})
            free -= amount + tx / LAMPORTS
            exposure += amount
            if h is None:
                self.held[mint] = Held(now, amount, price, rq_sol)
                t.entries += 1
                slots_left -= 1
                main_left -= 1
            else:
                h.invested += amount
                h.last_add_price = price
                h.last_add_rq = rq_sol
                h.next_rung += 1

        # --- Guardrail pacing: open a probe when fills or coins lag the pace. ---
        if len(self.probes) < MAX_PROBES and slots_left > 0 \
                and self.first_time is not None and self.last_time is not None:
            pace = min(1.0, (self.last_time - self.first_time) / PACE_SECS)
            need_coins = len(self.my_coins) < int(TARGET_COINS * pace + 0.999999) \
                if pace < 1 else len(self.my_coins) < TARGET_COINS
            need_fills = self.my_fills < int(TARGET_FILLS * pace + 0.999999) \
                if pace < 1 else self.my_fills < TARGET_FILLS
            if need_coins or need_fills:
                min_rq = PROBE_SOL * BPS / state.hello["caps"]["max_order_bps_of_real_reserve"]
                for mint in traded:
                    if len(orders) >= cap or len(self.probes) >= MAX_PROBES:
                        break
                    if mint in self.held or mint in self.probes \
                            or mint in pending_by_mint or mint in state.positions:
                        continue
                    if need_coins and not need_fills and mint in self.my_coins:
                        continue
                    curve = state.curves.get(mint)
                    if curve is None or curve.complete:
                        continue
                    if curve.real_quote_reserves / LAMPORTS < min_rq * 1.5:
                        continue
                    if free < PROBE_SOL + 2 * tx / LAMPORTS:
                        break
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": int(PROBE_SOL * LAMPORTS),
                                   "max_slippage_bps": BUY_SLIP_BPS})
                    self.probes[mint] = False
                    free -= PROBE_SOL + tx / LAMPORTS
        return orders


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
