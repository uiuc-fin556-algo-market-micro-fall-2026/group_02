"""Scan the closing-cross sample (data/raw/closing_cross_sample.zip: full Nasdaq ITCH, 15:50:00-16:00:30
ET, 61 days, no stock-directory messages; locates come from <day>_tickers.csv) for the 100 picked symbols.

    python pcap/research/cross_sample_scan.py [day ...]     (writes data/cache/cross_sample/<day>.parquet)

The capture starts at 15:50, so orders resting from before then are unknown. The book is built from
orders seen after 15:50 only:
  - D/X/E/C on an unknown order are ignored;
  - U (replace) of an unknown order: the new order's side is inferred from where its price sits against
    the NOII reference price (below = bid, above = ask; at = skipped).
  - a new order removes any opposite-side levels it would cross (those must be stale).
validate_tlt() compares this partial book with the full-day TLT book from the main captures.

Per symbol and second from 15:50:01 to 16:00:00 (state just before the second): bid, ask, last trade,
last NOII (paired, signed imbalance, far, near, reference). Plus the closing cross (shares, price).
"""
import concurrent.futures as cf
import io
import os
import struct
import sys
import zipfile

import numpy as np
import pandas as pd
import zstandard

HERE = os.path.dirname(os.path.abspath(__file__))
PCAP = os.path.dirname(HERE)
ROOT = os.path.dirname(PCAP)
ZIP = os.path.join(ROOT, "data", "raw", "closing_cross_sample.zip")
OUT = os.path.join(ROOT, "data", "cache", "cross_sample")
T0 = (15 * 3600 + 50 * 60) * 10**9          # ns after midnight ET
NSEC = 600


def picks():
    with zipfile.ZipFile(ZIP) as z:
        return pd.read_csv(io.BytesIO(z.read("closing_cross_sample/picks.csv")))


def days():
    with zipfile.ZipFile(ZIP) as z:
        return sorted(n.split("/")[-1][:8] for n in z.namelist() if n.endswith(".pcap.zst"))


