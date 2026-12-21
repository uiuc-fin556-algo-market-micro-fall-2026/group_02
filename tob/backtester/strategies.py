"""Strategies."""
import math

from .data import NS
from .engine import Strategy


class LinearLeadLagTaker(Strategy):
    """The most basic cross-venue taker: TLT fair value is linear in the ZB mid.

        fair = beta * ZB_mid + offset

    `offset` is a time-decayed EWMA of (TLT_mid - beta * ZB_mid), so it follows the
    slow-moving basis but not a sudden ZB move. When ZB jumps, fair moves by
    beta * dZB at once, while TLT's quote is still stale:

        fair - TLT_ask > edge  ->  buy  `clip` at the ask (IOC)
        TLT_bid - fair > edge  ->  sell `clip` at the bid (IOC)

    up to +/- max_pos shares. No exits other than the opposite signal and the
    engine's end-of-day flatten. With leader_only (default) it only acts when a ZB
    quote arrives, so every trade is a reaction to a ZB tick.
    """

    def __init__(self, beta, edge=0.01, clip=100, max_pos=500, halflife_s=10.0,
                 leader="ZB", follower="TLT", leader_only=True):
        self.beta, self.edge, self.clip, self.max_pos = beta, edge, clip, max_pos
        self.tau = halflife_s * NS / math.log(2)
        self.leader, self.follower = leader, follower
        self.leader_only = leader_only   # only act on a leader (ZB) update, not on TLT's own ticks

    def on_day_start(self, ctx, day):
        self.offset = None
        self.last_t = None

    def on_quote(self, ctx, name, bid, ask, bsz, asz):
        lead, foll = ctx.book.get(self.leader), ctx.book.get(self.follower)
        if lead is None or foll is None:
            return
        lead_mid = (lead[0] + lead[1]) / 2
        fbid, fask = foll[0], foll[1]
        resid = (fbid + fask) / 2 - self.beta * lead_mid

        # Fair value uses the offset from *before* this update, so a fresh ZB move shows up as edge
        if self.offset is None:
            self.offset, self.last_t = resid, ctx.now
            return
        fair = self.beta * lead_mid + self.offset

        if ctx.can_trade and not ctx.pending and (name == self.leader or not self.leader_only):
            if fair - fask > self.edge and ctx.position < self.max_pos:
                ctx.send(+1, min(self.clip, self.max_pos - ctx.position), fask, "buy")
            elif fbid - fair > self.edge and ctx.position > -self.max_pos:
                ctx.send(-1, min(self.clip, self.max_pos + ctx.position), fbid, "sell")

        a = 1.0 - math.exp(-(ctx.now - self.last_t) / self.tau)
        self.offset += a * (resid - self.offset)
        self.last_t = ctx.now
