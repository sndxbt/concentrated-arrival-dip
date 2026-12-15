# Concentrated-arrival dip bot for the pump.fun replay.
# Idea: the launches that complete tend to gather real SOL reserve very
# fast, in few trades, from few hands, before the creator sells. Buying
# that first vertical move is buying the top, so this bot only records
# the arrival quality, waits for the first real dip while the reserve
# holds, and buys the dip once fresh buyers show up again.
import sys
import json
from collections import deque

LAM = 1_000_000_000

# arrival quality: reserve gathered fast, in few trades
ARRIVE_REAL = 26.0      # strong arrival, full size
ARRIVE_WEAK = 17.0      # weaker arrival, reduced size
WEAK_SCALE = 0.35
ARRIVE_AGE = 180
ARRIVE_TRADES = 30
# dip entry shape
REAL_MIN = 9.0
REAL_MAX = 70.0
AGE_MAX = 7200          # seconds since CreateEvent
DIP_MIN = 0.22          # price this far below its peak
DIP_MAX = 0.48          # but not a collapse
RESERVE_HOLD = 0.60     # real reserve vs its own peak
CREATOR_SELL_MAX = 0.20
BUY_SOL_MIN = 0.70      # buy volume in the last minute
BUYERS_MIN = 5          # distinct fresh buyers in the last minute
FRESH_SEC = 25          # mint must have traded this recently
COOLDOWN = 3600         # never re-enter a mint we already left
# sizing
POS_CAP = 2.0           # SOL per mint, all adds included
ORDER_MAX = 0.75
ORDER_FRAC = 0.0092     # stay under the 1%-of-real-reserve order cap
ADD_GAP = 10            # seconds between adds on one mint
ADD_CONFIRM = 1.03      # price vs average cost before adding
ADD_REAL_STEP = 1.15    # reserve must grow this much between adds
ENTRY_ORDERS = 2        # cap-sized orders stacked on a strong arrival
# exits
TAKE_PROFIT = 0.17
TP_FRAC = 1.0           # bank the whole position at take-profit
RUNNER_TP = 0.60
TRAIL = 0.12
RUNNER_TRAIL = 0.20
STOP = 0.10
TIME_STOP = 1200
TIME_RET = 0.03
MAX_HOLD = 5400
EXIT_REAL = 80.0


class Mint:
    __slots__ = ("birth", "creator", "created", "trades", "peak", "price",
                 "real", "complete", "creator_sell", "recent", "last_ts",
                 "peak_real", "arrived")

    def __init__(self, ts, creator, created):
        self.birth = ts
        self.creator = creator
        self.created = created
        self.trades = 0
        self.peak = 0.0
        self.price = 0.0
        self.real = 0.0
        self.complete = False
        self.creator_sell = 0.0
        self.recent = deque()
        self.last_ts = ts
        self.peak_real = 0.0
        self.arrived = 0


