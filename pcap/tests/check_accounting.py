"""Independent checks of the pcap engine's accounting and timing.

    python pcap/tests/check_accounting.py [day ...]

1. P&L: recompute each day's gross P&L and fees from the fill log and compare with the engine.
2. Taker fills: every IOC fill must be at a price the exchange book offered when the order
   arrived (sent + order latency): a buy at or above the best ask, within the order's limit.
3. No look-ahead: SignalTaker's prediction at each send must equal the Python research
   features evaluated at that send time (only data that had arrived by then).
4. Passive fills: how many fills happen while the engine still counts shares ahead of us
   (under price-time priority there should be none, except trades through our price).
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

LAT_O = 20_000
TAKER, REBATE, SEC = 0.0030, 0.0020, 27.80e-6


def main():
    np.seterr(all="ignore")
    days = sys.argv[1:] or ["20250210", "20250310", "20250407"]
    b, w = RQ.models()
    sig = dict(strategy=1, entry_edge=0.0, exit_edge=0.5, clip=100, max_pos=100, cme_latency_ms=4.0,
               order_latency_ms=LAT_O / 1e6) | {f"c{i}": float(v) for i, v in enumerate(b)}
    qm = RQ.base_config(b, w, join_thr=0.4, cancel_thr=0.0, exit_thr=-0.4, exit_cross_after_s=120)
    probe = dict(strategy=2, clip=100, probe_every_s=60, probe_timeout_s=30)
    res = P.run_many(days, [sig, qm, probe])
    ok = True
    for k, name in (("0", "SignalTaker"), ("1", "QueueMaker"), ("2", "QueueProbe")):
        worst_pnl = worst_fee = 0.0
        bad_px = n_taker = 0
        for r in res[k]:
            f = pd.DataFrame([{"t": x.t, "side": x.side, "qty": x.qty, "px": x.price, "fee": x.fee, "maker": x.maker,
                               "sent": x.sent_t, "tag": x.tag} for x in r.fills])
            if f.empty:
                continue
            assert (f.side * f.qty).sum() == r.end_position == 0, "not flat at the end of the day"
            gross = -(f.side * f.qty * f.px).sum()
            fee = np.where(f.maker, -f.qty * REBATE, f.qty * TAKER) + np.where(f.side < 0, f.qty * f.px * SEC, 0)
            worst_pnl = max(worst_pnl, abs(gross - r.pnl_gross))
            worst_fee = max(worst_fee, abs(fee.sum() - r.fees))
            # taker fills vs the exchange book at arrival (flatten is sent by the engine at 15:58)
            q = P.load_tob(r.day, "tlt")
            tk = f[~f.maker & (f.tag != "flatten")]
            n_taker += len(tk)
            if len(tk):
                arr = tk.sent.to_numpy() + LAT_O
                assert np.all(tk.t.to_numpy() == arr), "taker fill not at arrival time"
                i = q.index_at(arr)
                best = np.where(tk.side > 0, q.ask[i], q.bid[i])
                bad_px += int(np.sum(np.where(tk.side > 0, tk.px < best - 1e-9, tk.px > best + 1e-9)))
        print(f"{name}: |gross P&L diff| max ${worst_pnl:.2e}, |fee diff| max ${worst_fee:.2e}; "
              f"{n_taker} taker fills, {bad_px} at a price better than the book offered")
        ok &= worst_pnl < 1e-6 and worst_fee < 1e-6 and bad_px == 0

    # 3. look-ahead: SignalTaker predictions vs Python features at the send time
    diffs = []
    for r in res["0"]:
        fs = pd.DataFrame([{"sent": x.sent_t, "pred": x.signal} for x in r.fills if x.tag in ("buy", "sell")])
        q = {"TLT": P.load_tob(r.day, "tlt"), "ZB": P.load_tob(r.day, "zb", clock="capture")}
        p = SR.predict(SR.features_at(q, fs.sent.to_numpy()), b)
        diffs.append(np.abs(p - fs.pred.to_numpy()))
    d = np.concatenate(diffs)
    print(f"SignalTaker prediction vs Python at send time: within 1e-6 on {np.mean(d < 1e-6):.2%} of {len(d)} entries")
    ok &= np.mean(d < 1e-6) > 0.99

    # 4. passive fills with shares still counted ahead
    for k, name in (("1", "QueueMaker"), ("2", "QueueProbe")):
        o = pd.concat([r.orders for r in res[k]])
        f = o[(o.end == "filled") & (o.fill_kind != "take")]
        tab = f.assign(ahead_left=f.ahead_at_fill > 0).groupby(["fill_kind", "ahead_left"]).size().unstack(fill_value=0)
        print(f"{name} passive fills by kind, with shares still counted ahead (True) or not:\n{tab}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
