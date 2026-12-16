"""Track an interrupted live window without treating reconnects as continuous data."""
import asyncio
import re
import sys
import time
import uuid

import ering_protocol as protocol
from sichiray_capture import OperatorStop


async def paired_service(address, timeout, log):
    """Windows fallback only for the explicitly selected, already paired v2 device."""
    if sys.platform != "win32" or not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", address):
        return None
    from bleak.backends.device import BLEDevice
    from winrt.windows.devices.bluetooth import BluetoothLEDevice, BluetoothCacheMode
    device = None
    try:
        async with asyncio.timeout(timeout):
            device = await BluetoothLEDevice.from_bluetooth_address_async(int(address.replace(":", ""), 16))
            if not device or not device.device_information.pairing.is_paired:
                return None
            services = await device.get_gatt_services_for_uuid_async(
                uuid.UUID(protocol.SERVICE_UUID), BluetoothCacheMode.UNCACHED)
            try:
                log("paired_service", status=services.status.name, count=len(services.services))
                if services.status.name == "SUCCESS" and services.services:
                    return BLEDevice(address, device.name, None)
            finally:
                for service in services.services:
                    service.close()
    except OSError as exc:
        raise ConnectionError(f"Windows service query failed: {exc}") from exc
    finally:
        if device:
            device.close()
    return None


class LiveWindow:
    def __init__(self, recorder, seconds, retries):
        self.stop = OperatorStop.from_env()
        self.recorder = recorder
        self.seconds = seconds
        self.retries = retries
        self.deadline = None
        self.last = None
        self.segment = 0
        self.first = True
        self.gaps = 0
        self.stage = "initial"
        self.attempt = 0
        self.last_live = None

    def log(self, kind, **values):
        self.recorder.event(kind, attempt=self.attempt, host_monotonic_ns=time.perf_counter_ns(),
                            host_utc_ns=time.time_ns(), **values)
        # Recorder.event flushes the append-only file. Avoid synchronous fsync of
        # all streams on every event inside the BLE notification callback.

    def start_live(self):
        now = time.monotonic()
        if self.stop:
            self.stop.start()
        if self.deadline is None:
            self.deadline = now + self.seconds
        self.stage = "live"
        self.last_live = now
        return max(0, self.deadline - now)

    def received(self, frame, mono):
        if frame["type"] == 0x13:
            self.log("device_gap", capture_id=frame["capture_id"], **frame["decoded"])
        if frame["type"] != 0x11 or frame["flags"] & 2 or self.stage not in ("live", "enabling"):
            return
        self.last_live = time.monotonic()
        d = frame["decoded"]
        now = dict(generation=frame["capture_id"], sequence=frame["sequence"],
                   first_us=d["first_sample_us"], period_us=d["period_us"],
                   count=d["count"], config=frame["sample_config_id"], rx_ns=mono)
        prev = self.last
        if self.first:
            self.segment += 1
            self.log("imu_segment_start", segment=self.segment, first=now)
        if prev:
            boundary = (prev["generation"] != now["generation"] or
                        prev["config"] != now["config"] or now["first_us"] < prev["first_us"])
            delta = None if boundary else now["first_us"] - (
                prev["first_us"] + prev["count"] * prev["period_us"])
            rx_gap = (mono - prev["rx_ns"]) / 1e9
            if self.first or boundary or rx_gap > 2 or abs(delta) >= max(1, now["period_us"]):
                self.gaps += 1
                self.log("imu_boundary", previous=prev, current=now, reconnected=self.first,
                         clock_or_config_change=boundary, host_receive_interval_s=rx_gap,
                         nominal_boundary_delta_us=delta, missing_samples=None)
        self.last = now
        self.first = False

    async def observe(self, link):
        remaining = self.start_live()
        next_sync = time.monotonic() + 8
        while remaining > 0:
            if self.stop and self.stop.requested():
                break
            await link.observe(min(remaining, self.stop.interval if self.stop else 1.0))
            if time.monotonic() - self.last_live > 4:
                raise ConnectionError("No live IMU batches for 4 seconds")
            if self.stop and self.stop.requested():
                break
            if next_sync <= time.monotonic() < self.deadline - 3:
                await link.synchronize()
                next_sync = time.monotonic() + 8
            remaining = self.deadline - time.monotonic()
        if self.first and not (self.stop and self.stop.triggered):
            raise ConnectionError("No live IMU batch received in this connection")
        if self.stop:
            self.stop.finish()
        self.stage = "closing"

    async def _connect_until_stop(self, connect):
        # Only cancel setup. Live observation owns LIVE_CONTROL off, final
        # clock/status queries and unsubscribe, even when the stop file exists.
        if self.stop.requested(force=True):
            raise RuntimeError("Operator stopped before BLE discovery")
        setup = ("discovery", "paired_service", "connect", "handshake")
        task = asyncio.create_task(connect(self))
        try:
            while not task.done() and self.stage in setup:
                if self.stop.requested():
                    raise RuntimeError(f"Operator stopped during BLE {self.stage}")
                await asyncio.wait({task}, timeout=self.stop.interval)
            await task
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    async def run(self, connect, retry_errors):
        for attempt in range(self.retries + 1):
            self.attempt = attempt + 1
            self.first = True
            self.stage = "discovery"
            self.log("connect_attempt")
            try:
                async with asyncio.timeout_at(self.deadline + 10 if self.deadline else None):
                    if self.stop:
                        await self._connect_until_stop(connect)
                        if self.first:
                            raise ConnectionError("No live IMU batch received in this connection")
                    else:
                        await connect(self)
                self.log("window_closed", segments=self.segment, boundaries=self.gaps, last=self.last)
                return
            except retry_errors as exc:
                self.log("link_failure", stage=self.stage, error=f"{type(exc).__name__}: {exc}",
                         last=self.last, open_gap=self.stage == "live")
                delay = min(2 ** attempt, 4)
                if ((self.stop and self.stop.requested(force=True)) or
                        attempt >= self.retries or self.stage == "closing" or
                        self.deadline is not None and time.monotonic() + delay >= self.deadline):
                    raise
                self.log("retry_scheduled", delay_s=delay)
                if self.stop:
                    until = time.monotonic() + delay
                    while (remaining := until - time.monotonic()) > 0:
                        await asyncio.sleep(min(remaining, self.stop.interval))
                        if self.stop.requested():
                            raise
                else:
                    await asyncio.sleep(delay)
                if self.deadline is not None and time.monotonic() >= self.deadline:
                    raise
