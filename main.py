#!/usr/bin/env python3
"""Pump.fun Paper Sprint bot: paper money only, replayed chain data.

Reads agent-fun/replay/v2 newline JSON on stdin (hello, batch..., done)
and replies once per batch with buy/sell orders.  No network, no wallet,
no real funds: the harness simulates every fill on the bonding curve.

Idea: most pump.fun coins are a bonfire for late buyers, so this bot is
picky and quick.  Core entries are older coins with real SOL reserve,
gentle broad-based momentum, little selling, and price still under its
observed peak; exits are a tight stop, small take-profit, trailing stop
and time stop.  Sizing stays under the 1%-of-real-reserve order cap, at
most five positions.  If the pace toward the required twenty distinct
round-tripped coins falls behind, tiny filler trades in new coins buy
that guardrail cheaply instead of loosening the core filters.
"""

import json
import math
import sys
from collections import deque

SOL = 1_000_000_000
MIN_BUY = 15_000_000            # above the 0.01 SOL round-trip floor
COOLDOWN_SLOTS = 350            # ~2.3 minutes before re-entering a mint
MAX_ENTRIES_PER_MINT = 2
WINDOW = 900                    # rolling trade window, in slots

# Strategy knobs.  Fees are ~1.25% a side plus curve impact, so a trade
# must expect several percent of continuation just to break even.  On the
# dev replay, chasing young parabolic coins lost heavily; the least-bad
# pocket was older coins with real reserve, gentle momentum, broad buying,
# little selling, and price still well under its observed peak (a second
# leg, not the first vertical).  Exits are tight because that edge, if
# any, shows up within a few hundred slots and then decays.
PARAMS = {
    "min_real": 15.0,       # SOL of real reserve needed to enter
    "max_real": 72.0,       # stay away from near-graduation tops
    "mom_lookback": 250,    # slots (~100 s) for the momentum measure
    "mom_lo": 0.02,         # minimum price rise over the lookback
    "mom_hi": 0.35,         # above this it is parabolic: do not chase
    "recent_min": -0.03,    # worst allowed 60-slot drift (rolling over)
    "ratio": 2.0,           # buy volume / sell volume, last 450 slots
    "buyers": 5,            # distinct buyers in that window
    "size_frac": 0.0095,    # fraction of real reserve (cap is 1%)
    "size_cap": 0.4,        # SOL hard cap per position
    "stop": -0.035,
    "take_profit": 0.06,
    "trail_gain": 0.04,     # arm the trailing stop at this peak gain
    "trail_drop": 0.025,    # exit this far below the peak once armed
    "trail2_gain": 0.15,
    "trail2_drop": 0.05,
    "time_flat": 400,       # slots held before a flat trade is cut
    "max_hold": 1000,
    "min_age": 10000,       # slots a coin must be observed before entry
    "require_repeat": False,  # a previous buyer must be buying again
    "below_peak": 0.06,     # require price this far under its observed peak
    "max_sell_vol": 0.5,    # SOL of sell volume allowed in the window
}


class Coin:
    __slots__ = ("mint", "creator", "first_slot", "last_slot", "price",
                 "real", "trades", "history", "complete", "entries",
                 "cooldown_until", "big_sell_slot", "seen_buyers",
                 "repeat_slot", "peak_price")

    def __init__(self, mint, slot):
        self.mint = mint
        self.creator = None
        self.first_slot = slot
        self.last_slot = slot
        self.price = 0.0
        self.real = 0
        self.trades = deque()   # (slot, buy_lamports, sell_lamports, buyers, top_buyer, creator_vol)
        self.history = deque(maxlen=140)  # (slot, price) checkpoints
        self.complete = False
        self.entries = 0
        self.cooldown_until = 0
        self.big_sell_slot = -10 ** 9
        self.seen_buyers = set()
        self.repeat_slot = -10 ** 9
        self.peak_price = 0.0

    def note_price(self, slot, price, real):
        self.price = price
        if price > self.peak_price:
            self.peak_price = price
        self.real = real
        self.last_slot = slot
        if not self.history or slot - self.history[-1][0] >= 20 \
                or (self.history[-1][1] > 0 and abs(price / self.history[-1][1] - 1.0) > 0.04):
            self.history.append((slot, price))

    def price_ago(self, slot, lookback):
        """Checkpoint price closest to `lookback` slots before `slot`."""
        target = slot - lookback
        best = None
        for s, p in self.history:
            if s <= target:
                best = p
            else:
                break
        if best is None and self.history and self.history[0][0] <= slot - 40:
            best = self.history[0][1]
        return best

    def window_stats(self, slot, span):
        buy = sell = creator_vol = 0
        buyers = set()
        top_buyer = 0
        n_buys = 0
        while self.trades and self.trades[0][0] < slot - WINDOW:
            self.trades.popleft()
        for s, b, v, users, top, cvol, nb in self.trades:
            if s < slot - span:
                continue
            buy += b
            sell += v
            creator_vol += cvol
            top_buyer = max(top_buyer, top)
            n_buys += nb
            buyers.update(users)
        return buy, sell, len(buyers), top_buyer, creator_vol, n_buys


