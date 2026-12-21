"""Top of book for extra CME leaders (UB, ZN, TN), kept small on disk.

    python pcap/decode_leaders.py [day ...] [--workers 4] [--force]

ZB keeps its full records in <day>/cme.bin (the engine trades off them). For the other
leaders, only top of book is kept, built from the outright + implied book like ZB's:
  - front month only (most book updates in the regular session)
  - capture times 09:00-16:00 ET (the backtests use 09:30-16:00 plus 10 s of lookback)
Each day decodes the leaders' records into a temporary file, writes tob_<asset>.bin and
leaders.json, then deletes the temporary file.
"""
import argparse
import concurrent.futures as cf
import json
import os
import subprocess
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import decode as D                                         # noqa: E402
import pcapbt as P                                         # noqa: E402

LEADERS = ["UB", "ZN", "TN"]           # fed funds (ZQ) deliberately left out
WINDOW = ("09:00", "16:00")


def decode_day(day, sundays, force=False):
    out_dir = os.path.join(P.DATA, day)
    meta_path = os.path.join(out_dir, "leaders.json")
    if os.path.exists(meta_path) and not force:
        return day, "cached", 0.0
    t0 = time.time()
    defs = D.decode_secdefs(D.sunday_for(day, sundays))
    want = defs[defs.asset.isin(LEADERS)]
    tmp = os.path.join(out_dir, "leaders_tmp")
    try:
        stats = D.run_decoder(D.ZIPS["cme"], D.members(D.ZIPS["cme"])[day],
                              ["cme", tmp, ",".join(str(i) for i in want.security_id)])
        os.remove(tmp + ".secdefs.csv")
        rec = np.memmap(tmp + ".cme.bin", dtype=P.CME_DTYPE, mode="r")
        lo, hi = P.at(day, P.SESSION["session"][0]), P.at(day, P.SESSION["session"][1])
        t = rec["cap_ts"]
        sel = rec["security_id"][(t >= lo) & (t < hi) & (rec["kind"] == 1)]
        ids, counts = np.unique(sel, return_counts=True)
        n_by_id = dict(zip(ids.tolist(), counts.tolist()))
        del rec, t, sel
        meta = {"day": day, "window": WINDOW, "decoder": stats, "leaders": {}}
        args = []
        for asset, g in want.groupby("asset"):
            g = g.assign(n=g.security_id.map(n_by_id).fillna(0))
            front = g.sort_values("n").iloc[-1]
            path = os.path.join(out_dir, f"tob_{asset.lower()}.bin")
            args += [str(int(front.security_id)), path]
            meta["leaders"][asset] = {"security_id": int(front.security_id), "symbol": front.symbol,
                                      "min_price_increment": float(front.min_price_increment),
                                      "rth_book_updates": int(front.n)}
        r = subprocess.run([P.EXE, "tobids", tmp + ".cme.bin", str(P.at(day, WINDOW[0])), str(P.at(day, WINDOW[1])),
                            *args], capture_output=True, text=True, check=True)
        if int(dict(l.split("=", 1) for l in r.stderr.splitlines() if "=" in l)["records"]) != int(stats["records"]):
            raise RuntimeError(f"{day}: tob dump read fewer records than the decoder wrote")
        for line in r.stderr.splitlines():
            if line.startswith("rows_"):
                sid, n = line[5:].split("=")
                for v in meta["leaders"].values():
                    if v["security_id"] == int(sid):
                        v["tob_rows"] = int(n)
        if not all(v.get("tob_rows") for v in meta["leaders"].values()):
            raise RuntimeError(f"{day}: empty top of book for a leader")
        with open(meta_path, "w") as f:
            json.dump(meta, f, indent=1)
    finally:
        for ext in (".cme.bin", ".secdefs.csv"):
            if os.path.exists(tmp + ext):
                os.remove(tmp + ext)
    return day, "decoded", time.time() - t0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("days", nargs="*")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()
    D.build(D.SRC, D.EXE)
    P.build()
    _, sundays = D.trading_days()
    days = [d for d in P.days() if not a.days or d in a.days]
    with cf.ThreadPoolExecutor(a.workers) as pool:
        futs = [pool.submit(decode_day, d, sundays, a.force) for d in days]
        for f in cf.as_completed(futs):
            day, status, secs = f.result()
            print(f"  {day}: {status} ({secs:.0f}s)", flush=True)


if __name__ == "__main__":
    main()
