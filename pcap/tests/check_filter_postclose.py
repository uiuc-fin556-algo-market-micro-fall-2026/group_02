"""Check filter_postclose.py's filter on one day of the local closing-cross sample.

    python pcap/tests/check_filter_postclose.py [day]

Runs filter_stream() on the sample's full-feed capture (15:50:00-16:00:30) for the 100 picks, then:
  1. every output packet is a valid frame: IPv4 total length, IP checksum, UDP length, MoldUDP64
     count and pcap record lengths all agree;
  2. the output's messages are exactly the input's wanted messages, byte for byte, in order;
  3. the output is a fraction of the input's size.
"""
import io
import os
import struct
import sys
import time
import zipfile

import pandas as pd
import zstandard

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
import filter_postclose as F                                # noqa: E402

ZIP = os.path.join(ROOT, "data", "raw", "closing_cross_sample.zip")


def messages(stream, check=False):
    """All ITCH messages (bytes) of a pcap.zst stream; with check, validate every frame."""
    out = []
    for _, endian, record, frame in F.records(stream):
        _, _, incl, orig = struct.unpack(endian + "IIII", record)
        o = F.udp_offsets(frame)
        if o is None:
            continue
        ip, udp = o
        payload = frame[udp + 8:]
        if check:
            assert incl == orig == len(frame), "record lengths"
            assert struct.unpack_from(">H", frame, ip + 2)[0] == len(frame) - ip, "IP total length"
            assert F.ip_checksum(frame[ip:udp]) == 0, "IP checksum"
            assert struct.unpack_from(">H", frame, udp + 4)[0] == len(frame) - udp, "UDP length"
            n = sum(1 for _ in F.itch_messages(payload))
            assert n == struct.unpack_from(">H", payload, 18)[0], "MoldUDP64 count"
            assert F.MOLD_HEADER_LEN + sum(2 + l for _, l in F.itch_messages(payload)) == len(payload), "payload size"
        for off, length in F.itch_messages(payload):
            out.append(payload[off + 2:off + 2 + length])
    return out


def main():
    day = sys.argv[1] if len(sys.argv) > 1 else "20250303"
    with zipfile.ZipFile(ZIP) as z:
        tk = pd.read_csv(io.BytesIO(z.read(f"closing_cross_sample/{day}_tickers.csv")), keep_default_na=False)
        locs = set(tk[tk.symbol.isin(F.SYMBOLS)].locate)
        assert len(locs) == len(F.SYMBOLS), f"{len(locs)} locates for {len(F.SYMBOLS)} symbols"
        F.WINDOW = ("15:50:00", "16:00:30")
        w0_utc, w1_utc, w0_ns, w1_ns = F.window_bounds(day)
        buf = io.BytesIO()
        t = time.time()
        with z.open(f"closing_cross_sample/{day}.pcap.zst") as src:
            w = zstandard.ZstdCompressor(level=F.LEVEL, threads=2).stream_writer(buf, closefd=False)
            n_in, n_out, n_msg, _ = F.filter_stream(src, w, locs, w0_ns, w1_ns, w0_utc, w1_utc, False)
            w.close()
        print(f"filtered in {time.time() - t:.0f}s: {n_in:,} packets in, {n_out:,} out, {n_msg:,} messages")
        size_in = z.getinfo(f"closing_cross_sample/{day}.pcap.zst").file_size
        with z.open(f"closing_cross_sample/{day}.pcap.zst") as src:
            want = []
            for m in messages(src):
                if m[0] == 83:
                    want.append(m)
                elif len(m) >= 11 and struct.unpack_from(">H", m, 1)[0] in locs \
                        and w0_ns <= int.from_bytes(m[5:11], "big") <= w1_ns:
                    want.append(m)
    buf.seek(0)
    got = messages(buf, check=True)
    print(f"1. all {n_out:,} output frames valid")
    assert got == want, f"message mismatch: {len(got):,} vs {len(want):,}"
    print(f"2. output messages identical to the wanted input messages ({len(got):,})")
    print(f"3. size: {size_in / 1e6:,.0f} MB in -> {buf.getbuffer().nbytes / 1e6:,.1f} MB out")


if __name__ == "__main__":
    main()