class Bot:
    def __init__(self):
        self.mints = {}
        self.pending = {}       # client_id -> (mint, side, slot)
        self.pos_meta = {}      # mint -> [first_ts, peak_price, last_add_ts, last_add_real]
        self.left_at = {}       # mint -> ts we sold out (cooldown)
        self.cash = 10 * LAM
        self.positions = {}     # mint -> (tokens, cost_lamports)
        self.counter = 0
        self.now = 0
        self.slot = 0

    def client_id(self):
        self.counter += 1
        return "ca-%d" % self.counter

    def on_event(self, e):
        try:
            kind = e.get("event")
            mint = e.get("mint")
            ts = int(e.get("timestamp") or e.get("block_time") or self.now)
            if not mint:
                return
            self.now = max(self.now, ts)
            if kind == "CreateEvent":
                if mint not in self.mints:
                    self.mints[mint] = Mint(ts, e.get("creator"), True)
                return
            st = self.mints.get(mint)
            if st is None:
                st = Mint(ts, e.get("creator"), False)
                self.mints[mint] = st
            if kind == "CompleteEvent":
                st.complete = True
                return
            if kind != "TradeEvent":
                return
            vs = int(e.get("virtual_sol_reserves") or 0)
            vt = int(e.get("virtual_token_reserves") or 0)
            if vt <= 0 or vs <= 0:
                return
            st.trades += 1
            st.last_ts = ts
            st.price = vs / vt
            st.real = int(e.get("real_sol_reserves") or 0) / LAM
            if st.price > st.peak:
                st.peak = st.price
            if st.real > st.peak_real:
                st.peak_real = st.real
            if (st.created and ts - st.birth <= ARRIVE_AGE
                    and st.trades <= ARRIVE_TRADES):
                if st.real >= ARRIVE_REAL:
                    st.arrived = 2
                elif st.real >= ARRIVE_WEAK and st.arrived < 1:
                    st.arrived = 1
            sol = int(e.get("sol_amount") or 0) / LAM
            is_buy = bool(e.get("is_buy"))
            user = e.get("user")
            if not is_buy and user is not None and user == st.creator:
                st.creator_sell += sol
            st.recent.append((ts, is_buy, sol, user))
            while st.recent and st.recent[0][0] < ts - 180:
                st.recent.popleft()
        except Exception:
            return

    def on_batch(self, msg):
        self.slot = int(msg.get("slot") or self.slot)
        for e in msg.get("events") or []:
            if isinstance(e, dict):
                self.on_event(e)
        for f in msg.get("fills") or []:
            if isinstance(f, dict):
                self.pending.pop(f.get("client_id"), None)
        acct = msg.get("account") or {}
        try:
            self.cash = int(acct.get("cash_lamports") or self.cash)
        except Exception:
            pass
        self.positions = {}
        for p in acct.get("positions") or []:
            try:
                tok = int(p.get("token_amount") or 0)
                if tok > 0:
                    self.positions[p["mint"]] = (tok, int(p.get("cost_lamports") or 0))
            except Exception:
                continue
        # expire stale pending orders so a lost fill cannot lock a seat
        for cid in [c for c, v in self.pending.items() if self.slot - v[2] > 400]:
            del self.pending[cid]
        for mint in list(self.pos_meta):
            if mint not in self.positions and not self._pending_side(mint, "buy"):
                del self.pos_meta[mint]
        orders = []
        orders.extend(self._exits())
        orders.extend(self._entries(16 - len(orders)))
        return orders[:16]

    def _pending_side(self, mint, side):
        for m, s, _ in self.pending.values():
            if m == mint and s == side:
                return True
        return False

    def _meta(self, mint, price):
        meta = self.pos_meta.get(mint)
        if meta is None:
            meta = [self.now, price, 0, 0.0, 0]
            self.pos_meta[mint] = meta
        if price > meta[1]:
            meta[1] = price
        return meta

    def _exits(self):
        orders = []
        for mint in sorted(self.positions):
            st = self.mints.get(mint)
            if st is None or st.price <= 0 or self._pending_side(mint, "sell"):
                continue
            tokens, cost = self.positions[mint]
            if tokens <= 0 or cost <= 0:
                continue
            avg = cost / tokens
            ret = st.price / avg - 1.0
            meta = self._meta(mint, st.price)
            held = self.now - meta[0]
            trail_dd = st.price / meta[1] - 1.0 if meta[1] > 0 else 0.0
            frac = 0.0
            if st.complete or st.real >= EXIT_REAL:
                frac = 1.0
            elif ret <= -STOP:
                frac = 1.0
            elif meta[4] == 0 and ret >= TAKE_PROFIT:
                frac = TP_FRAC
                meta[4] = 1
            elif meta[4] == 1 and ret >= RUNNER_TP:
                frac = 1.0
            elif ret > 0 and trail_dd <= -(RUNNER_TRAIL if meta[4] else TRAIL):
                frac = 1.0
            elif held > TIME_STOP and ret < TIME_RET:
                frac = 1.0
            elif held > MAX_HOLD:
                frac = 1.0
            if frac > 0:
                cid = self.client_id()
                amount = tokens if frac >= 1.0 else max(1, int(tokens * frac))
                orders.append({"side": "sell", "client_id": cid, "mint": mint,
                               "token_amount": str(amount), "max_slippage_bps": 1800})
                self.pending[cid] = (mint, "sell", self.slot)
                if frac >= 1.0:
                    self.left_at[mint] = self.now
        return orders

    def _buy_order(self, mint, quote_sol, real=0.0):
        quote = int(quote_sol * LAM)
        if quote < 11_000_000:
            return None
        cid = self.client_id()
        self.pending[cid] = (mint, "buy", self.slot)
        meta = self.pos_meta.get(mint)
        if meta is not None:
            meta[2] = self.now
            meta[3] = real
        return {"side": "buy", "client_id": cid, "mint": mint,
                "quote_lamports": str(quote), "max_slippage_bps": 1200}

    def _entries(self, room):
        if room <= 0:
            return []
        orders = []
        cash_sol = self.cash / LAM
        # adds on held mints first: price confirming, reserve growing
        for mint in sorted(self.positions):
            if len(orders) >= room:
                break
            st = self.mints.get(mint)
            if st is None or st.complete or st.price <= 0:
                continue
            if self._pending_side(mint, "buy") or self._pending_side(mint, "sell"):
                continue
            tokens, cost = self.positions[mint]
            cap = POS_CAP if st.arrived >= 2 else POS_CAP * WEAK_SCALE
            if tokens <= 0 or cost / LAM >= cap:
                continue
            meta = self._meta(mint, st.price)
            if self.now - meta[2] < ADD_GAP and meta[2] > 0:
                continue
            if meta[3] > 0 and st.real < meta[3] * ADD_REAL_STEP:
                continue
            if st.price < (cost / tokens) * ADD_CONFIRM:
                continue
            if st.real < 6.0 or st.creator_sell > CREATOR_SELL_MAX:
                continue
            quote = min(ORDER_FRAC * st.real, ORDER_MAX,
                        cap - cost / LAM, cash_sol - 0.05)
            order = self._buy_order(mint, quote, st.real)
            if order:
                orders.append(order)
                cash_sol -= quote
        # fresh concentrated arrivals
        seats = len(self.positions) + len(
            {m for m, s, _ in self.pending.values()
             if s == "buy" and m not in self.positions})
        candidates = []
        for mint, st in self.mints.items():
            if mint in self.positions or st.complete or not st.created:
                continue
            if self.now - st.last_ts > FRESH_SEC:
                continue
            if self.now - self.left_at.get(mint, -10**9) < COOLDOWN:
                continue
            if self._pending_side(mint, "buy"):
                continue
            if not st.arrived:
                continue
            if not (REAL_MIN <= st.real <= REAL_MAX):
                continue
            if self.now - st.birth > AGE_MAX:
                continue
            if st.creator_sell > CREATOR_SELL_MAX or st.peak <= 0:
                continue
            dip = 1.0 - st.price / st.peak
            if not (DIP_MIN <= dip <= DIP_MAX):
                continue
            if st.peak_real <= 0 or st.real < RESERVE_HOLD * st.peak_real:
                continue
            buy_sol = 0.0
            buyers = set()
            for ts, is_buy, sol, user in st.recent:
                if ts >= self.now - 60 and is_buy:
                    buy_sol += sol
                    buyers.add(user)
            if buy_sol < BUY_SOL_MIN or len(buyers) < BUYERS_MIN:
                continue
            candidates.append((-st.real, mint))
        candidates.sort()
        for _, mint in candidates:
            if len(orders) >= room or seats >= 5:
                break
            st = self.mints[mint]
            cap = POS_CAP if st.arrived >= 2 else POS_CAP * WEAK_SCALE
            scale = 1.0 if st.arrived >= 2 else WEAK_SCALE
            stack = ENTRY_ORDERS if st.arrived >= 2 else 1
            placed = 0.0
            for _ in range(stack):
                if len(orders) >= room or placed >= cap:
                    break
                quote = min(ORDER_FRAC * st.real * scale, ORDER_MAX,
                            cap - placed, cash_sol - 0.05)
                order = self._buy_order(mint, quote, st.real)
                if not order:
                    break
                orders.append(order)
                cash_sol -= quote
                placed += quote
            if placed > 0:
                seats += 1
                self.pos_meta[mint] = [self.now, st.price, self.now, st.real, 0]
        return orders

    def prune(self):
        if len(self.mints) < 4000:
            return
        for mint in [m for m, st in self.mints.items()
                     if self.now - st.last_ts > 10800 and m not in self.positions]:
            del self.mints[mint]


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            try:
                bot.cash = int((msg.get("capital") or {}).get("lamports") or bot.cash)
            except Exception:
                pass
            continue
        if kind == "done":
            break
        if kind != "batch":
            continue
        try:
            orders = bot.on_batch(msg)
        except Exception:
            orders = []
        bot.prune()
        reply = {"type": "reply", "seq": msg.get("seq"), "orders": orders}
        out.write(json.dumps(reply) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
