"""A small event-driven backtester for taker strategies on top-of-book data.

Timing model (all clocks are the exchanges' matching-engine clocks, assumed in sync):

    exchange event at t  --feed_latency[name]-->  strategy sees it at t + feed_latency
    strategy sends at s  --order_latency------->  order reaches the traded venue at s + order_latency
    fill at exchange     --order_latency------->  strategy hears about it

The strategy sits next to the traded venue (Nasdaq, Carteret), so the TLT feed is
near-instant and the CME feed (Aurora) arrives a few ms late.

Fill model: orders are IOC limit orders. On arrival they fill against the *true*
book in force at that moment (every update, sizes included), up to the displayed
size at the touch, at the touch price, if the touch is at or better than the
limit; otherwise they are cancelled. Our fills do not change the book afterwards
(no impact) and we never lose a race to other takers at the same nanosecond
beyond what the data shows, so this is optimistic for large size.
"""
import heapq
from dataclasses import dataclass, field

import numpy as np

from .data import MS, NS, US, Quotes, at


@dataclass
class Config:
    traded: str = "TLT"
    feed_latency_ns: dict = field(default_factory=lambda: {"TLT": 20 * US, "ZB": 4 * MS})
    order_latency_ns: int = 20 * US
    taker_fee: float = 0.0030          # $/share, Nasdaq remove-liquidity fee
    sec_fee_rate: float = 27.80e-6     # Section 31 fee on sale notional (2025 rate)
    session: tuple = ("09:30", "16:00")
    trade_start: str = "09:31"         # let the book settle after the open
    stop_entry: str = "15:55"          # no new orders after this
    flatten_at: str = "15:58"          # cross the spread to go flat
    warmup_s: int = 60                 # feed starts this long before the session (no trading)
    one_order_at_a_time: bool = True
    all_updates: bool = False          # feed the strategy every update, not only price changes


@dataclass
class Fill:
    t: int          # exchange time of the fill
    side: int       # +1 buy, -1 sell
    qty: int
    price: float
    fee: float
    sent_t: int     # local time the order was sent
    tag: str = ""
    signal: float = float("nan")   # strategy's signal when the order was sent (C++ engine)


class Context:
    """What the strategy can see and do."""

    def __init__(self, engine):
        self._e = engine
        self.now = 0
        self.book = {}          # name -> (bid, ask, bsz, asz) as last seen locally
        self.position = 0       # as acknowledged to the strategy
        self.pending = 0        # orders sent and not yet acknowledged
        self.can_trade = False

    def send(self, side, qty, limit, tag=""):
        """IOC limit order: side +1 buy / -1 sell. Returns False if refused by the engine."""
        return self._e._send(side, int(qty), float(limit), tag)


class Strategy:
    def on_day_start(self, ctx, day):
        pass

    def on_quote(self, ctx, name, bid, ask, bsz, asz):
        pass

    def on_fill(self, ctx, fill):
        pass


@dataclass
class DayResult:
    day: str
    fills: list
    orders_sent: int
    orders_filled: int
    pnl_gross: float
    fees: float
    pnl_net: float
    end_position: int
    traded_quotes: Quotes   # full book of the traded instrument (for markouts)


