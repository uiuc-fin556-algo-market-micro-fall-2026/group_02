"""Top-of-book extractor for the filtered daily pcaps made by filter_pcaps.py.

Usage:  python3 top_of_book.py                      (Feb 1 - Apr 30 2025)
        python3 top_of_book.py 20250202 20250214    (a range)

Order books start empty at each Sunday open, so every week is replayed on its
own, with books carried from day to day inside the week. Weeks run in
parallel. Writes top_of_book/<day>.csv.zst with a row each time the best bid
or ask (price or size) changes for one of SECURITY_IDS. Prices combine the
outright and implied books, as on the CME screen. Weeks whose days are all
done already are skipped.
"""
import glob
import os
import struct
import sys
import time
from datetime import datetime, timedelta
from multiprocessing import Pool

import zstandard

BASE_DIR = "/student_work/gengler2/Globex Parsing"  # <- set this once
PCAP_DIR = os.path.join(BASE_DIR, "pcaps")
OUT_DIR = os.path.join(BASE_DIR, "top_of_book")
DEFAULT_RANGE = ("20250201", "20250430")
MAX_PARALLEL_WEEKS = 16

SECURITY_IDS = {
    # Treasury futures
    "ZTH5": 42111442, "ZTM5": 42325992,
    "Z3NH5": 42139275, "Z3NM5": 42274323,
    "ZFH5": 42072515, "ZFM5": 42325990,
    "ZNH5": 42002219, "ZNM5": 42004113,
    "TNH5": 42004106, "TNM5": 42002878,
    "ZBH5": 42004096, "ZBM5": 42004255,
    "UBH5": 42002512, "UBM5": 42001682,
    "TWEH5": 42001536, "TWEM5": 42005261,
    # 30-Day Fed Funds futures
    "ZQG5": 279262, "ZQH5": 719865, "ZQJ5": 713217, "ZQK5": 762471,
    "ZQM5": 203763, "ZQN5": 496988,
}
SYMBOL = {sid: sym for sym, sid in SECURITY_IDS.items()}

BOOK_TEMPLATE = 46  # MDIncrementalRefreshBook
CHANNEL_RESET_TEMPLATE = 4
END_OF_EVENT = 0x80  # MatchEventIndicator bit: last message of a matching event
OUTRIGHT_DEPTH = 10
IMPLIED_DEPTH = 2
NULL_PRICE = 0x7FFFFFFFFFFFFFFF

# MDEntryType -> (book index, side) ; books: 0 = outright, 1 = implied
ENTRY_TYPES = {ord("0"): (0, 0), ord("1"): (0, 1), ord("E"): (1, 0), ord("F"): (1, 1)}

PCAP_HEADER_LEN = 24
RECORD_HEADER_LEN = 16


class Instrument:
    def __init__(self):
        # levels[book][side] is a list of [price, size] (or None if unknown)
        self.levels = [[[], []], [[], []]]
        self.last = None

    def clear(self):
        self.levels = [[[], []], [[], []]]

    def apply(self, book, side, level, action, price, size):
        depth = OUTRIGHT_DEPTH if book == 0 else IMPLIED_DEPTH
        levels = self.levels[book][side]
        i = level - 1
        if action == 0:  # New: insert and push deeper levels down
            while len(levels) < i:
                levels.append(None)
            levels.insert(i, [price, size])
            del levels[depth:]
        elif action in (1, 5):  # Change, Overlay
            while len(levels) <= i:
                levels.append(None)
            levels[i] = [price, size]
        elif action == 2:  # Delete: remove and pull deeper levels up
            if i < len(levels):
                levels.pop(i)
        elif action == 3:  # DeleteThru: clear this side
            levels.clear()
        elif action == 4:  # DeleteFrom: remove the top `level` levels
            del levels[:level]

    def best(self, side):
        better = max if side == 0 else min
        tops = [b[side][0] for b in self.levels if b[side] and b[side][0]]
        if not tops:
            return None, 0
        price = better(t[0] for t in tops)
        return price, sum(t[1] for t in tops if t[0] == price)

    def top(self):
        return self.best(0) + self.best(1)


def read_exact(stream, n):
    chunks = []
    while n > 0:
        chunk = stream.read(n)
        if not chunk:
            break
        chunks.append(chunk)
        n -= len(chunk)
    return b"".join(chunks)


def udp_payload(frame):
    eth_type_at = 12
    (eth_type,) = struct.unpack_from(">H", frame, eth_type_at)
    while eth_type in (0x8100, 0x88A8):
        eth_type_at += 4
        (eth_type,) = struct.unpack_from(">H", frame, eth_type_at)
    ip = eth_type_at + 2
    udp = ip + (frame[ip] & 0x0F) * 4
    (port,) = struct.unpack_from(">H", frame, udp + 2)
    return port, frame[udp + 8:]


