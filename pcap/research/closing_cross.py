"""Lead: Nasdaq's closing cross. Does TLT's closing imbalance predict the closing price?

    python pcap/research/closing_cross.py      (writes pcap/results/closing_cross.csv)

Scans each day's raw Nasdaq pcap for TLT's NOII messages ('I', closing cross type 'C') and
the closing cross trade ('Q'). For snapshots at 15:50, 15:55 and 15:58, compares the signed
imbalance (+ = buy imbalance) and the near indicative price against the move from the
continuous-market mid at that moment to the closing cross price. Quick evidence only: one
observation per day.
"""
import concurrent.futures as cf
import os
import struct
import sys
import zipfile

import numpy as np
import pandas as pd
import zstandard

HERE = os.path.dirname(os.path.abspath(__file__))
PCAP = os.path.dirname(HERE)
sys.path.insert(0, PCAP)
import decode as D                                         # noqa: E402
import pcapbt as P                                         # noqa: E402


def scan(day):
    noii, cross, locate = [], None, None
    with zipfile.ZipFile(D.ZIPS["nasdaq"]) as z, z.open(D.members(D.ZIPS["nasdaq"])[day]) as fh:
        r = zstandard.ZstdDecompressor().stream_reader(fh, read_across_frames=True)
        gh = r.read(24)
        le = gh[:4] in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1")
        while True:
            h = r.read(16)
            if len(h) < 16:
                break
            pkt = r.read(struct.unpack("<I" if le else ">I", h[8:12])[0])
            off = 12
            et = struct.unpack(">H", pkt[off:off + 2])[0]
            if et == 0x8100:
                off += 4
                et = struct.unpack(">H", pkt[off:off + 2])[0]
            if et != 0x0800:
                continue
            off += 2
            off += (pkt[off] & 15) * 4 + 8
            cnt = struct.unpack(">H", pkt[off + 18:off + 20])[0]
            off += 20
            if cnt == 0xFFFF:
                continue
            for _ in range(cnt):
                ml = struct.unpack(">H", pkt[off:off + 2])[0]
                m = pkt[off + 2:off + 2 + ml]
                off += 2 + ml
                t = m[0]
                loc = struct.unpack(">H", m[1:3])[0]
                if t == ord("R") and m[11:19].strip() == b"TLT":
                    locate = loc
                if locate is None or loc != locate:
                    continue
                ts = int.from_bytes(m[5:11], "big")
                if t == ord("I") and chr(m[48]) == "C":
                    paired, imb = struct.unpack(">QQ", m[11:27])
                    sgn = {"B": 1, "S": -1}.get(chr(m[27]), 0)
                    far, near, ref = struct.unpack(">III", m[36:48])
                    noii.append((ts, paired, sgn * imb, near / 1e4, ref / 1e4))
                elif t == ord("Q") and chr(m[39]) == "C":
                    shares = struct.unpack(">Q", m[11:19])[0]
                    cross = (ts, shares, struct.unpack(">I", m[27:31])[0] / 1e4)
    return day, noii, cross


def main():
    pd.set_option("display.width", 200)
    days = P.days()
    with cf.ProcessPoolExecutor(6) as ex:
        out = list(ex.map(scan, days))
    rows = []
    for day, noii, cross in out:
        if not noii or cross is None:
            print(f"  {day}: no closing NOII or cross found")
            continue
        n = pd.DataFrame(noii, columns=["ts", "paired", "imb", "near", "ref"])
        midnight = D.et_midnight_ns(day)
        q = P.load_tob(day, "tlt")
        for snap in ("15:50", "15:55", "15:58"):
            h, mi = map(int, snap.split(":"))
            t_ns = midnight + (h * 3600 + mi * 60) * 1_000_000_000
            k = n[n.ts + midnight <= t_ns]
            if k.empty:
                continue
            x = k.iloc[-1]
            i = q.index_at(t_ns)
            mid = (q.bid[i] + q.ask[i]) / 2
            rows.append({"day": day, "snap": snap, "paired": x.paired, "imb": x.imb, "imb_frac": x.imb / max(x.paired, 1),
                         "near_minus_mid_c": 100 * (x.near - mid) if x.near > 0 else np.nan,
                         "close_minus_mid_c": 100 * (cross[2] - mid), "cross_shares": cross[1]})
    d = pd.DataFrame(rows)
    d.to_csv(os.path.join(PCAP, "results", "closing_cross.csv"), index=False)
    print(f"{d.day.nunique()} days; closing cross median {d.cross_shares.median():,.0f} shares")
    for snap, g in d.groupby("snap"):
        c1 = np.corrcoef(np.sign(g.imb), g.close_minus_mid_c)[0, 1]
        c2 = np.corrcoef(g.imb_frac, g.close_minus_mid_c)[0, 1]
        gg = g.dropna(subset=["near_minus_mid_c"])
        c3 = np.corrcoef(gg.near_minus_mid_c, gg.close_minus_mid_c)[0, 1] if len(gg) > 5 else np.nan
        hit = (np.sign(g.imb) == np.sign(g.close_minus_mid_c))[g.close_minus_mid_c != 0].mean()
        pay = (np.sign(g.imb) * g.close_minus_mid_c).mean()
        print(f"  {snap}: corr(sign imbalance, close - mid) {c1:+.2f}; corr(imbalance / paired, close - mid) {c2:+.2f}; "
              f"corr(near price - mid, close - mid) {c3:+.2f}; direction right on {hit:.0%} of days; "
              f"mean move in the imbalance direction {pay:+.2f}c (|close - mid| median {g.close_minus_mid_c.abs().median():.1f}c)")


if __name__ == "__main__":
    main()
