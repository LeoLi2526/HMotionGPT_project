"""Decode the observed 98-byte format without claiming calibrated units."""
from bisect import bisect_right
import csv
import re

SIZE = 98
PATTERN = re.compile(rb"\xaa\xaa\x5f.{94}\x55", re.S)


def packets(raw):
    return [(m.start(), int.from_bytes(m[0][3:7], "big")) for m in PATTERN.finditer(raw)]


def recognized(frames):
    return any(c[0] - b[0] == b[0] - a[0] == SIZE for a, b, c in zip(frames, frames[1:], frames[2:]))


def decode(raw, frames, chunks, starts, directory):
    """Never join missing bytes or infer packet timestamps across resets."""
    invalid, fragments = [], []
    first, tail = frames[0][0], frames[-1][0] + SIZE
    for pos, length in ((0, first), (tail, len(raw) - tail)):
        if length:
            (fragments if length < SIZE else invalid).append(
                dict(raw_offset=pos, raw_bytes=length, reason="unparsed_boundary"))
    fields = ["row_index", "raw_offset", "raw_bytes", "column_count", "packet_index",
              "sample_index", "packet_tick", "clock_segment", "completion_chunk_index",
              "host_receive_completion_utc_ns", "host_receive_completion_monotonic_ns",
              "device_clock_source", "qc_flags"] + [f"value_{i}" for i in range(1, 9)]
    segment = 0
    with (directory / "rows.csv").open("x", newline="", encoding="utf8") as data, \
            (directory / "packets.csv").open("x", newline="", encoding="utf8") as out:
        writer = csv.writer(data)
        writer.writerow(fields)
        packet = csv.writer(out)
        packet.writerow(["packet_index", "raw_offset", "packet_tick", "clock_segment",
                         "host_receive_completion_monotonic_ns", "host_receive_completion_utc_ns",
                         "ax", "ay", "az", "gx", "gy", "gz", "pitch", "roll", "yaw", "battery_raw"])
        for j, (pos, tick) in enumerate(frames):
            if j:
                prev, old_tick = frames[j-1]
                if pos != prev + SIZE or tick - old_tick != 20:
                    segment += 1
                    invalid.append(dict(raw_offset=prev+SIZE, raw_bytes=pos-prev-SIZE,
                                        tick_delta=tick-old_tick, reason="packet_boundary"))
            idx = bisect_right(starts, pos + SIZE - 1) - 1
            c = chunks[idx]
            ns, utc = c["host_receive_monotonic_ns"], c["host_receive_utc_ns"]
            packet.writerow([j, pos, tick, segment, ns, utc, *raw[pos+7:pos+16], raw[pos+96]])
            for i in range(10):
                off = pos + 16 + i * 8
                writer.writerow([j*10+i, off, 8, 8, j, i, tick, segment, idx, utc, ns,
                                 "packet_counter_candidate_ms", "uint8_units_and_anchor_unverified",
                                 *raw[off:off+8]])
    return invalid, fragments, segment + 1
