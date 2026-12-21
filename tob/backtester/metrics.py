"""Performance summaries for backtest results."""
import numpy as np
import pandas as pd

from .data import MS, NS

MARKOUT_MS = [0, 10, 100, 1000, 10_000, 60_000]


def fills_frame(results):
    rows = []
    for r in results:
        for f in r.fills:
            rows.append({"day": r.day, "t": f.t, "side": int(f.side), "qty": f.qty, "price": f.price,
                         "fee": f.fee, "latency_ms": (f.t - f.sent_t) / MS, "tag": f.tag})
    return pd.DataFrame(rows)


def markouts(results, horizons_ms=MARKOUT_MS):
    """Share-weighted average of side * (TLT mid at fill + h - fill price), in cents/share.
    h = 0 is minus the half-spread paid; a taker with real edge sees this climb above 0."""
    num, den = np.zeros(len(horizons_ms)), 0
    for r in results:
        fs = [f for f in r.fills if f.tag in ("buy", "sell")]   # entries only
        if not fs:
            continue
        q = r.traded_quotes
        t = np.array([f.t for f in fs])
        side = np.array([f.side for f in fs], float)
        qty = np.array([f.qty for f in fs], float)
        px = np.array([f.price for f in fs])
        for k, h in enumerate(horizons_ms):
            i = q.index_at(t + int(h * MS))
            mid = (q.bid[i] + q.ask[i]) / 2
            num[k] += np.sum(qty * side * (mid - px))
        den += qty.sum()
    return pd.Series(100 * num / max(den, 1), index=[f"{h}ms" for h in horizons_ms], name="markout_c")


def daily_frame(results):
    return pd.DataFrame([{
        "day": r.day, "orders": r.orders_sent, "fills": r.orders_filled,
        "shares": sum(f.qty for f in r.fills if f.tag != "flatten"),
        "pnl_gross": r.pnl_gross, "fees": r.fees, "pnl_net": r.pnl_net,
    } for r in results]).set_index("day")


def summary(results):
    d = daily_frame(results)
    net = d.pnl_net
    eq = net.cumsum()
    shares = d.shares.sum()
    return pd.Series({
        "days": len(d),
        "orders": d.orders.sum(),
        "fill_rate": d.fills.sum() / max(d.orders.sum(), 1),
        "shares": shares,
        "pnl_gross": d.pnl_gross.sum(),
        "fees": d.fees.sum(),
        "pnl_net": net.sum(),
        "gross_c_per_share": 100 * d.pnl_gross.sum() / max(shares, 1),
        "net_c_per_share": 100 * net.sum() / max(shares, 1),
        "win_days": (net > 0).mean(),
        "sharpe_ann": net.mean() / net.std() * np.sqrt(252) if net.std() > 0 else np.nan,
        "max_drawdown": (eq.cummax() - eq).max(),
    })
