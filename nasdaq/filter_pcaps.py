"""Filter raw Nasdaq TotalView-ITCH 5.0 pcaps down to one stock (TLT), one
merged .pcap.zst per day.

Usage:  python3 filter_pcaps.py                      (Feb 1 - Apr 30 2025)
        python3 filter_pcaps.py 20250203             (one day)
        python3 filter_pcaps.py 20250203 20250214    (a range)

Days are Nasdaq trading days in US Eastern time. The raw folders do not line
up with them: a session runs until about 8pm ET, so its last part spills into
the next folder (the reason there are Saturday folders but no Sunday ones).
So each 10-minute file is given to the trading day of its first packet's
timestamp, converted to ET, regardless of which folder it sits in.

Weekends are skipped, and so are days whose output already exists, so an
interrupted run can simply be started again.

How it works: ITCH identifies each stock by a "stock locate" code that is
assigned fresh every day in the Stock Directory ('R') messages sent before the
open. So each day is done in two passes:
  1. Read the day's files in order until the 'R' message for TLT turns up,
     and note its locate code.
  2. Filter all of the day's files in parallel, keeping every packet that
     holds at least one message for that locate code, or a System Event
     ('S', locate 0) message.
Packets are kept whole, so a kept packet can also hold messages for other
stocks; whoever parses the output should still check the locate code. Packets
for other stocks are dropped, so MoldUDP64 sequence numbers will have gaps.
"""
import glob
import os
import shutil
import struct
import sys
import time
from datetime import datetime, timedelta
from multiprocessing import Pool
from zoneinfo import ZoneInfo

import zstandard

BASE_DIR = "/student_work/gengler2/Nasdaq Parsing"  # <- set this once
RAW_DIR = "/db_pcaps/xnas_pcaps"
OUT_DIR = os.path.join(BASE_DIR, "pcaps")
DEFAULT_RANGE = ("20250201", "20250430")

WORKERS = 64
MIN_FREE_GB = 20  # shared drive: stop well before filling it

SYMBOL = b"TLT".ljust(8)  # ITCH pads symbols with spaces to 8 bytes

FINAL_LEVEL = 19
FINAL_WINDOW_LOG = 27  # largest window readers accept without --long
FINAL_THREADS = 32

PCAP_HEADER_LEN = 24
RECORD_HEADER_LEN = 16
MOLD_HEADER_LEN = 20  # session (10) + sequence number (8) + message count (2)
CHUNK = 1 << 20
EASTERN = ZoneInfo("America/New_York")


def read_exact(stream, n):
    chunks = []
    while n > 0:
        chunk = stream.read(n)
        if not chunk:
            break
        chunks.append(chunk)
        n -= len(chunk)
    return b"".join(chunks)


def records(src):
    """Yield (pcap header, record header, frame) for each packet in a .pcap.zst."""
    stream = zstandard.ZstdDecompressor().stream_reader(src)
    header = read_exact(stream, PCAP_HEADER_LEN)
    endian = "<" if header[:4] in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1") else ">"
    record_format = endian + "IIII"
    while True:
        record = read_exact(stream, RECORD_HEADER_LEN)
        if len(record) < RECORD_HEADER_LEN:
            return
        _, _, captured_len, _ = struct.unpack(record_format, record)
        yield header, record, read_exact(stream, captured_len)


def first_packet_time(path):
    """Return the first packet's capture time as a UTC epoch second, else None."""
    with open(path, "rb") as src:
        stream = zstandard.ZstdDecompressor().stream_reader(src)
        header = read_exact(stream, PCAP_HEADER_LEN)
        record = read_exact(stream, RECORD_HEADER_LEN)
    if len(record) < RECORD_HEADER_LEN:
        return None
    endian = "<" if header[:4] in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1") else ">"
    (seconds,) = struct.unpack_from(endian + "I", record)
    return seconds


def sources_for(day):
    """Return the raw files whose first packet falls on trading day `day` (ET),
    in time order. They can sit in that day's folder or the next one."""
    d = datetime.strptime(day, "%Y%m%d").date()
    folders = [d, d + timedelta(days=1)]
    found = []
    for folder in folders:
        for path in glob.glob(os.path.join(RAW_DIR, folder.strftime("%Y%m%d"), "*.pcap.zst")):
            seconds = first_packet_time(path)
            if seconds is not None and datetime.fromtimestamp(seconds, EASTERN).date() == d:
                found.append((seconds, path))
    return [path for _, path in sorted(found)]


def udp_payload(frame):
    """Return the UDP payload of an IPv4 Ethernet frame, else None."""
    eth_type_at = 12
    (eth_type,) = struct.unpack_from(">H", frame, eth_type_at)
    while eth_type in (0x8100, 0x88A8):  # VLAN tags
        eth_type_at += 4
        (eth_type,) = struct.unpack_from(">H", frame, eth_type_at)
    if eth_type != 0x0800:
        return None
    ip = eth_type_at + 2
    if frame[ip + 9] != 17:  # not UDP
        return None
    udp = ip + (frame[ip] & 0x0F) * 4
    return frame[udp + 8:]


def itch_messages(payload):
    """Yield (offset, length) of each ITCH message in a MoldUDP64 packet."""
    if len(payload) < MOLD_HEADER_LEN:
        return
    (count,) = struct.unpack_from(">H", payload, 18)
    if count == 0xFFFF:  # end of session
        return
    offset = MOLD_HEADER_LEN
    for _ in range(count):
        if offset + 2 > len(payload):
            return
        (length,) = struct.unpack_from(">H", payload, offset)
        offset += 2
        if length == 0 or offset + length > len(payload):
            return
        yield offset, length
        offset += length


