"""Read-only CMCU-05B engineering recorder. Only FC03 register queries are sent."""

import argparse
import csv
import json
from pathlib import Path
import struct
import sys
import time

import experiment_session as session
from sichiray_capture import OperatorStop

RATE_HZ = {0: 10, 1: 50, 2: 100, 3: 200, 4: 500, 5: 1000}
CONFIG = (18, 5)
AD = (9, 9)  # Full bank per manual p.9. Only enabled channels may be meaningful.
AD_FIVE = (9, 5)  # CH1-5, verified on the five-channel configuration.


def ad_header(count):
    return ["index", "request_monotonic_ns", "host_monotonic_ns", "host_utc_ns",
            "round_trip_ns", *[f"ad_ch{i}" for i in range(1, count + 1)]]


def crc(data):
    value = 0xffff
    for byte in data:
        value ^= byte
        for _ in range(8):
            value = (value >> 1) ^ (0xa001 if value & 1 else 0)
    return struct.pack("<H", value)


def request(address, bank):
    if not 1 <= address <= 247 or bank not in (CONFIG, AD, AD_FIVE):
        raise ValueError("Unsupported address or register range")
    data = struct.pack(">BBHH", address, 3, *bank)
    return data + crc(data)


def decode(packet, address, count):
    if len(packet) < 5:
        raise ValueError("timeout_or_short")
    if packet[-2:] != crc(packet[:-2]):
        raise ValueError("bad_crc")
    if packet[0] != address:
        raise ValueError("wrong_address")
    if packet[1] == 0x83 and len(packet) == 5:
        raise ValueError(f"modbus_exception_{packet[2]}")
    if packet[1] != 3 or packet[2] != 2 * count or len(packet) != 5 + 2 * count:
        raise ValueError("bad_function_or_length")
    return struct.unpack(f">{count}H", packet[3:-2])


def exchange(link, raw, address, bank, index):
    tx = request(address, bank)
    event = {"index": index, "request_hex": tx.hex(), "register": bank[0]}
    rx = bytearray()
    event["request_monotonic_ns"] = time.perf_counter_ns()
    try:
        if link.write(tx) != len(tx):
            raise OSError("short_write")
        # pySerial read(size) accumulates fragments until size or timeout.
        rx.extend(link.read(3))
        if len(rx) == 3:
            remaining = 2 if rx[1] == 0x83 else 2 * bank[1] + 2
            rx.extend(link.read(remaining))
        event.update(session.stamp())
        values = decode(rx, address, bank[1])
        return event, values
    except (ValueError, OSError, KeyboardInterrupt) as exc:
        event["error"] = str(exc) or type(exc).__name__
        raise
    finally:
        if "host_monotonic_ns" not in event:
            event.update(session.stamp())
        event["response_hex"] = rx.hex()
        raw.write(json.dumps(event) + "\n")
        raw.flush()


def settings(values, address):
    station, baud_code, channels, rate_code, unit = values
    if station != address or not 1 <= channels <= 9:
        raise ValueError("unexpected_station_or_channel_count")
    return {"station": station, "baud_code": baud_code, "enabled_channels": channels,
            "rate_code": rate_code, "configured_hz": RATE_HZ.get(rate_code), "unit_code": unit}


def record(out, connect, address, seconds, poll_hz):
    """Keep failed attempts. Stop on a bad response to avoid mispairing a late reply."""
    if not (0 < seconds <= 3600 and 1 <= poll_hz <= 200):
        raise ValueError("Expected 0 < seconds <= 3600 and 1 <= poll-hz <= 200")
    request(address, CONFIG)
    stop = OperatorStop.from_env()
    out.mkdir(parents=True, exist_ok=False)
    raw_path = out / "transactions.jsonl"
    report = {"schema_version": 1, "protocol": "CMCU-05B FC03 candidate", "address": address,
              "started": session.stamp(), "clock": time.get_clock_info("perf_counter").implementation,
              "time_source": "pc_receive_proxy", "device_timestamp": None,
              "poll_target_hz": poll_hz, "requested_seconds": seconds,
              "finger_map": None, "independent_sample_hz": None, "complete": False}
    n = skipped = max_gap = 0
    first = last = None
    period = round(1e9 / poll_hz)
    with raw_path.open("x", encoding="utf8") as raw, (out / "ad.csv").open(
            "x", newline="", encoding="utf8") as stream:
        rows = csv.writer(stream)
        try:
            if stop and stop.requested():
                raise ValueError("Operator stopped before pressure capture")
            with connect() as link:
                _, config = exchange(link, raw, address, CONFIG, 0)
                report["settings"] = settings(config, address)
                bank = AD_FIVE if report["settings"]["enabled_channels"] == 5 else AD
                report["ad_register_count"] = bank[1]
                rows.writerow(ad_header(bank[1]))
                if stop:
                    stop.start()
                    stop.requested(force=True)
                start = due = time.perf_counter_ns()
                end = start + round(seconds * 1e9)
                while due < end:
                    if stop and stop.requested():
                        break
                    now = time.perf_counter_ns()
                    if now < due:
                        delay = (due - now) / 1e9
                        if stop:
                            time.sleep(min(delay, stop.interval))
                            continue
                        time.sleep(delay)
                    now = time.perf_counter_ns()
                    if now >= end:
                        break
                    missed = (now - due) // period
                    skipped += missed
                    due += (missed + 1) * period
                    event, values = exchange(link, raw, address, bank, n + 1)
                    received = event["host_monotonic_ns"]
                    sent = event["request_monotonic_ns"]
                    rows.writerow([n + 1, sent, received, event["host_utc_ns"], received - sent, *values])
                    if last is not None:
                        max_gap = max(max_gap, received - last)
                    else:
                        first = received
                    last = received
                    n += 1
                if stop:
                    report.update(stop.finish())
                report["complete"] = n > 0
            if stop and not n:
                report["error"] = "No valid AD replies"
        except (ValueError, OSError, KeyboardInterrupt) as exc:
            report["error"] = str(exc) or type(exc).__name__
            if stop:
                report["complete"] = False
                report.update(stop.finish())
    report.update(finished=session.stamp(), valid_ad_replies=n, skipped_poll_slots=skipped,
                  reply_hz=(n - 1) * 1e9 / (last - first) if n > 1 and last > first else None,
                  longest_gap_ns=max_gap if n > 1 else None,
                  raw_sha256=session.sha256(raw_path), ad_sha256=session.sha256(out / "ad.csv"))
    session.write_new_json(out / "report.json", report)
    return report


