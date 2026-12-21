"""Decode the bond-ETF Nasdaq captures (data/raw/pcaps_nasdaq_more.zip).

    python pcap/decode_etfs.py [day ...]

For each usable day and each symbol in ETFS, writes
    data/cache/pcap/<day>/etf/<SYM>.itch.bin    order-level ITCH records (same format as itch.bin)
    data/cache/pcap/<day>/etf/tob_<sym>.bin     top of book after every change (as tob_tlt.bin)
The capture also carries TLT; it is decoded once as a check against the existing itch.bin and
then deleted.
"""
import concurrent.futures as cf
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import decode as D                                         # noqa: E402
import pcapbt as P                                         # noqa: E402

ZIP = os.path.join(D.RAW, "pcaps_nasdaq_more.zip")
ETFS = ["TMF", "TBT", "IEF", "VGLT", "TLH", "ZROZ", "SPTL", "EDV"]


def decode_day(day):
    out = os.path.join(P.DATA, day, "etf")
    done = os.path.join(out, "done.json")
    if os.path.exists(done):
        return day, "cached", 0.0
    os.makedirs(out, exist_ok=True)
    t0 = time.time()
    prev = (datetime.strptime(day, "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")
    member = D.members(ZIP)[day]
    stats = {}
    for sym in ETFS + ["TLT"]:
        s = D.run_decoder(ZIP, member, ["itch", os.path.join(out, sym), sym, str(D.et_midnight_ns(prev)),
                                        str(D.et_midnight_ns(day))])
        r = subprocess.run([P.EXE, "itchtob", os.path.join(out, f"{sym}.itch.bin"),
                            os.path.join(out, f"tob_{sym.lower()}.bin")], capture_output=True, text=True, check=True)
        stats[sym] = dict(s, **dict(kv.split("=") for kv in r.stderr.split()))
    # check: TLT from this capture must equal the TLT we already decoded from the main capture
    a = np.fromfile(os.path.join(out, "TLT.itch.bin"), np.uint8)
    b = np.fromfile(os.path.join(P.DATA, day, "itch.bin"), np.uint8)
    stats["TLT_matches_main_capture"] = bool(a.size == b.size and np.array_equal(a, b))
    for f in ("TLT.itch.bin", "tob_tlt.bin"):
        os.remove(os.path.join(out, f))
    json.dump(stats, open(done, "w"), indent=1)
    return day, stats, time.time() - t0


def main():
    P.build()
    have = set(D.members(ZIP))
    days = sys.argv[1:] or [d for d in P.days() if d in have]
    missing = [d for d in P.days() if d not in have]
    print(f"{len(days)} days to decode; usable days missing from the ETF capture: {missing or 'none'}")
    with cf.ProcessPoolExecutor(6) as ex:
        for day, st, dt in ex.map(decode_day, days):
            if st == "cached":
                print(day, "cached")
                continue
            rows = {s: int(st[s]["rows"]) for s in ETFS}
            miss = {s: int(st[s]["missing_refs"]) for s in ETFS if int(st[s]["missing_refs"])}
            print(f"{day} {dt:5.0f}s TLT match {st['TLT_matches_main_capture']}; tob rows {rows}"
                  + (f"; missing refs {miss}" if miss else ""))


if __name__ == "__main__":
    main()