def find_locate(sources):
    """Return the stock locate code for SYMBOL, from the day's 'R' messages."""
    for path in sources:
        with open(path, "rb") as src:
            for _, _, frame in records(src):
                try:
                    payload = udp_payload(frame)
                    if payload is None:
                        continue
                    for offset, length in itch_messages(payload):
                        # 'R': type(1) locate(2) tracking(2) timestamp(6) stock(8) ...
                        if (payload[offset] == ord("R") and length >= 19
                                and payload[offset + 11:offset + 19] == SYMBOL):
                            (locate,) = struct.unpack_from(">H", payload, offset + 1)
                            return locate
                except (struct.error, IndexError):
                    continue
    return None


def keep_packet(payload, locate):
    for offset, length in itch_messages(payload):
        if length < 3:
            continue
        if payload[offset] == ord("S"):  # System Event: market open/close etc.
            return True
        (msg_locate,) = struct.unpack_from(">H", payload, offset + 1)
        if msg_locate == locate:
            return True
    return False


def filter_file(job):
    """Filter one raw file into a quickly compressed part file."""
    src_path, part_path, locate = job
    raw_in = PCAP_HEADER_LEN
    kept = 0
    with open(src_path, "rb") as src, open(part_path, "wb") as fh:
        with zstandard.ZstdCompressor(level=1).stream_writer(fh, closefd=False) as out:
            wrote_header = False
            for header, record, frame in records(src):
                if not wrote_header:
                    out.write(header)
                    wrote_header = True
                raw_in += RECORD_HEADER_LEN + len(frame)
                try:
                    payload = udp_payload(frame)
                    if payload is None or not keep_packet(payload, locate):
                        continue
                except (struct.error, IndexError):
                    continue
                out.write(record)
                out.write(frame)
                kept += RECORD_HEADER_LEN + len(frame)
    return raw_in, kept


def append_part(out, path, first):
    with open(path, "rb") as src:
        stream = zstandard.ZstdDecompressor().stream_reader(src)
        header = read_exact(stream, PCAP_HEADER_LEN)
        if first:
            out.write(header)  # keep only the first file's pcap header
        while chunk := stream.read(CHUNK):
            out.write(chunk)


def free_gb():
    return shutil.disk_usage(OUT_DIR).free / 1e9


def gb(n):
    return f"{n / 1e9:,.2f} GB"


def filter_day(day, sources, pool):
    """Filter one day. Returns False if it stopped for lack of disk space."""
    out_path = os.path.join(OUT_DIR, f"{day}.pcap.zst")
    partial_path = out_path + ".partial"
    zst_in = sum(os.path.getsize(s) for s in sources)
    print(f"{day}: {len(sources)} files, {gb(zst_in)} input, {free_gb():.0f} GB free", flush=True)

    locate = find_locate(sources)
    if locate is None:
        print(f"{day}: no Stock Directory message for {SYMBOL.decode().strip()}, skipping")
        return True
    print(f"{day}: {SYMBOL.decode().strip()} has stock locate {locate}", flush=True)

    parts_dir = os.path.join(OUT_DIR, f"{day}_parts")
    os.makedirs(parts_dir, exist_ok=True)
    jobs = [(s, os.path.join(parts_dir, os.path.basename(s)), locate) for s in sources]

    params = zstandard.ZstdCompressionParameters.from_level(
        FINAL_LEVEL, window_log=FINAL_WINDOW_LOG, enable_ldm=True, threads=FINAL_THREADS
    )
    start = time.time()
    raw_in = 0
    kept = 0
    out_of_space = False

    # Each part is merged into the daily file and deleted as soon as it is
    # filtered, so only a few parts sit on disk at any moment.
    with open(partial_path, "wb") as fh:
        with zstandard.ZstdCompressor(compression_params=params).stream_writer(fh, closefd=False) as out:
            for i, (file_raw, file_kept) in enumerate(pool.imap(filter_file, jobs), 1):
                raw_in += file_raw
                kept += file_kept
                append_part(out, jobs[i - 1][1], first=(i == 1))
                os.remove(jobs[i - 1][1])
                if free_gb() < MIN_FREE_GB:
                    out_of_space = True
                    break

    shutil.rmtree(parts_dir, ignore_errors=True)
    if out_of_space:
        os.remove(partial_path)
        print(f"{day}: stopped, free space fell below {MIN_FREE_GB} GB. Partial output deleted.")
        return False

    os.rename(partial_path, out_path)  # only finished days get the final name
    zst_out = os.path.getsize(out_path)
    print(f"{day}: done in {time.time() - start:,.0f}s. {gb(zst_in)} -> {gb(zst_out)} "
          f"(uncompressed {gb(raw_in)} -> {gb(kept)})", flush=True)
    return True


def days_between(first, last):
    d = datetime.strptime(first, "%Y%m%d").date()
    end = datetime.strptime(last, "%Y%m%d").date()
    while d <= end:
        yield d
        d += timedelta(days=1)


def run():
    args = sys.argv[1:]
    first, last = (args[0], args[-1]) if args else DEFAULT_RANGE
    os.makedirs(OUT_DIR, exist_ok=True)

    with Pool(WORKERS) as pool:
        for d in days_between(first, last):
            day = d.strftime("%Y%m%d")
            if d.weekday() >= 5:  # Saturday, Sunday
                continue
            if os.path.exists(os.path.join(OUT_DIR, f"{day}.pcap.zst")):
                print(f"{day}: already done, skipping")
                continue
            sources = sources_for(day)
            if not sources:
                print(f"{day}: no raw files (holiday?), skipping")
                continue
            if not filter_day(day, sources, pool):
                sys.exit("Stopping: not enough disk space.")
    print("All days finished.")


if __name__ == "__main__":
    run()