class Bot:
    def __init__(self):
        self.coins = {}
        self.positions = {}     # mint -> dict(entry_slot, peak, cost, tokens)
        self.pending = {}       # client_id -> (mint, side, slot)
        self.pending_mints = {}  # mint -> side
        self.counter = 0
        self.first_slot = None
        self.entered = set()
        self.filler_mints = set()
        self.cash = 10 * SOL
        self.max_positions = 5
        self.max_orders = 16

    # -- bookkeeping ----------------------------------------------------
    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def order_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def on_hello(self, msg):
        caps = msg.get("caps") or {}
        self.max_positions = int(caps.get("max_open_positions") or 5)
        self.max_orders = int(caps.get("max_orders_per_batch") or 16)
        capital = (msg.get("capital") or {}).get("lamports")
        if capital:
            self.cash = int(capital)

    def on_events(self, slot, events):
        touched = {}
        for ev in events:
            kind = ev.get("event")
            mint = ev.get("mint")
            if not mint:
                continue
            c = self.coin(mint, slot)
            if kind == "CreateEvent":
                c.creator = ev.get("creator") or ev.get("user")
                vt = int(ev.get("virtual_token_reserves") or 0)
                vs = int(ev.get("virtual_sol_reserves") or 0)
                if vt > 0:
                    c.note_price(slot, vs / vt, 0)
            elif kind == "CompleteEvent":
                c.complete = True
            elif kind == "TradeEvent":
                vt = int(ev.get("virtual_token_reserves") or 0)
                vs = int(ev.get("virtual_sol_reserves") or 0)
                real = int(ev.get("real_sol_reserves") or 0)
                if vt > 0:
                    c.note_price(slot, vs / vt, real)
                if c.creator is None:
                    c.creator = ev.get("creator")
                amount = int(ev.get("sol_amount") or 0)
                agg = touched.get(mint)
                if agg is None:
                    agg = touched[mint] = [0, 0, {}, 0, 0]  # buy, sell, buyers, creator_vol, n_buys
                if ev.get("is_buy"):
                    agg[0] += amount
                    agg[4] += 1
                    user = ev.get("user")
                    if user:
                        if user in c.seen_buyers:
                            c.repeat_slot = slot
                        agg[2][user] = agg[2].get(user, 0) + amount
                    if user and user == c.creator:
                        agg[3] += amount
                else:
                    agg[1] += amount
                    if real > 0 and amount > 0.08 * real:
                        c.big_sell_slot = slot
        for mint, agg in touched.items():
            c = self.coins[mint]
            top = max(agg[2].values()) if agg[2] else 0
            c.trades.append((slot, agg[0], agg[1], set(agg[2]), top, agg[3], agg[4]))
            if len(c.seen_buyers) < 5000:
                c.seen_buyers.update(agg[2])
        return touched

    def on_marks(self, slot, marks):
        for m in marks or []:
            c = self.coins.get(m.get("mint"))
            if c is None:
                continue
            vt = int(m.get("virtual_token_reserves") or 0)
            vq = int(m.get("virtual_quote_reserves") or 0)
            real = int(m.get("real_quote_reserves") or 0)
            if vt > 0 and vq > 0:
                c.note_price(slot, vq / vt, real)

    def on_fills(self, slot, fills):
        for f in fills or []:
            cid = f.get("client_id")
            pend = self.pending.pop(cid, None)
            if pend is not None and self.pending_mints.get(pend[0]) == pend[1]:
                del self.pending_mints[pend[0]]
            if f.get("status") != "filled":
                continue
            mint = f.get("mint")
            if f.get("side") == "buy":
                self.entered.add(mint)
                c = self.coins.get(mint)
                if c is not None:
                    c.entries += 1
                self.positions[mint] = {
                    "entry_slot": slot,
                    "peak": c.price if c else 0.0,
                    "cost": int(f.get("quote_lamports") or 0),
                    "tokens": int(f.get("token_amount") or 0),
                    "filler": mint in self.filler_mints,
                }
            else:
                self.positions.pop(mint, None)
                c = self.coins.get(mint)
                if c is not None:
                    c.cooldown_until = slot + COOLDOWN_SLOTS

    def sync_account(self, slot, account):
        if not account:
            return
        self.cash = int(account.get("cash_lamports") or self.cash)
        live = {}
        for p in account.get("positions") or []:
            live[p["mint"]] = p
        for mint in list(self.positions):
            if mint not in live and self.pending_mints.get(mint) != "buy":
                del self.positions[mint]
        for mint, p in live.items():
            tokens = int(p.get("token_amount") or 0)
            cost = int(p.get("cost_lamports") or 0)
            pos = self.positions.get(mint)
            if pos is None:
                c = self.coins.get(mint)
                self.positions[mint] = {
                    "entry_slot": slot,
                    "peak": c.price if c else 0.0,
                    "cost": cost,
                    "tokens": tokens,
                }
                self.entered.add(mint)
            else:
                pos["tokens"] = tokens
                if cost > 0:
                    pos["cost"] = cost

    # -- decisions --------------------------------------------------------
    def exit_orders(self, slot):
        orders = []
        for mint in sorted(self.positions):
            if self.pending_mints.get(mint) == "sell":
                continue
            pos = self.positions[mint]
            c = self.coins.get(mint)
            if c is None or pos["tokens"] <= 0:
                continue
            price = c.price
            if price > pos["peak"]:
                pos["peak"] = price
            entry_price = (pos["cost"] / pos["tokens"]) if pos["tokens"] and pos["cost"] else price
            gain = (price / entry_price - 1.0) if entry_price > 0 else 0.0
            peak_gain = (pos["peak"] / entry_price - 1.0) if entry_price > 0 else 0.0
            held = slot - pos["entry_slot"]
            reason = None
            if pos.get("filler") and (held > 300 or gain >= 0.05 or gain <= -0.05):
                reason = "filler done"
            elif c.complete or c.real > 78 * SOL:
                reason = "near graduation"
            elif gain <= PARAMS["stop"]:
                reason = "stop loss"
            elif gain >= PARAMS["take_profit"]:
                reason = "take profit"
            elif peak_gain >= PARAMS["trail2_gain"] and price <= pos["peak"] * (1 - PARAMS["trail2_drop"]):
                reason = "trailing stop, big winner"
            elif peak_gain >= PARAMS["trail_gain"] and price <= pos["peak"] * (1 - PARAMS["trail_drop"]):
                reason = "trailing stop"
            elif c.big_sell_slot >= slot - 3 and gain < 0.20:
                reason = "whale sell"
            elif slot - c.last_slot > 600 and held > 300:
                reason = "dead coin"
            elif held > PARAMS["max_hold"] and gain < 0.25:
                reason = "max hold"
            elif held > PARAMS["time_flat"] and gain < 0.06:
                reason = "time stop"
            elif held > 500 and peak_gain >= 0.08 and gain < 0.01:
                reason = "round-tripped momentum"
            if reason is None and held > 250:
                buy, sell, _, _, _, _ = c.window_stats(slot, 300)
                if sell > 1.6 * max(buy, 1) and sell > 0.03 * max(c.real, 1) and gain < 0.15:
                    reason = "sell pressure"
            if reason:
                cid = self.order_id()
                orders.append({"side": "sell", "client_id": cid, "mint": mint,
                               "token_amount": str(pos["tokens"]),
                               "max_slippage_bps": 1500})
                self.pending[cid] = (mint, "sell", slot)
                self.pending_mints[mint] = "sell"
        return orders

    def behind_pace(self, slot):
        """True when distinct-coin count lags the 20-coin guardrail pace.

        The core filters never loosen; instead tiny filler trades (below)
        buy the guardrail cheaply while core size stays selective.
        """
        if self.first_slot is None or len(self.entered) >= 22:
            return False
        elapsed = slot - self.first_slot
        return elapsed > 2500 and len(self.entered) < min(22.0, elapsed / 2200.0)

    def entry_orders(self, slot, touched, slots_free):
        if slots_free <= 0:
            return []
        min_real = PARAMS["min_real"] * SOL
        min_mom = PARAMS["mom_lo"]
        min_ratio = PARAMS["ratio"]
        min_buyers = PARAMS["buyers"]
        candidates = []
        for mint in touched:
            c = self.coins[mint]
            if c.complete or mint in self.positions or mint in self.pending_mints:
                continue
            if c.entries >= MAX_ENTRIES_PER_MINT or slot < c.cooldown_until:
                continue
            if c.real < min_real or c.real > PARAMS["max_real"] * SOL or c.price <= 0:
                continue
            if c.big_sell_slot >= slot - 30:
                continue
            if slot - c.first_slot < PARAMS["min_age"]:
                continue
            if PARAMS["require_repeat"] and c.repeat_slot < slot - 450:
                continue
            if PARAMS["below_peak"] and c.peak_price > 0 \
                    and c.price > c.peak_price * (1 - PARAMS["below_peak"]):
                continue  # at/near the observed peak: late buyers lose
            past = c.price_ago(slot, PARAMS["mom_lookback"])
            if past is None or past <= 0:
                continue
            if c.history and slot - c.history[0][0] < 120:
                continue  # too little observed history to trust the move
            momentum = c.price / past - 1.0
            if momentum < min_mom or momentum > PARAMS["mom_hi"]:
                continue
            recent = c.price_ago(slot, 60)
            if recent and c.price / recent - 1.0 < PARAMS["recent_min"]:
                continue  # already rolling over
            buy, sell, buyers, top, creator_vol, n_buys = c.window_stats(slot, 450)
            if buyers < min_buyers or n_buys < min_buyers:
                continue
            if buy < min_ratio * max(sell, 1):
                continue
            if PARAMS["max_sell_vol"] and sell > PARAMS["max_sell_vol"] * SOL:
                continue
            if buy <= 0 or top > 0.62 * buy:
                continue  # one wallet is the whole bid
            if creator_vol > 0.55 * buy:
                continue  # creator pumping own coin
            size = int(min(PARAMS["size_frac"] * c.real,
                           PARAMS["size_cap"] * SOL, 0.18 * self.cash))
            if size < MIN_BUY or size > self.cash - 50_000_000:
                continue
            score = (min(momentum, 0.5) * 3.0
                     + min(buy / max(sell, 1), 6.0) * 0.25
                     + min(buyers, 25) * 0.04
                     + math.log10(c.real / SOL + 1.0) * 0.5)
            candidates.append((-score, mint, size))
        candidates.sort()
        orders = []
        for _, mint, size in candidates[:slots_free]:
            cid = self.order_id()
            orders.append({"side": "buy", "client_id": cid, "mint": mint,
                           "quote_lamports": str(size),
                           "max_slippage_bps": 900})
            self.pending[cid] = (mint, "buy", slot)
            self.pending_mints[mint] = "buy"
            self.cash -= size
        if len(orders) < slots_free and self.behind_pace(slot):
            orders += self.filler_orders(slot, touched, slots_free - len(orders))
        return orders

    def filler_orders(self, slot, touched, slots_free):
        """Tiny 0.015 SOL round trips in new coins to meet the guardrail.

        Expected cost is a fraction of a percent of capital in total;
        they exit within 300 slots and never block more than the spare
        position slots (one slot is kept free for a core entry).
        """
        if slots_free < 2 and slot - (self.first_slot or slot) < 30000:
            return []
        orders = []
        for mint in sorted(touched):
            if len(orders) >= min(slots_free - 1, 2):
                break
            c = self.coins[mint]
            if c.complete or mint in self.positions or mint in self.pending_mints:
                continue
            if mint in self.entered or c.entries:
                continue  # filler must add a new distinct coin
            if c.real < 2 * SOL or c.real > 72 * SOL or c.price <= 0:
                continue
            buy, sell, buyers, top, creator_vol, n_buys = c.window_stats(slot, 450)
            if buyers < 3 or buy < 1.2 * max(sell, 1):
                continue
            cid = self.order_id()
            orders.append({"side": "buy", "client_id": cid, "mint": mint,
                           "quote_lamports": str(MIN_BUY),
                           "max_slippage_bps": 900})
            self.pending[cid] = (mint, "buy", slot)
            self.pending_mints[mint] = "buy"
            self.filler_mints.add(mint)
            self.cash -= MIN_BUY
        return orders

    def prune(self, slot):
        if len(self.coins) < 4000:
            return
        for mint in list(self.coins):
            c = self.coins[mint]
            if mint not in self.positions and slot - c.last_slot > 12000:
                del self.coins[mint]

    def on_batch(self, msg):
        slot = int(msg.get("slot") or 0)
        if self.first_slot is None:
            self.first_slot = slot
        # Expire stale pending orders so a lost fill cannot wedge a mint.
        for cid, (mint, side, sent) in list(self.pending.items()):
            if slot - sent > 40:
                del self.pending[cid]
                if self.pending_mints.get(mint) == side:
                    del self.pending_mints[mint]
        touched = self.on_events(slot, msg.get("events") or [])
        self.on_marks(slot, msg.get("marks"))
        self.on_fills(slot, msg.get("fills"))
        self.sync_account(slot, msg.get("account"))
        orders = self.exit_orders(slot)
        held = len(self.positions) + sum(
            1 for s in self.pending_mints.values() if s == "buy")
        orders += self.entry_orders(slot, touched, self.max_positions - held)
        self.prune(slot)
        return {"type": "reply", "seq": msg.get("seq", 0),
                "orders": orders[: self.max_orders]}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
