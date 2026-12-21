"""Nasdaq closing cross for TLT and the bond ETFs: does the closing imbalance predict the close,
and could a trader act on it?

    python pcap/research/closing_cross_etfs.py     (writes pcap/results/closing_cross_etfs.csv)

Scans the raw captures for each symbol's NOII messages ('I', cross type 'C') and its closing
cross trade ('Q', cross type 'C'). At snapshots 15:50, 15:55, 15:58 and 15:59:
  - imb_frac   signed imbalance / paired shares (+ = buy imbalance)
  - near_c     near indicative clearing price - continuous mid (cents)
  - move_c     closing cross price - continuous mid at the snapshot (cents)
  - take_c     what crossing the continuous market in the imbalance's direction at the snapshot
               and getting out in the closing cross earns: buy at the ask (sell at the bid),
               paid the close, minus the 0.30c taker fee. Exit fees in the cross are ignored.
One observation per symbol and day. Days where a symbol shows no imbalance are kept but have
imb_frac = 0.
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

ZIP_ETF = os.path.join(D.RAW, "pcaps_nasdaq_more.zip")
SYMS = ["TLT"] + P.ETFS
SNAPS = ["15:50", "15:55", "15:58", "15:59"]
FEE = 0.30


def scan(day):
    noii = {s: [] for s in SYMS}
    cross, loc2sym = {}, {}
    with zipfile.ZipFile(ZIP_ETF) as z, z.open(D.members(ZIP_ETF)[day]) as fh:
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
                if t == ord("R"):
                    name = m[11:19].decode().strip()
                    if name in SYMS:
                        loc2sym[loc] = name
                    continue
                s = loc2sym.get(loc)
                if s is None:
                    continue
                ts = int.from_bytes(m[5:11], "big")
                if t == ord("I") and chr(m[48]) == "C":
                    paired, imb = struct.unpack(">QQ", m[11:27])
                    sgn = {"B": 1, "S": -1}.get(chr(m[27]), 0)
                    _, near, ref = struct.unpack(">III", m[36:48])
                    noii[s].append((ts, paired, sgn * imb, near / 1e4, ref / 1e4))
                elif t == ord("Q") and chr(m[39]) == "C":
                    cross[s] = (ts, struct.unpack(">Q", m[11:19])[0], struct.unpack(">I", m[27:31])[0] / 1e4)
    return day, noii, cross


def main():
    pd.set_option("display.width", 230, "display.max_columns", 30)
    days = P.days()
    with cf.ProcessPoolExecutor(6) as ex:
        out = list(ex.map(scan, days))
    rows = []
    for day, noii, cross in out:
        midnight = D.et_midnight_ns(day)
        for s in SYMS:
            if s not in cross or not noii[s]:
                continue
            n = pd.DataFrame(noii[s], columns=["ts", "paired", "imb", "near", "ref"])
            q = P.load_tob(day, s.lower() if s == "TLT" else s)
            for snap in SNAPS:
                h, mi = map(int, snap.split(":"))
                t_ns = midnight + (h * 3600 + mi * 60) * 1_000_000_000
                k = n[n.ts + midnight <= t_ns]
                if k.empty:
                    continue
                x = k.iloc[-1]
                i = q.index_at(t_ns)
                bid, ask = q.bid[i], q.ask[i]
                mid = (bid + ask) / 2
                close = cross[s][2]
                sgn = np.sign(x.imb)
                take = np.where(sgn > 0, close - ask, bid - close) * 100 - FEE if sgn != 0 else np.nan
                rows.append(dict(sym=s, day=day, snap=snap, paired=x.paired, imb=x.imb,
                                 imb_frac=x.imb / max(x.paired, 1), imb_dollars=x.imb * mid,
                                 near_c=100 * (x.near - mid) if x.near > 0 else np.nan,
                                 move_c=100 * (close - mid), spread_c=100 * (ask - bid), take_c=float(take),
                                 cross_shares=cross[s][1], cross_dollars=cross[s][1] * close))
    d = pd.DataFrame(rows)
    d.to_csv(os.path.join(PCAP, "results", "closing_cross_etfs.csv"), index=False)

    print("Closing cross size (median per day):")
    c = d[d.snap == "15:58"].groupby("sym", sort=False).agg(days=("day", "nunique"), cross_shares=("cross_shares", "median"),
                                                             cross_dollars_M=("cross_dollars", lambda v: v.median() / 1e6),
                                                             imbalance_days=("imb", lambda v: int((v != 0).sum())))
    print(c.round(2).to_string())

    def stats(g):
        x, y = g.imb_frac.to_numpy(), g.move_c.to_numpy()
        nz = (x != 0) & (y != 0)
        gg = g.dropna(subset=["near_c"])
        tk = g.take_c.dropna()
        return pd.Series(dict(
            n=len(g), corr_imb=np.corrcoef(x, y)[0, 1] if len(g) > 3 else np.nan,
            hit=np.mean(np.sign(x[nz]) == np.sign(y[nz])) if nz.sum() else np.nan,
            corr_near=np.corrcoef(gg.near_c, gg.move_c)[0, 1] if len(gg) > 5 else np.nan,
            abs_move_med=np.median(np.abs(y)), spread_med=g.spread_c.median(),
            take_n=len(tk), take_mean=tk.mean(), take_t=tk.mean() / (tk.std() / np.sqrt(len(tk))) if len(tk) > 2 else np.nan,
            take_pos=float((tk > 0).mean()) if len(tk) else np.nan,
            take_wo_best3=tk.sort_values().iloc[:-3].mean() if len(tk) > 5 else np.nan))

    for snap in SNAPS:
        print(f"\n-- snapshot {snap}: imbalance vs (close - mid); 'take' = cross the spread in the imbalance's direction, "
              "exit in the cross, net of the 0.30c fee (c/share, one trade per day)")
        t = d[d.snap == snap].groupby("sym", sort=False).apply(stats, include_groups=False)
        print(t.round(3).to_string())
    # pooled across the ETFs (excluding TLT), at 15:58, by imbalance size
    g = d[(d.snap == "15:58") & (d.sym != "TLT") & (d.imb != 0)].copy()
    g["size"] = pd.cut(g.imb_frac.abs(), [0, 0.05, 0.2, 0.5, np.inf])
    print("\n-- pooled ETFs (not TLT) at 15:58, by |imbalance| / paired:")
    print(g.groupby("size", observed=True).apply(stats, include_groups=False)[
        ["n", "hit", "corr_imb", "abs_move_med", "take_mean", "take_t", "take_pos", "take_wo_best3"]].round(3).to_string())


if __name__ == "__main__":
    np.seterr(all="ignore")
    main()
