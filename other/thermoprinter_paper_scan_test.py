"""Diagnostic A1/A3 paper scan, no printing, F0, reverse or auto retries.

Run from other/ with the existing thermoprinter_label_test.py next to this file.
Requires bleak. AE 00 is a provisional motion-end marker, NOT a proven motor ACK.
A3 bytes 1:3 are interpreted as big-endian experimental sensor readings.
All positions are requested travel, not measured travel.
"""
import argparse
import asyncio
from datetime import datetime
from pathlib import Path
import statistics
import time

from thermoprinter_label_test import (
    Decoder, WRITE, NOTIFY, motion_packet, packet, select_printer,
)

DISTANCE_MM = 25
A3 = packet(0xA3, b'\0')
A3_TIMEOUT = 2.0
AE_TIMEOUT = 10.0


def sensor_value(payload):
    return int.from_bytes(payload[1:3], 'big') if len(payload) >= 3 else None


class Scanner:
    def __init__(self, client, log, poll_interval=0.0):
        self.client = client
        self.log = log
        self.poll_interval = poll_interval
        self.decoder = Decoder()
        self.status = asyncio.Queue()
        self.ready = asyncio.Event()
        self.ready.set()
        self.motion_end = asyncio.Event()
        self.motion_start = None
        self.motion_end_at = None
        self.fault = None

    def notify(self, sender, data):
        now = time.monotonic()
        self.log('RX ' + bytes(data).hex(' ').upper())
        for frame in self.decoder.feed(data):
            if frame[3] != 1:
                continue
            op, payload = frame[2], frame[6:-2]
            if op == 0xA3 and payload:
                self.log(f'A3 status={payload[0]:02X} sensor={sensor_value(payload)} '
                         f'raw={payload.hex(" ").upper()}')
                if payload[0] in (4, 8):
                    self.fault = f'Printer fault: {payload.hex(" ")}'
                elif payload[0] in (1, 9):
                    self.log('WARNING: Paper out status (diagnostic mode).')
                self.status.put_nowait((now, payload))
            elif op == 0xAE:
                if payload == b'\x10':
                    self.ready.clear()
                    self.log('AE 10: printer flow-control pause')
                elif payload == b'\0':
                    self.ready.set()
                    if self.motion_start is not None and not self.motion_end.is_set():
                        self.motion_end_at = now
                        self.motion_end.set()
                        self.log(f'AE 00 marker: {1000*(now-self.motion_start):.1f} ms after A1 TX')

    def check(self):
        if self.fault:
            raise RuntimeError(self.fault)

    async def write(self, frame):
        self.check()
        self.log('TX ' + frame.hex(' ').upper())
        await asyncio.wait_for(
            self.client.write_gatt_char(WRITE, frame, response=False), 3)
        self.check()

    async def start_motion(self, mm):
        await asyncio.wait_for(self.ready.wait(), 3)
        self.check()
        frame, units = motion_packet(0xA1, mm)
        self.motion_end.clear()
        self.motion_end_at = None
        self.motion_start = time.monotonic()
        self.log(f'A1 requested={mm} mm, units={units}')
        await self.write(frame)

    async def wait_motion(self):
        remaining = max(0, AE_TIMEOUT - (time.monotonic() - self.motion_start))
        try:
            await asyncio.wait_for(self.motion_end.wait(), remaining)
        except asyncio.TimeoutError:
            raise RuntimeError('No AE 00 after A1. Motion uncertain; no further movement.') from None
        self.check()

    async def query(self, phase, position=None, during_only=False):
        # Preserve AE 10 flow control even for short queries. Do not send a new
        # during-motion query if AE 00 arrived while waiting for permission.
        await asyncio.wait_for(self.ready.wait(), 3)
        self.check()
        if during_only and self.motion_end.is_set():
            return None
        while not self.status.empty():
            self.status.get_nowait()
        sent = time.monotonic()
        await self.write(A3)
        try:
            received, payload = await asyncio.wait_for(self.status.get(), A3_TIMEOUT)
        except asyncio.TimeoutError:
            raise RuntimeError('No A3 reply; no retry (late reply could be ambiguous).') from None
        self.check()
        if during_only:
            phase = ('before_AE00' if self.motion_end_at is None
                     or received < self.motion_end_at else 'after_AE00')
        rtt = (received - sent)*1000
        since_motion = ('-' if self.motion_start is None else
                        f'{(received-self.motion_start)*1000:.1f}')
        pos = '-' if position is None else str(position)
        self.log(f'SAMPLE phase={phase} requested_mm={pos} '
                 f'status={payload[0]:02X} sensor={sensor_value(payload)} '
                 f'RTT_ms={rtt:.1f} since_A1_ms={since_motion} '
                 f'raw={payload.hex(" ").upper()}')
        return phase, payload, rtt, received

    async def scan(self, continuous, steps=DISTANCE_MM):
        self.motion_start = None
        self.motion_end_at = None
        mode = 'continuous' if continuous else 'step'
        distance = DISTANCE_MM if continuous else steps
        self.log(f'=== SCAN {mode}: requested total {distance} mm ===')
        baseline = await self.query('baseline', 0)
        samples = []
        started = time.monotonic()
        try:
            if continuous:
                await self.start_motion(DISTANCE_MM)
                while not self.motion_end.is_set():
                    if time.monotonic() - self.motion_start >= AE_TIMEOUT:
                        break
                    sample = await self.query('during', during_only=True)
                    if sample is not None:
                        samples.append(sample)
                    if self.poll_interval and not self.motion_end.is_set():
                        try:
                            await asyncio.wait_for(self.motion_end.wait(), self.poll_interval)
                        except asyncio.TimeoutError:
                            pass
                await self.wait_motion()
                self.log(f'MOTION marker duration={(self.motion_end_at-self.motion_start):.3f} s')
                samples.append(await self.query('final', DISTANCE_MM))
            else:
                for mm in range(1, steps+1):
                    await self.start_motion(1)
                    await self.wait_motion()
                    samples.append(await self.query('step', mm))
        finally:
            elapsed = time.monotonic() - started
            before = [s for s in samples if s[0] == 'before_AE00']
            after = [s for s in samples if s[0] == 'after_AE00']
            values = [sensor_value(s[1]) for s in [baseline]+samples
                      if sensor_value(s[1]) is not None]
            self.log(f'SUMMARY mode={mode} elapsed={elapsed:.3f}s '
                     f'samples={len(samples)} (excluding baseline) '
                     f'before_AE00={len(before)} after_AE00={len(after)}')
            if samples:
                self.log(f'A3 RTT ms: min={min(s[2] for s in samples):.1f} '
                         f'mean={statistics.mean(s[2] for s in samples):.1f} '
                         f'max={max(s[2] for s in samples):.1f}')
            if values:
                self.log(f'Sensor min={min(values)} max={max(values)}')
            if len(before) >= 2:
                hz = (len(before)-1)/(before[-1][3]-before[0][3]) if before[-1][3] > before[0][3] else 0
                self.log(f'Pre-AE00 sample rate={hz:.2f} Hz')
        self.log('Scan finished. Check actual travel; AE 00 is not a proven motor-stop ACK.')