def verify_capture(out):
    """Replay saved exchanges without serial I/O. A complete AD bank is not finger calibration."""
    report = session.read_json(out / "report.json")
    raw_path, ad_path = out / "transactions.jsonl", out / "ad.csv"
    if (session.sha256(raw_path) != report["raw_sha256"]
            or session.sha256(ad_path) != report["ad_sha256"]):
        raise ValueError("pressure SHA-256 mismatch")
    if report["complete"] is not True:
        raise ValueError(report.get("error", "incomplete"))
    address = report["address"]
    # Legacy recordings read all nine registers even with five enabled.
    ad_bank = (9, report.get("ad_register_count", 9))
    if ad_bank not in (AD, AD_FIVE) or (ad_bank == AD_FIVE and report["settings"]["enabled_channels"] != 5):
        raise ValueError("AD width mismatch")
    count = 0
    last = None
    with raw_path.open(encoding="utf8") as raw, ad_path.open(encoding="utf8", newline="") as csv_in:
        rows = csv.reader(csv_in)
        if next(rows, None) != ad_header(ad_bank[1]):
            raise ValueError("AD header mismatch")
        for index, line in enumerate(raw):
            event = json.loads(line)
            bank = ad_bank if index else CONFIG
            if event["index"] != index or event["request_hex"] != request(address, bank).hex():
                raise ValueError("unexpected pressure request")
            values = decode(bytes.fromhex(event["response_hex"]), address, bank[1])
            sent, received = event["request_monotonic_ns"], event["host_monotonic_ns"]
            if received < sent or (last is not None and sent < last):
                raise ValueError("non-monotonic pressure exchange")
            last = received
            if index == 0:
                if settings(values, address) != report["settings"]:
                    raise ValueError("configuration mismatch")
                continue
            expected = [index, sent, received, event["host_utc_ns"], received - sent, *values]
            if next(rows, None) != list(map(str, expected)):
                raise ValueError("AD replay mismatch")
            count += 1
        if not count or count != report["valid_ad_replies"] or next(rows, None) is not None:
            raise ValueError("AD count mismatch")
    return {"raw_verified": True, "valid_ad_replies": count, "settings": report["settings"],
            "time_source": "pc_receive_proxy", "finger_map_verified": False}


def checked_serial(port, usb_id):
    try:
        import serial
        from serial.tools import list_ports
    except ImportError as exc:
        raise OSError("Live capture requires pyserial") from exc

    matches = [p for p in list_ports.comports() if p.device.casefold() == port.casefold()
               and p.vid is not None and p.pid is not None
               and f"{p.vid:04X}:{p.pid:04X}" == usb_id.upper()]
    if len(matches) != 1:
        raise ValueError("Port and USB VID:PID must match the verified pressure board")
    return serial.Serial(matches[0].device, baudrate=115200, timeout=0.25, write_timeout=0.25)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--episode", type=Path, required=True)
    parser.add_argument("--capture-id", required=True)
    parser.add_argument("--port", required=True)
    parser.add_argument("--usb-id", required=True, help="pressure board VID:PID, hexadecimal")
    parser.add_argument("--address", type=int, default=1)
    parser.add_argument("--seconds", type=float, default=5)
    parser.add_argument("--poll-hz", type=int, default=10, help="host polling target only (1–200)")
    args = parser.parse_args(argv)
    try:
        episode = session.require_episode(args.episode)
        out = episode / "pressure_captures" / session.identifier(args.capture_id)
        result = record(out, lambda: checked_serial(args.port, args.usb_id),
                        args.address, args.seconds, args.poll_hz)
        print(json.dumps(result, indent=2))
        return 0 if result["complete"] else 1
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