class Backtester:
    def __init__(self, strategy, config=None):
        self.strategy = strategy
        self.cfg = config or Config()

    # ---- order handling -------------------------------------------------
    def _send(self, side, qty, limit, tag):
        ctx = self.ctx
        if qty <= 0 or not ctx.can_trade or (self.cfg.one_order_at_a_time and ctx.pending):
            return False
        ctx.pending += 1
        self.orders_sent += 1
        arrive = ctx.now + self.cfg.order_latency_ns
        heapq.heappush(self.queue, (arrive, self._seq(), "arrive", (side, qty, limit, ctx.now, tag)))
        return True

    def _seq(self):
        self._n += 1
        return self._n

    def _execute(self, t, side, qty, limit, sent_t, tag, force=False):
        """Match an IOC order against the true book at exchange time t."""
        q = self.tq
        i = q.index_at(t)
        if i < 0:
            return None
        if side > 0:
            px, avail = q.ask[i], q.asz[i]
            ok = force or px <= limit + 1e-9
        else:
            px, avail = q.bid[i], q.bsz[i]
            ok = force or px >= limit - 1e-9
        if not ok:
            return None
        filled = qty if force else min(qty, int(avail))
        fee = filled * self.cfg.taker_fee + (filled * px * self.cfg.sec_fee_rate if side < 0 else 0.0)
        f = Fill(t, side, filled, float(px), fee, sent_t, tag)
        self.position += side * filled
        self.cash -= side * filled * px
        self.fees += fee
        self.fills.append(f)
        return f

    # ---- main loop ------------------------------------------------------
    def run_day(self, day, data):
        cfg = self.cfg
        lo, hi = at(day, cfg.session[0]), at(day, cfg.session[1])
        t_start, t_stop, t_flat = at(day, cfg.trade_start), at(day, cfg.stop_entry), at(day, cfg.flatten_at)

        self.tq = data[cfg.traded]
        self.ctx = ctx = Context(self)
        self.queue, self._n = [], 0
        self.position, self.cash, self.fees = 0, 0.0, 0.0
        self.fills, self.orders_sent = [], 0

        # Strategy feed: price-changing updates only, stamped with local arrival time
        names = list(cfg.feed_latency_ns)
        feeds, arr, src, row = [], [], [], []
        for k, n in enumerate(names):
            q = data[n].slice(lo - cfg.warmup_s * NS, hi)
            if not cfg.all_updates:
                q = q.price_changes()
            feeds.append(q)
            arr.append(q.t + cfg.feed_latency_ns[n])
            src.append(np.full(len(q.t), k, np.int8))
            row.append(np.arange(len(q.t)))
        arr, src, row = np.concatenate(arr), np.concatenate(src), np.concatenate(row)
        order = np.argsort(arr, kind="stable")
        arr, src, row = arr[order], src[order], row[order]
        # Python-native views for a faster loop
        cols = [(q.bid.tolist(), q.ask.tolist(), q.bsz.tolist(), q.asz.tolist()) for q in feeds]

        heapq.heappush(self.queue, (t_flat, self._seq(), "flatten", None))
        self.strategy.on_day_start(ctx, day)
        strat = self.strategy

        def drain(until):
            while self.queue and self.queue[0][0] <= until:
                t, _, kind, payload = heapq.heappop(self.queue)
                if kind == "arrive":
                    side, qty, limit, sent_t, tag = payload
                    f = self._execute(t, side, qty, limit, sent_t, tag)
                    heapq.heappush(self.queue, (t + cfg.order_latency_ns, self._seq(), "ack", f))
                elif kind == "ack":
                    ctx.now = t
                    ctx.pending -= 1
                    if payload is not None:
                        ctx.position += payload.side * payload.qty
                        strat.on_fill(ctx, payload)
                elif kind == "flatten":
                    ctx.can_trade = False
                    if self.position:
                        f = self._execute(t, -np.sign(self.position), abs(self.position), 0.0, t,
                                          "flatten", force=True)
                        ctx.position += f.side * f.qty

        for a, k, r in zip(arr.tolist(), src.tolist(), row.tolist()):
            drain(a)
            ctx.now = a
            ctx.can_trade = t_start <= a < t_stop
            b, s, bs, as_ = cols[k]
            quote = (b[r], s[r], bs[r], as_[r])
            name = names[k]
            ctx.book[name] = quote
            strat.on_quote(ctx, name, *quote)
        drain(hi + NS)

        i = self.tq.index_at(hi)
        mark = (self.tq.bid[i] + self.tq.ask[i]) / 2
        pnl_gross = self.cash + self.position * mark
        return DayResult(day, self.fills, self.orders_sent, sum(1 for f in self.fills if f.tag != "flatten"),
                         pnl_gross, self.fees, pnl_gross - self.fees, self.position, self.tq)

    def run(self, days, loader):
        return [self.run_day(d, loader(d)) for d in days]