def packets(path):
    with open(path, "rb") as fh:
        stream = zstandard.ZstdDecompressor().stream_reader(fh)
        header = read_exact(stream, PCAP_HEADER_LEN)
        endian = "<" if header[:4] in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1") else ">"
        record_format = endian + "IIII"
        while True:
            record = read_exact(stream, RECORD_HEADER_LEN)
            if len(record) < RECORD_HEADER_LEN:
                return
            _, _, captured_len, _ = struct.unpack(record_format, record)
            yield read_exact(stream, captured_len)


def format_price(mantissa):
    return "" if mantissa is None else repr(mantissa / 1e9)


def process_day(day, instruments, port_of):
    in_path = os.path.join(PCAP_DIR, f"{day}.pcap.zst")
    out_path = os.path.join(OUT_DIR, f"{day}.csv.zst")
    partial_path = out_path + ".partial"
    rows = 0
    touched = set()
    start = time.time()

    with open(partial_path, "wb") as fh:
        with zstandard.ZstdCompressor(level=9, threads=4).stream_writer(fh, closefd=False) as raw:
            def write(line):
                raw.write(line.encode())

            write("transact_time_ns,symbol,bid_px,bid_sz,ask_px,ask_sz\n")

            def flush(transact_time):
                nonlocal rows
                for sid in touched:
                    inst = instruments[sid]
                    top = inst.top()
                    if top != inst.last:
                        inst.last = top
                        bid_px, bid_sz, ask_px, ask_sz = top
                        write(f"{transact_time},{SYMBOL[sid]},{format_price(bid_px)},{bid_sz},"
                              f"{format_price(ask_px)},{ask_sz}\n")
                        rows += 1
                touched.clear()

            for n, frame in enumerate(packets(in_path), 1):
                port, payload = udp_payload(frame)
                offset = 12  # MDP packet header: sequence number + sending time
                while offset + 10 <= len(payload):
                    size, block_length, template = struct.unpack_from("<HHH", payload, offset)
                    if size < 10:
                        break
                    body = offset + 10

                    if template == BOOK_TEMPLATE:
                        transact_time, match_event = struct.unpack_from("<QB", payload, body)
                        group = body + block_length
                        entry_length, count = struct.unpack_from("<HB", payload, group)
                        entry = group + 3
                        for _ in range(count):
                            price, size_, sid, _, _, level, action, entry_type = struct.unpack_from(
                                "<qiiIiBBB", payload, entry)
                            entry += entry_length
                            if sid not in SYMBOL or entry_type not in ENTRY_TYPES:
                                continue
                            book, side = ENTRY_TYPES[entry_type]
                            inst = instruments.setdefault(sid, Instrument())
                            port_of[sid] = port
                            inst.apply(book, side, level, action,
                                       None if price == NULL_PRICE else price, size_)
                            touched.add(sid)
                        if match_event & END_OF_EVENT:
                            flush(transact_time)

                    elif template == CHANNEL_RESET_TEMPLATE:
                        for sid, inst in instruments.items():
                            if port_of.get(sid) == port:
                                inst.clear()
                                touched.add(sid)

                    offset += size

                if n % 5_000_000 == 0:
                    print(f"  {day}: {n:,} packets, {rows:,} rows ({time.time() - start:,.0f}s)",
                          flush=True)

    os.rename(partial_path, out_path)  # only finished days get the final name
    print(f"{day}: {rows:,} rows -> {out_path} "
          f"({os.path.getsize(out_path) / 1e9:.3f} GB, {time.time() - start:,.0f}s)", flush=True)


def process_week(days):
    instruments = {}
    port_of = {}
    for day in days:
        process_day(day, instruments, port_of)


def weeks_to_run(first, last):
    """Group available days into weeks starting on Sunday."""
    weeks = {}
    d = datetime.strptime(first, "%Y%m%d").date()
    end = datetime.strptime(last, "%Y%m%d").date()
    while d <= end:
        day = d.strftime("%Y%m%d")
        if os.path.exists(os.path.join(PCAP_DIR, f"{day}.pcap.zst")):
            sunday = d - timedelta(days=(d.weekday() + 1) % 7)
            weeks.setdefault(sunday, []).append(day)
        d += timedelta(days=1)

    result = []
    for sunday, days in sorted(weeks.items()):
        if all(os.path.exists(os.path.join(OUT_DIR, f"{day}.csv.zst")) for day in days):
            print(f"Week of {sunday}: already done, skipping")
            continue
        if days[0] != sunday.strftime("%Y%m%d"):
            print(f"Week of {sunday}: WARNING, no filtered pcap for the Sunday open, "
                  f"books will be incomplete")
        result.append(days)
    return result


def run():
    args = sys.argv[1:]
    first, last = (args[0], args[-1]) if args else DEFAULT_RANGE
    os.makedirs(OUT_DIR, exist_ok=True)
    weeks = weeks_to_run(first, last)
    if not weeks:
        sys.exit("Nothing to do.")
    with Pool(min(len(weeks), MAX_PARALLEL_WEEKS)) as pool:
        pool.map(process_week, weeks, chunksize=1)
    print("All weeks finished.")


if __name__ == "__main__":
    run()