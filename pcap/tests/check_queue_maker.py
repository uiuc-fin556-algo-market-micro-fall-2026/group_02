"""Check QueueMaker's fill-value model against an independent Python computation.

    python pcap/tests/check_queue_maker.py [day ...]

For each order QueueMaker sent passively, the engine logs the model value it acted on.
This recomputes the same value in Python from the top-of-book files, using the fill study's
feature code (as the strategy would see things at the send time), and compares them.
"""
import os
import sys

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import pcapbt as P                                         # noqa: E402
import run_queue as RQ                                     # noqa: E402

sys.path.insert(0, os.path.join(P.PROJECT, "tob", "research"))
import signal_regression as SR                             # noqa: E402

if __name__ == "__main__":
    np.seterr(all="ignore")
    days = sys.argv[1:] or ["20250210", "20250310"]
    b, w = RQ.models()
    cfg = RQ.base_config(b, w)
    res = P.run_many(days, [cfg], keep_quotes=False)["0"]
    diffs = []
    for r in res:
        fills = [f for f in r.fills if f.tag in ("buy", "sell", "exit_passive")]
        o = r.orders
        sent = o[o.tag.isin(["buy", "sell", "exit_passive"])]
        # the logged value is on fills only; for orders, take the fills' rows
        fs = pd.DataFrame([{"order_id": f.order_id, "side": f.side, "price": f.price, "sent_t": f.sent_t,
                            "value": f.signal} for f in fills]).drop_duplicates("order_id")
        q = {"TLT": P.load_tob(r.day, "tlt"), "ZB": P.load_tob(r.day, "zb", clock="capture")}
        s = fs.sent_t.to_numpy()
        f = SR.features_at(q, s)
        pred = SR.predict(f, b)
        side = fs.side.to_numpy()
        tlt = q["TLT"]
        i = tlt.index_at(s - SR.LAT_T)
        px = np.round(fs.price.to_numpy(), 4)
        at_touch = np.where(side > 0, np.isclose(tlt.bid[i], px), np.isclose(tlt.ask[i], px))
        level = np.where(at_touch, np.where(side > 0, tlt.bsz[i], tlt.asz[i]), 0)
        X = np.column_stack([np.ones(len(s)), side * pred, side * f.tlt_imb, side * f.zb_ret_10, side * f.zb_ret_1000,
                             side * f.tlt_ret_1s, np.log1p(level), np.zeros(len(s)), f.spread])
        py = X @ w
        d = np.abs(py - fs.value.to_numpy())
        diffs.append(d)
        print(f"{r.day}: {len(d)} orders with fills; |C++ - Python| median {np.median(d):.2e}, "
              f"99% {np.quantile(d, .99):.2e}, max {d.max():.2e}; within 1e-6: {(d < 1e-6).mean():.1%}")
    d = np.concatenate(diffs)
    ok = (d < 1e-6).mean()
    print(f"\nall: within 1e-6 for {ok:.1%} of {len(d)} orders")
    sys.exit(0 if ok > 0.99 else 1)