def scan(day):
    path = os.path.join(OUT, f"{day}.parquet")
    if os.path.exists(path):
        return day
    syms = set(picks().symbol)
    with zipfile.ZipFile(ZIP) as z:
        tk = pd.read_csv(io.BytesIO(z.read(f"closing_cross_sample/{day}_tickers.csv")), keep_default_na=False)
    tk = tk[tk.symbol.isin(syms)]
    loc2sym = dict(zip(tk.locate, tk.symbol))
    want = bytearray(65536)
    for loc in loc2sym:
        want[loc] = 1
    orders = {}                                       # ref -> [loc, side(1 bid / -1 ask), px, shares]
    book = {loc: ({}, {}) for loc in loc2sym}         # (bids px->sh, asks px->sh)
    last = {loc: np.nan for loc in loc2sym}
    noii = {loc: (0, 0, 0.0, 0.0, 0.0) for loc in loc2sym}
    cross = {}
    rows = []
    nxt = T0 + 10**9                                  # next grid time

    def add(loc, side, px, sh):
        lv = book[loc][0 if side > 0 else 1]
        lv[px] = lv.get(px, 0) + sh
        # a displayed order can't rest through the other side: any opposite level it would cross is stale
        # (an order from before 15:50 whose removal we couldn't see, or a replace with a wrongly inferred side)
        op = book[loc][1 if side > 0 else 0]
        for p in [p for p in op if (p <= px if side > 0 else p >= px)]:
            del op[p]

    def rem(o, sh):
        lv = book[o[0]][0 if o[1] > 0 else 1]
        v = lv.get(o[2], 0) - sh
        if v > 0:
            lv[o[2]] = v
        else:
            lv.pop(o[2], None)
        o[3] -= sh

    def snap(t):
        for loc, s in loc2sym.items():
            b, a = book[loc]
            p, im, far, near, ref = noii[loc]
            rows.append((s, t, max(b) / 1e4 if b else np.nan, min(a) / 1e4 if a else np.nan, last[loc],
                         p, im, far, near, ref))

    unp = struct.unpack_from
    with zipfile.ZipFile(ZIP) as z, z.open(f"closing_cross_sample/{day}.pcap.zst") as fh:
        r = zstandard.ZstdDecompressor().stream_reader(fh, read_across_frames=True)
        gh = r.read(24)
        le = gh[:4] in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1")
        lenfmt = "<I" if le else ">I"
        while True:
            h = r.read(16)
            if len(h) < 16:
                break
            pkt = r.read(unp(lenfmt, h, 8)[0])
            off = 12
            et = unp(">H", pkt, off)[0]
            if et == 0x8100:
                off += 4
                et = unp(">H", pkt, off)[0]
            if et != 0x0800:
                continue
            off += 2
            off += (pkt[off] & 15) * 4 + 8
            cnt = unp(">H", pkt, off + 18)[0]
            off += 20
            if cnt == 0xFFFF:
                continue
            for _ in range(cnt):
                ml = unp(">H", pkt, off)[0]
                mo = off + 2
                off = mo + ml
                loc = unp(">H", pkt, mo + 1)[0]
                if not want[loc]:
                    continue
                t = pkt[mo]
                ts = int.from_bytes(pkt[mo + 5:mo + 11], "big")
                while ts >= nxt and nxt <= T0 + NSEC * 10**9:
                    snap(nxt)
                    nxt += 10**9
                if t == 65 or t == 70:                                    # A, F
                    ref, side, sh = unp(">QcI", pkt, mo + 11)
                    px = unp(">I", pkt, mo + 32)[0]
                    sd = 1 if side == b"B" else -1
                    orders[ref] = [loc, sd, px, sh]
                    add(loc, sd, px, sh)
                elif t == 68:                                             # D
                    o = orders.pop(unp(">Q", pkt, mo + 11)[0], None)
                    if o:
                        rem(o, o[3])
                elif t == 88:                                             # X
                    ref, sh = unp(">QI", pkt, mo + 11)
                    o = orders.get(ref)
                    if o:
                        rem(o, min(sh, o[3]))
                elif t == 69 or t == 67:                                  # E, C
                    ref, sh = unp(">QI", pkt, mo + 11)
                    o = orders.get(ref)
                    if t == 67:
                        if pkt[mo + 31] == 89:                            # printable
                            last[loc] = unp(">I", pkt, mo + 32)[0] / 1e4
                    elif o:
                        last[loc] = o[2] / 1e4
                    if o:
                        rem(o, min(sh, o[3]))
                        if o[3] <= 0:
                            orders.pop(ref, None)
                elif t == 85:                                             # U
                    oref, nref, sh, px = unp(">QQII", pkt, mo + 11)
                    o = orders.pop(oref, None)
                    if o:
                        rem(o, o[3])
                        sd = o[1]
                    else:
                        ref_px = noii[loc][4]
                        b, a = book[loc]
                        mid = ref_px * 1e4 if ref_px > 0 else ((max(b) + min(a)) / 2 if b and a else 0)
                        if mid <= 0 or px == mid:
                            continue
                        sd = 1 if px < mid else -1
                    orders[nref] = [loc, sd, px, sh]
                    add(loc, sd, px, sh)
                elif t == 80:                                             # P (non-displayed trade)
                    last[loc] = unp(">I", pkt, mo + 32)[0] / 1e4
                elif t == 73:                                             # I (NOII)
                    if pkt[mo + 48] == 67:                                # closing cross
                        paired, imb, d = unp(">QQc", pkt, mo + 11)
                        far, near, ref_px = unp(">III", pkt, mo + 36)
                        sg = 1 if d == b"B" else (-1 if d == b"S" else 0)
                        noii[loc] = (paired, sg * imb, far / 1e4, near / 1e4, ref_px / 1e4)
                elif t == 81:                                             # Q (cross trade)
                    sh = unp(">Q", pkt, mo + 11)[0]
                    px = unp(">I", pkt, mo + 27)[0] / 1e4
                    if pkt[mo + 39] == 67:
                        cross[loc] = (sh, px, ts)
        while nxt <= T0 + NSEC * 10**9:
            snap(nxt)
            nxt += 10**9
    d = pd.DataFrame(rows, columns=["sym", "t", "bid", "ask", "last", "paired", "imb", "far", "near", "ref"])
    d["t"] = ((d.t - T0) // 10**9).astype("int16")                          # seconds after 15:50:00
    cx = pd.DataFrame([(loc2sym[k], *v) for k, v in cross.items()], columns=["sym", "cross_sh", "cross_px", "cross_ts"])
    d = d.merge(cx, on="sym", how="left")
    d.insert(0, "day", day)
    os.makedirs(OUT, exist_ok=True)
    d.to_parquet(path + ".tmp", index=False)
    os.replace(path + ".tmp", path)
    return day


def validate_tlt(day="20250303"):
    """Partial-book TLT bid/ask vs the full-day book from the main captures, each second."""
    sys.path.insert(0, PCAP)
    import decode as D
    import pcapbt as P
    d = pd.read_parquet(os.path.join(OUT, f"{day}.parquet")).query("sym == 'TLT'")
    q = P.load_tob(day, "tlt")
    m = D.et_midnight_ns(day)
    i = np.array([q.index_at(m + T0 + int(s) * 10**9 - 1) for s in d.t])
    ok_b = np.isclose(d.bid.to_numpy(), q.bid[i])
    ok_a = np.isclose(d.ask.to_numpy(), q.ask[i])
    return ok_b.mean(), ok_a.mean()


if __name__ == "__main__":
    ds = sys.argv[1:] or days()
    with cf.ProcessPoolExecutor(min(8, os.cpu_count() or 4)) as ex:
        for k, day in enumerate(ex.map(scan, ds), 1):
            print(f"{k}/{len(ds)} {day}", flush=True)
