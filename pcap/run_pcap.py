"""First study with the pcap backtester.

    python pcap/run_pcap.py            (writes pcap/results/)

1. Clock check: fit the 1 s signal model (tob/research/signal_regression.py) with ZB stamped
   by CME TransactTime (what the old CSVs used) and by capture time (when CME really sent
   it). TransactTime runs ahead of publication, most of all on large events, so it leaks
   future ZB moves into the past.
2. SignalTaker on the test days under each clock.
3. Engine agreement: the top-of-book engine vs the pcap engine on the TransactTime clock,
   same coefficients and settings.
4. Latency sweep (capture clock).
5. QueueProbe: passive orders at the touch (queue model, adverse selection).
"""
import os
import sys
import time

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import pcapbt as P                                         # noqa: E402

sys.path.insert(0, os.path.join(P.PROJECT, "tob", "research"))
import signal_regression as SR                             # noqa: E402
from backtester import cpp as TOBCPP                       # noqa: E402
from backtester.data import available_days, load_day                       # noqa: E402
from backtester.metrics import markouts, summary           # noqa: E402

OUT = os.path.join(HERE, "results")
TRAIN_END = "20250301"     # train on February, test on March-April
EDGES = [0.0, 0.1, 0.2, 0.3]
SIGNAL = dict(strategy=1, exit_edge=0.5, max_hold_ms=0, clip=100, max_pos=100,
              cme_latency_ms=4.0, nasdaq_feed_latency_ms=0.02, order_latency_ms=0.02)
CLOCKS = {"capture": 0, "transact": 1}


def quotes(day, clock):
    zb = P.load_tob(day, "zb", clock="exchange" if clock == "transact" else "capture")
    if clock == "transact":
        zb.t = np.maximum.accumulate(zb.t)
    return {"TLT": P.load_tob(day, "tlt"), "ZB": zb}


def fit(days, clock):
    """Coefficients on all `days`, and R^2 when fitting the first 2/3 and validating on the rest."""
    frames = [SR.frame(d, quotes(d, clock), 1000).dropna() for d in days]
    cut = len(frames) * 2 // 3
    tr, va = pd.concat(frames[:cut]), pd.concat(frames[cut:])
    p = SR.predict(va, SR.fit(tr))
    r2 = 1 - np.sum((va.y - p) ** 2) / np.sum((va.y - va.y.mean()) ** 2)
    return SR.fit(pd.concat(frames)), r2


def row(res, **extra):
    s, m = summary(res), markouts(res, [0, 1000, 10_000])
    return {**extra, "orders": s.orders, "shares": s.shares, "gross_c_sh": s.gross_c_per_share,
            "net_c_sh": s.net_c_per_share, "pnl_net": s.pnl_net, "mk_0ms": m.iloc[0], "mk_1s": m.iloc[1],
            "mk_10s": m.iloc[2]}


