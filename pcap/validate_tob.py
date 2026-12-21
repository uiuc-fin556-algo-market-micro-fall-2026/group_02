"""Check the books rebuilt from the pcaps against the old top-of-book CSVs.

    python pcap/validate_tob.py [day ...]

For every row of the old CSV top of book (regular session), look up the pcap book in force
at the same exchange timestamp and count exact matches of bid, ask and both sizes.
ZB is compared both outright-only and outright + implied, to see which one the CSVs used.
"""
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pcapbt as P                                    # noqa: E402
from backtester.data import at, load_day              # noqa: E402


TOL_NS = 5_000   # the old CSV timestamps differ from ITCH/CME's by ~100 ns of noise


def compare(old, new):
    """Share of old rows (regular session) whose state also appears in the new book within
    +/- TOL_NS. Exact timestamps can't be used: the old times carry ~100 ns of noise, so the
    state 'in force at t' is often one update early or late."""
    lo, hi = at(old_day, "09:30"), at(old_day, "16:00")
    keep = (old.t >= lo) & (old.t < hi)
    t = old.t[keep]
    sel = lambda a: a[keep]
    ob, oa, obs, oas = sel(old.bid), sel(old.ask), sel(old.bsz), sel(old.asz)
    first = np.searchsorted(new.t, t - TOL_NS, side="left") - 1      # also the state in force before the window
    last = np.searchsorted(new.t, t + TOL_NS, side="right") - 1
    px_ok = np.zeros(len(t), bool)
    full_ok = np.zeros(len(t), bool)
    for k in range(0, 64):                    # bursts can put dozens of rows inside the window
        i = first + k
        inside = (i <= last) & (i >= 0)
        j = np.clip(i, 0, len(new.t) - 1)
        px = inside & np.isclose(ob, new.bid[j]) & np.isclose(oa, new.ask[j])
        px_ok |= px
        full_ok |= px & (obs == new.bsz[j]) & (oas == new.asz[j])
    return {"rows": int(len(t)), "price_match": float(px_ok.mean()), "price_and_size_match": float(full_ok.mean())}


if __name__ == "__main__":
    pd.set_option("display.width", 160)
    wanted = sys.argv[1:] or P.days()
    rows = []
    for old_day in wanted:
        old = load_day(old_day, ("TLT", "ZB"))     # old CSV cache (ZB timestamps made monotonic)
        if "TLT" not in old:
            continue
        rows.append({"day": old_day, "what": "TLT", **compare(old["TLT"], P.load_tob(old_day, "tlt"))})
        for which in ("zb", "zb_out"):
            new = P.load_tob(old_day, which)
            new.t = np.maximum.accumulate(new.t)   # same treatment as the old ZB timestamps
            rows.append({"day": old_day, "what": f"{which} ({new.contract} vs {old['ZB'].contract})",
                         **compare(old["ZB"], new)})
    df = pd.DataFrame(rows)
    print(df.round(4).to_string(index=False))
    print("\nMean by instrument:")
    print(df.assign(what=df.what.str.split(" ").str[0]).groupby("what")[["price_match", "price_and_size_match"]]
          .mean().round(4).to_string())