async def run(args, log):
    from bleak import BleakClient

    target = args.address or await select_printer(log)
    if target is None:
        return
    async with BleakClient(target, timeout=20) as client:
        scanner = Scanner(client, log, args.poll_ms / 1000)
        await client.start_notify(NOTIFY, scanner.notify)
        await asyncio.sleep(1)
        log('Connected. No automatic movement. Ensure paper is physically present.')
        while True:
            print('\n1 - Пошаговое сканирование 25 мм (или 1 <мм>, 1..100)')
            print('2 - Непрерывное сканирование 25 мм')
            print('0 - Выход')
            parts = (await asyncio.to_thread(input, 'Команда: ')).split()
            if parts == ['0']:
                return
            if parts == ['2']:
                await scanner.scan(True)
            elif parts and parts[0] == '1' and len(parts) <= 2:
                try:
                    steps = int(parts[1]) if len(parts) == 2 else DISTANCE_MM
                    if not 1 <= steps <= 100:
                        raise ValueError
                except ValueError:
                    print('Допустимое расстояние: целое число 1..100 мм.')
                    continue
                await scanner.scan(False, steps)
            else:
                print('Введите 0, 1, 1 <мм> или 2.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--address')
    parser.add_argument('--poll-ms', type=int, default=0,
                        help='Extra delay between continuous queries; default 0 (one outstanding A3)')
    args = parser.parse_args()
    if not 0 <= args.poll_ms <= 1000:
        parser.error('--poll-ms must be 0..1000')
    path = Path.cwd() / ('thermoprinter-paper-scan-' +
                         datetime.now().strftime('%Y%m%d-%H%M%S-%f') + '.log')
    started = time.monotonic()
    with path.open('x', encoding='utf-8') as output:
        def log(message):
            line = f'{time.monotonic()-started:9.3f}s {message}'
            print(line, flush=True)
            output.write(line + '\n')
            output.flush()
        log(f'Log: {path}')
        try:
            asyncio.run(run(args, log))
        except KeyboardInterrupt:
            log('Interrupted. Disconnect is not a motor-stop command.')
            return 130
        except Exception as exc:
            log(f'ERROR: {type(exc).__name__}: {exc}. No retry; inspect printer.')
            return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