def main():
    np.seterr(all="ignore")
    pd.set_option("display.width", 200, "display.max_columns", 30)
    os.makedirs(OUT, exist_ok=True)
    P.build()
    days = P.days()
    train, test = [d for d in days if d < TRAIN_END], [d for d in days if d >= TRAIN_END]
    print(f"{len(days)} days with both pcaps; train {train[0]}..{train[-1]}, test {test[0]}..{test[-1]}")
    print("excluded, capture does not cover the session:", P.broken_days())
    fm = pd.Series({d: P.front_symbol(d) for d in days})
    print("ZB front month:", {k: f"{v.index[0]}..{v.index[-1]}" for k, v in fm.groupby(fm)})

    # 1. clock check -------------------------------------------------------------------
    coefs, fits = {}, []
    for clock in CLOCKS:
        b, r2 = fit(train, clock)
        coefs[clock] = {f"c{i}": float(v) for i, v in enumerate(b)}
        fits.append(pd.Series(b, ["const"] + SR.FEATURES, name=f"{clock} (R2 {r2:.3f})"))
    print("\n1. Model coefficients by ZB clock (validation R^2: fit the first 2/3 of train days, test the rest)")
    print(pd.concat(fits, axis=1).round(3).to_string())

    # 2. SignalTaker on test days under each clock ---------------------------------------
    rows = []
    t0 = time.time()
    for clock, flag in CLOCKS.items():
        res = P.run_many(test, [SIGNAL | coefs[clock] | {"cme_clock": flag, "entry_edge": e} for e in EDGES])
        rows += [row(res[str(i)], clock=clock, entry_edge=e) for i, e in enumerate(EDGES)]
    sig = pd.DataFrame(rows)
    print(f"\n2. SignalTaker, test days ({len(EDGES) * 2} runs in {time.time() - t0:.1f}s); markouts in cents/share")
    print(sig.round(3).to_string(index=False))

    # 3. engine agreement (only February has the old top-of-book CSVs; in-sample is fine here) --
    e = 0.1
    agree_days = [d for d in days if d in set(available_days())]
    pc = P.run_many(agree_days, [SIGNAL | coefs["transact"] | {"cme_clock": 1, "entry_edge": e}])["0"]
    tob_data = {d: load_day(d, ("TLT", "ZB")) for d in agree_days}
    tob_cfg = dict(strategy=1, all_updates=1, clip=100, max_pos=100, entry_edge=e, exit_edge=0.5, max_hold_ms=0,
                   tlt_latency_ns=20_000, zb_latency_ns=4_000_000, order_latency_ns=20_000) | coefs["transact"]
    tb = TOBCPP.run_many(tob_data, agree_days, [tob_cfg])["0"]
    agree = pd.DataFrame([row(tb, engine="top-of-book CSVs"), row(pc, engine="pcap, TransactTime clock")])
    print(f"\n3. Engine agreement on {len(agree_days)} February days (entry_edge {e}, same coefficients and clock):")
    print(agree.round(3).to_string(index=False))

    # 4. latency (capture clock) ------------------------------------------------------------
    lats = [0.0, 1.0, 2.0, 4.0, 10.0]
    sw = P.run_many(test, [SIGNAL | coefs["capture"] | {"cme_latency_ms": l, "entry_edge": 0.0} for l in lats])
    lat = pd.DataFrame([row(sw[str(i)], cme_latency_ms=l) for i, l in enumerate(lats)])
    print("\n4. SignalTaker by CME->Carteret latency (capture clock, entry_edge 0):")
    print(lat.round(3).to_string(index=False))

    # 4b. by month (capture clock, entry_edge 0, 4 ms) ------------------------------------------
    base = sw[str(lats.index(4.0))]
    by_month = pd.DataFrame([row([r for r in base if r.day[:6] == m], month=m) for m in sorted({d[:6] for d in test})])
    print("\n4b. SignalTaker by month (capture clock, entry_edge 0, 4 ms):")
    print(by_month.round(3).to_string(index=False))

    # 5. QueueProbe ---------------------------------------------------------------------------
    probe = dict(strategy=2, clip=100, probe_every_s=60, probe_timeout_s=30, order_latency_ms=0.02,
                 nasdaq_feed_latency_ms=0.02)
    pr = P.run_many(days, [probe])["0"]
    f = pd.DataFrame([{"day": r.day, "t": x.t, "side": x.side, "qty": x.qty, "maker": x.maker,
                       "sent_t": x.sent_t, "ahead": x.ahead_at_entry, "tag": x.tag} for r in pr for x in r.fills])
    ent = f[f.tag.isin(["buy", "sell"])]
    entries_sent = sum(r.orders_sent for r in pr) - (f.tag != "buy").sum() + (f.tag == "sell").sum()
    wait = (ent.t - ent.sent_t) / 1e9
    s, m = summary(pr), markouts(pr)
    print("\n5. QueueProbe: join the touch with 100 shares (post-only), cancel after 30 s; exit passively")
    print(f"   entry fills {len(ent):,} ({len(ent) / len(days):.0f}/day); joined behind median "
          f"{ent.ahead.median():,.0f} shares (90%: {ent.ahead.quantile(.9):,.0f}); send-to-fill median "
          f"{wait.median():.1f} s (90%: {wait.quantile(.9):.1f} s)")
    print(f"   fills by tag: {f.tag.value_counts().to_dict()}")
    print("   entry markouts vs mid, cents/share (+0.5 at the instant of a 1c-spread fill = half spread earned):")
    print("  ", m.round(3).to_dict())
    print(f"   net {s.pnl_net:,.0f} $ on {s.shares:,.0f} shares = {s.net_c_per_share:.3f} c/share "
          f"(gross {s.gross_c_per_share:.3f}, fees incl. 0.20c rebate {100 * s.fees / s.shares:.3f})")
    print(f"   ITCH messages for unknown orders: {sum(r.itch_missing for r in pr)}")
    pm = pd.DataFrame([row([r for r in pr if r.day[:6] == m], month=m) for m in sorted({d[:6] for d in days})])
    print("   by month:")
    print(pm.round(3).to_string(index=False))

    sig.to_csv(os.path.join(OUT, "signal_by_clock.csv"), index=False)
    agree.to_csv(os.path.join(OUT, "engine_agreement.csv"), index=False)
    lat.to_csv(os.path.join(OUT, "signal_latency.csv"), index=False)
    by_month.to_csv(os.path.join(OUT, "signal_by_month.csv"), index=False)
    pm.to_csv(os.path.join(OUT, "queue_probe_by_month.csv"), index=False)
    f.to_csv(os.path.join(OUT, "queue_probe_fills.csv"), index=False)


if __name__ == "__main__":
    main()
