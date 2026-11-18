"""Filter raw CME Globex pcaps down to channels 344 (treasury futures) and
348 (fed funds futures), one merged .pcap.zst per day.

Usage:  python3 filter_pcaps.py                      (Feb 1 - Apr 30 2025)
        python3 filter_pcaps.py 20250203             (one day)
        python3 filter_pcaps.py 20250203 20250214    (a range)

Saturdays are skipped, and so are days whose output already exists, so an
interrupted run can simply be started again.
"""
import glob
import os
import shutil
import struct
import sys
import time
from collections import Counter
from datetime import datetime, timedelta
from multiprocessing import Pool

import zstandard

BASE_DIR = "/student_work/gengler2/Globex Parsing"  # <- set this once
RAW_DIR = "/db_pcaps/glbx_pcaps"
OUT_DIR = os.path.join(BASE_DIR, "pcaps")
DEFAULT_RANGE = ("20250201", "20250430")

WORKERS = 64
MIN_FREE_GB = 20  # shared drive: stop well before filling it

# Feed A for channel 344 (treasury futures) and 348 (fed funds futures).
KEEP_PORTS = {14344, 14348}

FINAL_LEVEL = 19
FINAL_WINDOW_LOG = 27  # largest window readers accept without --long
FINAL_THREADS = 32

PCAP_HEADER_LEN = 24
RECORD_HEADER_LEN = 16
CHUNK = 1 << 20


def read_exact(stream, n):
    chunks = []
    while n > 0:
        chunk = stream.read(n)
        if not chunk:
            break
        chunks.append(chunk)
        n -= len(chunk)
    return b"".join(chunks)


def destination_port(frame):
    """Return the UDP destination port of an IPv4 Ethernet frame, else None."""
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
    (port,) = struct.unpack_from(">H", frame, udp + 2)
    return port


def filter_file(job):
    """Filter one 10-minute file into a quickly compressed part file."""
    src_path, part_path = job
    raw_in = PCAP_HEADER_LEN
    kept = Counter()
    with open(src_path, "rb") as src, open(part_path, "wb") as fh:
        stream = zstandard.ZstdDecompressor().stream_reader(src)
        header = read_exact(stream, PCAP_HEADER_LEN)
        endian = "<" if header[:4] in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1") else ">"
        record_format = endian + "IIII"
        with zstandard.ZstdCompressor(level=1).stream_writer(fh, closefd=False) as out:
            out.write(header)
            while True:
                record = read_exact(stream, RECORD_HEADER_LEN)
                if len(record) < RECORD_HEADER_LEN:
                    break
                _, _, captured_len, _ = struct.unpack(record_format, record)
                frame = read_exact(stream, captured_len)
                raw_in += RECORD_HEADER_LEN + captured_len
                try:
                    port = destination_port(frame)
                except (struct.error, IndexError):
                    continue
                if port in KEEP_PORTS:
                    out.write(record)
                    out.write(frame)
                    kept[port] += RECORD_HEADER_LEN + captured_len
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


def filter_day(day, pool):
    """Filter one day. Returns False if it stopped for lack of disk space."""
    sources = sorted(glob.glob(os.path.join(RAW_DIR, day, "*.pcap.zst")))
    out_path = os.path.join(OUT_DIR, f"{day}.pcap.zst")
    partial_path = out_path + ".partial"
    parts_dir = os.path.join(OUT_DIR, f"{day}_parts")
    os.makedirs(parts_dir, exist_ok=True)
    jobs = [(s, os.path.join(parts_dir, os.path.basename(s))) for s in sources]
    zst_in = sum(os.path.getsize(s) for s in sources)
    print(f"{day}: {len(sources)} files, {gb(zst_in)} input, {free_gb():.0f} GB free", flush=True)

    params = zstandard.ZstdCompressionParameters.from_level(
        FINAL_LEVEL, window_log=FINAL_WINDOW_LOG, enable_ldm=True, threads=FINAL_THREADS
    )
    start = time.time()
    raw_in = 0
    kept = Counter()
    out_of_space = False

    # Each part is merged into the daily file and deleted as soon as it is
    # filtered, so only a few parts sit on disk at any moment.
    with open(partial_path, "wb") as fh:
        with zstandard.ZstdCompressor(compression_params=params).stream_writer(fh, closefd=False) as out:
            for i, (file_raw, file_kept) in enumerate(pool.imap(filter_file, jobs), 1):
                raw_in += file_raw
                kept.update(file_kept)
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
    by_channel = ", ".join(f"{port - 14000}: {gb(n)}" for port, n in sorted(kept.items()))
    print(f"{day}: done in {time.time() - start:,.0f}s. {gb(zst_in)} -> {gb(zst_out)} "
          f"(uncompressed {gb(raw_in)} -> {gb(sum(kept.values()))}; by channel {by_channel})",
          flush=True)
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
            if d.weekday() == 5:  # Saturday
                continue
            if os.path.exists(os.path.join(OUT_DIR, f"{day}.pcap.zst")):
                print(f"{day}: already done, skipping")
                continue
            if not glob.glob(os.path.join(RAW_DIR, day, "*.pcap.zst")):
                print(f"{day}: no raw files (holiday?), skipping")
                continue
            if not filter_day(day, pool):
                sys.exit("Stopping: not enough disk space.")
    print("All days finished.")


if __name__ == "__main__":
    run()