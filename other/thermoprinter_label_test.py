"""
Этот скрипт работает с принтером без TiMini библиотеки непосредственно отправляя команды по Bluetooth.
Для отладки и тестирования принтера.

Interactive V5G label printer experiment, based on a working FunPrint capture.

Scan and select a BLE device (or specify --address to skip discovery).
Connect once and choose operations repeatedly from the console:
  1 [HEX data] - send F0 positioning (default 00 83 20)
  2 - print one X (40 x 30 mm label)
  3 <mm> - advance paper (experimental A1)
  4 <mm> - retract paper (experimental A0)
  5 - query A3 printer status
  6 <HEX byte> - BE print mode (00..03)
  7 <HEX byte> - D0 paper type (00/01, flag 01, experimental)
  8 [HEX byte] - F4 alternative learning (default 00, experimental)
  9 <opcode> <flag> [HEX data] - arbitrary V5G packet
  10 [v1 v2 v3 v4] - calculate F0 using FunPrint sensor algorithm (no F0 TX)
  11 - query A8 firmware version (raw HEX and decoded version)
  0 - disconnect and exit

Diagnostic mode: paper-out statuses (01/09) are logged but do not block TX.
Other known faults and BLE flow control remain enforced.
F0 unexpected replies/timeouts are logged without closing the session.

No automatic F0, no retries, no automatic extra paper feed.
Measured for A1: 1 payload unit moves paper about 0.25 mm (4 units/mm).
Assume the same scale for A0 retract until independently measured.
Observed A1 motion saturates around 25 mm; exact firmware limit is unverified.
Requires: pip install bleak
Self-check without Bluetooth: python thermoprinter_label_test.py --self-test

F0 defaults and print-control packets are preserved from the working capture.
Menu 10 estimates F0 from the previously reverse-engineered FunPrint algorithm;
it is experimental and does not automatically transmit F0. Raster geometry assumes 203 dpi (~8 px/mm);
paper-motion A0/A1 units are NOT raster dots.
"""
import argparse
import asyncio
import math
import re
from datetime import datetime
from pathlib import Path
import time

# Parameters for the current 40 x 30 mm labels (width across the tape x feed length).
PRINT_WIDTH_PX = 384            # Printhead raster width: always 48 bytes per A2 row.
LABEL_WIDTH_PX = 320            # 40 mm across the paper at 203 dpi (approximately).
LABEL_LENGTH_PX = 240           # 30 mm along the paper at 203 dpi (approximately).
X_OFFSET_PX = 0                 # Paper is now mechanically aligned left.
LINE_WIDTH_PX = 2              # Diagonal line thickness (pixels).
MOTION_UNITS_PER_MM = 4         # Measured A1: ~0.25 mm / protocol unit (NOT printhead dots).
MAX_MOTION_MM = 25.0            # Measured A1 plateau at ~25 mm, likely firmware cap.
# The plateau above ~100 A1 units is a working hypothesis, not a proven hard limit.
# A0 retract is assumed to use the same 4 units/mm and ~25 mm limit, UNTESTED.
# WARNING: reversing too far can peel an adhesive label and jam the printer.

WRITE = '0000ae01-0000-1000-8000-00805f9b34fb'
NOTIFY = '0000ae02-0000-1000-8000-00805f9b34fb'
F0 = bytes.fromhex('5178f000030000832069ff')
FUNPRINT_SCAN_LIMIT = 50
FUNPRINT_SCAN_DELAY = 0.05
FUNPRINT_MIN_SD = 60
MX10_REFERENCE_VERSION = '1.0.11'


def crc8(data):
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 7) & 255 if crc & 128 else (crc << 1) & 255
    return crc


def packet(op, data, response=False):
    return (b'\x51\x78' + bytes((op, int(response))) +
            len(data).to_bytes(2, 'little') + data + bytes((crc8(data), 255)))


def decode_firmware_version(payload):
    """Decode ASCII dotted version in the observed V5G A8 payload.

    MX10/MX06: 3 metadata bytes, ASCII version, NUL terminator.
    Also accept a bare ASCII version; leave unknown formats undecoded.
    """
    for field in (payload, payload[3:]):
        try:
            version = field.rstrip(b'\x00').decode('ascii')
        except UnicodeDecodeError:
            continue
        if re.fullmatch(r'[0-9]+(?:\.[0-9]+){2,}', version):
            return version
    return None


def funprint_f0(values):
    """Four consecutive A3 sensor readings; floor mean, population SD about it."""
    if len(values) != 4 or any(type(v) is not int or not 0 <= v <= 65535
                               for v in values):
        raise ValueError('Expected four decimal uint16 sensor values (0..65535)')
    mean = sum(values) // 4
    sd = math.sqrt(sum((v - mean) ** 2 for v in values) / 4)
    data = mean.to_bytes(2, 'big') + b'\x20'
    return packet(0xF0, data), mean, sd


def motion_packet(op, distance_mm):
    """Build A1 forward / A0 backward motion packet for a requested distance.

    Experimental A1 measurements: the actual paper travel was approximately
    2 mm per 1 mm previously requested when using 203/25.4 dots/mm; therefore
    the two-byte little-endian payload corresponds to ~0.25 mm per unit.
    We now encode N = round(distance_mm * 4), NOT 203/25.4.

    A1 movement stopped increasing above about 25 mm (~100 payload units),
    possibly due to firmware clamping. This plateau needs no further reliance:
    we cap user input at 25 mm rather than relying on the printer to clamp it.
    A0 is provisionally assumed to use the SAME scale and cap; NOT measured.
    Long A0 reverse moves can detach labels inside the printer and cause jams.
    """
    if op not in (0xA0, 0xA1):
        raise ValueError('Motion opcode must be A0 or A1')
    if not math.isfinite(distance_mm) or not (0 < distance_mm <= MAX_MOTION_MM):
        raise ValueError(f'Distance must be > 0 and <= {MAX_MOTION_MM:g} mm')
    units = round(distance_mm * MOTION_UNITS_PER_MM)
    if not (1 <= units <= 65535):
        raise ValueError('Distance rounds to zero or exceeds 16-bit payload')
    return packet(op, units.to_bytes(2, 'little')), units


def parse_distance(value):
    """Allow comma or dot decimals, like `3 6,5` or `4 6.5`."""
    try:
        mm = float(value.strip().replace(',', '.'))
    except ValueError as exc:
        raise ValueError('Enter a distance in mm, e.g. 6 or 6.5') from exc
    # Include safety / rounding validation in the parser.
    motion_packet(0xA1, mm)
    return mm


def parse_hex_data(tokens, size=None):
    """HEX bytes, spaced or contiguous; reject incomplete/invalid data."""
    data = bytes.fromhex(' '.join(tokens))
    if size is not None and len(data) != size:
        raise ValueError(f'Expected exactly {size} HEX byte(s)')
    if len(data) > 65535:
        raise ValueError('Payload exceeds 16-bit length')
    return data


def experimental_frame(command, parts):
    """Build an explicit diagnostic packet; no implicit extra commands."""
    if command == '1':
        return packet(0xF0, parse_hex_data(parts, 3)) if parts else F0
    if command == '6':
        data = parse_hex_data(parts, 1)
        if data[0] > 3:
            raise ValueError('BE mode must be 00..03')
        return packet(0xBE, data)
    if command == '7':
        data = parse_hex_data(parts, 1)
        if data[0] not in (0, 1):
            raise ValueError('D0 paper type must be 00 or 01')
        # Preserve FunPrint's unusual flag 01 for MXW010.
        return packet(0xD0, data, response=1)
    if command == '8':
        return packet(0xF4, parse_hex_data(parts, 1) if parts else b'\0')
    if command == '9':
        if len(parts) < 2:
            raise ValueError('Expected 9 <opcode> <flag> [HEX data]')
        op = parse_hex_data(parts[:1], 1)[0]
        flag = parse_hex_data(parts[1:2], 1)[0]
        return packet(op, parse_hex_data(parts[2:]), response=flag)
    raise ValueError('Unknown experimental command')


def parse_menu_command(line):
    parts = line.strip().split()
    if not parts:
        return '', None
    if parts[0] in ('3', '4') and len(parts) == 2:
        return parts[0], parse_distance(parts[1])
    if parts[0] == '10':
        if len(parts) == 1:
            return '10', None
        if len(parts) != 5:
            raise ValueError('Expected 10 or 10 <v1> <v2> <v3> <v4> (decimal)')
        values = [int(value, 10) for value in parts[1:]]
        funprint_f0(values)  # Validate before performing any operation.
        return '10', values
    if parts[0] in ('1', '6', '7', '8', '9'):
        return parts[0], experimental_frame(parts[0], parts[1:])
    if len(parts) == 1 and parts[0] in ('0', '2', '3', '4', '5', '11'):
        return parts[0], None
    raise ValueError('Expected 0..11; see menu for arguments')


class Decoder:
    def __init__(self):
        self.buffer = bytearray()

    def feed(self, data):
        self.buffer.extend(data)
        frames = []
        while len(self.buffer) >= 8:
            if self.buffer[:2] != b'Qx':
                del self.buffer[0]
                continue
            size = int.from_bytes(self.buffer[4:6], 'little') + 8
            if size > 4096:
                del self.buffer[0]
                continue
            if len(self.buffer) < size:
                break
            frame = bytes(self.buffer[:size])
            if frame[-1] != 255 or crc8(frame[6:-2]) != frame[-2]:
                del self.buffer[0]
                continue
            del self.buffer[:size]
            frames.append(frame)
        return frames


def check_layout():
    if PRINT_WIDTH_PX <= 0 or PRINT_WIDTH_PX % 8:
        raise ValueError('PRINT_WIDTH_PX must be a positive multiple of 8')
    if not (2 <= LABEL_WIDTH_PX <= PRINT_WIDTH_PX):
        raise ValueError('LABEL_WIDTH_PX must be between 2 and PRINT_WIDTH_PX')
    if LABEL_LENGTH_PX < 2:
        raise ValueError('LABEL_LENGTH_PX must be at least 2')
    if not (0 <= X_OFFSET_PX <= PRINT_WIDTH_PX - LABEL_WIDTH_PX):
        raise ValueError('X_OFFSET_PX places the label outside the printhead')
    if not (1 <= LINE_WIDTH_PX <= LABEL_WIDTH_PX):
        raise ValueError('Invalid LINE_WIDTH_PX')


def make_cross_row(y):
    """One 384-dot A2 raster, packed LSB-first as in the successful test.

    The X reaches the four mathematical corners of LABEL_WIDTH_PX x
    LABEL_LENGTH_PX. Pixels are clipped to this label rectangle.
    """
    if not 0 <= y < LABEL_LENGTH_PX:
        raise ValueError('Row index outside label')
    row = bytearray(PRINT_WIDTH_PX // 8)
    # Intersections with the two label diagonals in label-local coordinates.
    left_to_right = round((LABEL_WIDTH_PX - 1) * y / (LABEL_LENGTH_PX - 1))
    right_to_left = LABEL_WIDTH_PX - 1 - left_to_right

    for center in (left_to_right, right_to_left):
        # At 2 px, put one pixel on either side of each diagonal location.
        for dx in range(-(LINE_WIDTH_PX // 2),
                        (LINE_WIDTH_PX + 1) // 2):
            x = center + dx
            if 0 <= x < LABEL_WIDTH_PX:
                absolute_x = X_OFFSET_PX + x
                row[absolute_x // 8] |= 1 << (absolute_x % 8)
    return bytes(row)


def print_packets(print_mode=0):
    check_layout()
    # Exact working captured FunPrint control recipe, except raster content/length.
    commands = [packet(0xF2, b'\x01\xc8'), packet(0xA3, b'\0'),
                packet(0xA4, b'\x34'),
                packet(0xA6, bytes.fromhex('aa551738445f5f5f44382c')),
                packet(0xAF, bytes.fromhex('983a')), packet(0xBE, bytes((print_mode,))),
                packet(0xBD, b'\x0a')]
    for y in range(LABEL_LENGTH_PX):
        commands.append(packet(0xA2, make_cross_row(y)))
    commands += [packet(0xBD, b'\x0a'),
                 packet(0xA6, bytes.fromhex('aa55170000000000000017')),
                 packet(0xA3, b'\0'), packet(0xA3, b'\0')]
    # Intentionally no fixed-distance A1 feed on label stock.
    return commands


async def choose_command():
    """Keep asyncio/BLE notifications running during console input."""
    print('\n' + '=' * 49)
    print('  1 [HEX 3 байта] - F0 (по умолчанию 00 83 20), например: 1 02 8A 20')
    print('  2 - Напечатать один крест X (40 x 30 мм)')
    print('  3 <мм> - Подать бумагу вперёд (A1), например: 3 6')
    print('  4 <мм> - Втянуть бумагу назад (A0), например: 4 6')
    print('  5 - Запросить состояние принтера (A3)')
    print('  6 <HEX> - BE: 00 изображение, 01 текст, 02 тату, 03 этикетка')
    print('  7 <HEX> - D0: 00 обычная бумага, 01 этикетки (эксперимент)')
    print('  8 [HEX] - F4: альтернативное обучение (по умолчанию 00)')
    print('  9 <код> <флаг> [HEX данные] - произвольная команда, например: 9 D2 01 00')
    print(' 10 - Вычислить F0 по FunPrint: до 50 шагов A1 по 1 мм + A3')
    print('      10 v1 v2 v3 v4 - расчёт вручную (4 десятичных показания, без движения)')
    print('      F0 автоматически НЕ отправляется; результат можно ввести в пункт 1')
    print(' 11 - Запросить версию прошивки (A8)')
    print('  0 - Отключиться и завершить скрипт')
    print('=' * 49)
    try:
        return (await asyncio.to_thread(input, 'Выбери команду [0..11]: ')).strip()
    except EOFError:
        return '0'


async def select_printer(log):
    """Discover BLE devices, prioritizing familiar printer names/services."""
    from bleak import BleakScanner

    while True:
        log('Scanning for BLE devices (8 seconds)...')
        advertisements = await BleakScanner.discover(timeout=8, return_adv=True)
        devices = []
        for device, adv in advertisements.values():
            name = adv.local_name or device.name or '(без имени)'
            upper_name = name.upper()
            likely = (
                upper_name.startswith(('MX', 'AZ-P2108X', 'KP-IM606', 'GV-MA211',
                                       'AC695X_PRINT', 'V5X', 'X1', 'X2'))
                or any(uuid.lower() == '0000ae30-0000-1000-8000-00805f9b34fb'
                       for uuid in adv.service_uuids)
            )
            devices.append((device, name, likely, adv.rssi))
        devices.sort(key=lambda item: (not item[2], -item[3], item[1].casefold()))
        if not devices:
            log('BLE-устройства не найдены. Проверь, что принтер включён.')
        else:
            log('Найденные BLE-устройства (* — возможный принтер, протокол не проверен):')
            for index, (device, name, likely, rssi) in enumerate(devices, 1):
                mark = '*' if likely else ' '
                log(f'{index:2d}. {mark} {name} | {device.address} | {rssi} dBm')
        while True:
            try:
                choice = (await asyncio.to_thread(
                    input, 'Номер устройства, r — повторить поиск, 0 — выход: '
                )).strip().lower()
            except EOFError:
                return None
            if choice == '0':
                return None
            if choice == 'r':
                break
            if choice.isascii() and choice.isdecimal():
                index = int(choice)
                if 1 <= index <= len(devices):
                    device, name, _, _ = devices[index - 1]
                    log(f'Selected: {name} | {device.address}')
                    return device
            print('Неверный номер устройства.')


async def experiment(args, log):
    from bleak import BleakClient
    target = args.address
    if target is None:
        target = await select_printer(log)
        if target is None:
            log('Поиск отменён.')
            return
    decoder = Decoder()
    f0_reply = asyncio.Queue()
    status_reply = asyncio.Queue(maxsize=1)
    version_reply = asyncio.Queue(maxsize=1)
    ready = asyncio.Event()
    ready.set()
    faults = []

    def notify(sender, data):
        log('RX ' + bytes(data).hex(' ').upper())
        for frame in decoder.feed(data):
            op, payload = frame[2], frame[6:-2]
            if op not in (0xA3, 0xAE, 0xF0) or frame[3] != 1:
                log(f'RX decoded: opcode={op:02X} flag={frame[3]:02X} '
                    f'payload={payload.hex(" ").upper() or "(empty)"}')
            if frame[3] != 1:
                continue
            if op == 0xF0:
                f0_reply.put_nowait(payload)
            elif op == 0xA8:
                if version_reply.full():
                    version_reply.get_nowait()
                version_reply.put_nowait(frame)
            elif op == 0xAE and payload == b'\x10':
                ready.clear()
            elif op == 0xAE and payload == b'\0':
                ready.set()
            elif op == 0xA3 and payload:
                if status_reply.full():
                    status_reply.get_nowait()
                status_reply.put_nowait(payload)
                log(f'A3 status payload: {payload.hex(" ").upper()}')
                if payload[0] in (1, 9):
                    log('WARNING: Paper out status; diagnostic mode permits TX.')
                elif payload[0] in (4, 8):
                    faults.append(f'Printer error/status: {payload.hex(" ")}')

    def check():
        if faults:
            raise RuntimeError(faults[0])

    log('Connecting to ' + (target if isinstance(target, str) else target.address))
    async with BleakClient(target, timeout=20) as client:
        await client.start_notify(NOTIFY, notify)
        await asyncio.sleep(1)

        async def send(frame, verbose=False):
            check()
            # Raster is large: omit per-row A2 TX hex dump entirely.
            # Print operation logs a compact single summary instead.
            if verbose or frame[2] != 0xA2:
                log('TX ' + frame.hex(' ').upper())
            for offset in range(0, len(frame), 20):
                await asyncio.wait_for(ready.wait(), 10)
                check()
                await asyncio.wait_for(
                    client.write_gatt_char(WRITE, frame[offset:offset+20], response=False), 10
                )
                await asyncio.sleep(0.01)

        async def position(label, frame=F0):
            log(label)
            while not f0_reply.empty():
                f0_reply.get_nowait()
            await send(frame)
            try:
                reply = await asyncio.wait_for(f0_reply.get(), 15)
            except asyncio.TimeoutError:
                log('WARNING: No F0 reply within 15 seconds. No retry; inspect paper position.')
                return False
            if reply != b'\x01':
                log('WARNING: Unexpected F0 reply: ' + reply.hex(' '))
                check()
                return False
            check()
            log('Captured F0 reply received (01); check physical paper position.')
            await asyncio.sleep(0.5)
            return True

        async def query_status():
            while not status_reply.empty():
                status_reply.get_nowait()
            await send(packet(0xA3, b'\0'))
            try:
                reply = await asyncio.wait_for(status_reply.get(), 5)
            except asyncio.TimeoutError:
                log('WARNING: No A3 reply within 5 seconds. No retry.')
                return
            log('A3 query result (first A3 notification after TX): ' + reply.hex(' ').upper())
            check()
            return reply

        async def query_version():
            while not version_reply.empty():
                version_reply.get_nowait()
            await send(packet(0xA8, b'\0'))
            try:
                frame = await asyncio.wait_for(version_reply.get(), 5)
            except asyncio.TimeoutError:
                log(f'WARNING: No A8 reply within 5 seconds. No retry. '
                    f'(Рабочий MX10: {MX10_REFERENCE_VERSION})')
                return
            check()
            payload = frame[6:-2]
            log('A8 raw frame: ' + frame.hex(' ').upper())
            log('A8 raw payload: ' + (payload.hex(' ').upper() or '(empty)'))
            version = decode_firmware_version(payload)
            if version is None:
                log(f'Версия прошивки: не удалось распознать формат ответа '
                    f'(Рабочий MX10: {MX10_REFERENCE_VERSION})')
            else:
                log(f'Версия прошивки: {version} (Рабочий MX10: {MX10_REFERENCE_VERSION})')

        def report_f0(values, frame, mean, sd):
            data = frame[6:-2].hex(' ').upper()
            log(f'FunPrint F0: readings={values}, mean={mean}, SD={sd:.2f}, '
                f'payload={data}')
            log('Calculated packet: ' + frame.hex(' ').upper())
            if sd >= FUNPRINT_MIN_SD:
                log('SD >= 60: FunPrint criterion met.')
            else:
                log('WARNING: SD < 60: FunPrint would continue scanning; candidate only.')
            log(f'To send this candidate manually, enter: 1 {data}')

        async def calculate_f0(values=None):
            if values is not None:
                frame, mean, sd = funprint_f0(values)
                report_f0(values, frame, mean, sd)
                return
            log('FunPrint-style scan: up to 50 A1 steps of 1 mm; '
                '50 ms delay before A3; no automatic F0. Ensure sufficient paper.')
            window = []
            for step in range(1, FUNPRINT_SCAN_LIMIT + 1):
                frame, _ = motion_packet(0xA1, 1)
                await send(frame)
                await asyncio.sleep(FUNPRINT_SCAN_DELAY)
                reply = await query_status()
                if reply is None or len(reply) < 3:
                    log('WARNING: Missing/short A3 sensor reply; scan stopped. '
                        'No further movement or F0 sent.')
                    return
                value = int.from_bytes(reply[1:3], 'big')
                window = (window + [value])[-4:]
                log(f'F0 scan step {step}/{FUNPRINT_SCAN_LIMIT}: '
                    f'sensor={value}, window={window}')
                if len(window) < 4:
                    continue
                candidate, mean, sd = funprint_f0(window)
                log(f'F0 scan mean={mean}, SD={sd:.2f}')
                if sd >= FUNPRINT_MIN_SD:
                    report_f0(window, candidate, mean, sd)
                    return
            log('WARNING: No window with SD >= 60 within 50 steps. '
                'No new F0 accepted or sent; inspect log and paper position.')

        log('Connected. Menu is ready; no automatic positioning or printing.')
        f0_count = 0
        print_count = 0
        feed_count = 0
        retract_count = 0
        status_count = 0
        version_count = 0
        experimental_count = 0
        print_mode = 0  # Last explicitly requested BE mode for menu print.
        while True:
            check()
            raw_command = await choose_command()
            try:
                command, distance_mm = parse_menu_command(raw_command)
                if command in ('3', '4') and distance_mm is None:
                    # Allow both `3 6` and `3` followed by a separate prompt.
                    distance_text = await asyncio.to_thread(
                        input, 'Расстояние, мм (например 6 или 6,5): '
                    )
                    distance_mm = parse_distance(distance_text)
            except (ValueError, EOFError) as error:
                print(f'Неверная команда: {error}')
                continue

            if command == '0':
                log('User requested disconnect. Closing BLE connection.')
                break
            if command == '1':
                f0_count += 1
                if await position(f'F0 #{f0_count}: Positioning on user request', distance_mm):
                    log('F0 finished. Inspect physical position; choose the next command.')
                else:
                    log('F0 success not confirmed. Inspect physical position; choose the next command.')
            elif command == '11':
                version_count += 1
                log(f'A8 #{version_count}: Query firmware version')
                await query_version()
            elif command == '10':
                experimental_count += 1
                await calculate_f0(distance_mm)
            elif command in ('6', '7', '8', '9'):
                frame = distance_mm  # Parser returns a complete frame for these commands.
                experimental_count += 1
                log(f'EXPERIMENT #{experimental_count}: opcode={frame[2]:02X} '
                    f'flag={frame[3]:02X} data={frame[6:-2].hex(" ").upper() or "(empty)"}')
                await send(frame, verbose=True)
                # Reuse an explicitly selected BE mode in later menu prints,
                # rather than silently overwriting the user's experiment with BE 00.
                if (frame[2] == 0xBE and frame[3] == 0
                        and len(frame[6:-2]) == 1 and frame[6] <= 3):
                    print_mode = frame[6]
                    log(f'Next menu print will use BE {print_mode:02X} (not confirmed by device).')
                log('Packet sent; no completion ACK assumed. Observe RX and physical behaviour.')
            elif command == '5':
                status_count += 1
                log(f'A3 #{status_count}: Query printer status')
                await query_status()
            elif command == '2':
                print_count += 1
                log(f'PRINT #{print_count}: Sending ONE X, '
                    f'{LABEL_WIDTH_PX} x {LABEL_LENGTH_PX} dots, '
                    f'offset {X_OFFSET_PX} in {PRINT_WIDTH_PX}-dot raster.')
                log(f'TX A2: {LABEL_LENGTH_PX} raster rows '
                    f'({PRINT_WIDTH_PX // 8} data bytes each); hex omitted from log.')
                for frame in print_packets(print_mode):
                    await send(frame)
                log(f'Settling for {args.settle:g} seconds; this is NOT a print-completion ACK.')
                await asyncio.sleep(args.settle)
                check()
                log('Raster sent. Inspect the label; choose the next command.')
            elif command in ('3', '4'):
                # No automatic positioning before/after motion.
                op = 0xA1 if command == '3' else 0xA0
                frame, units = motion_packet(op, distance_mm)
                if op == 0xA1:
                    feed_count += 1
                    number = feed_count
                    direction = 'FEED (forward)'
                else:
                    retract_count += 1
                    number = retract_count
                    direction = 'RETRACT (backward)'
                scale_note = ('A1 scale estimated from measurements' if op == 0xA1
                              else 'A0 scale assumed equal to A1; unverified')
                log(f'{direction} #{number}: requested {distance_mm:g} mm; '
                    f'payload {units} units (4 units/mm). '
                    f'{scale_note}; probable ~25 mm maximum per command.')
                await send(frame)
                log('Motion command sent (not a completion ACK). '
                    'Measure actual movement before choosing the next command.')
            else:
                print('Неизвестная команда. Введи 0..11 согласно меню.')
        log(f'Session finished: {f0_count} F0, {print_count} print, '
            f'{feed_count} A1 feed, {retract_count} A0 retract, '
            f'{status_count} A3 query, {version_count} A8 query, '
            f'{experimental_count} experimental operation(s).')


def is_black(row, x):
    return bool(row[x // 8] & (1 << (x % 8)))


def self_test():
    assert packet(0xF0, bytes.fromhex('008320')) == F0
    assert parse_menu_command('11') == ('11', None)
    assert packet(0xA8, b'\0') == bytes.fromhex('5178a80001000000ff')
    version_frame = bytes.fromhex('5178a8010a00510000312e302e313100a9ff')
    assert Decoder().feed(version_frame) == [version_frame]
    assert decode_firmware_version(version_frame[6:-2]) == MX10_REFERENCE_VERSION
    assert decode_firmware_version(b'\x51\0\0' + b'2.3.4\0') == '2.3.4'
    assert decode_firmware_version(b'1.9.3.1.2\0') == '1.9.3.1.2'
    assert decode_firmware_version(b'') is None
    assert decode_firmware_version(b'\x51\0\0\xff') is None
    assert decode_firmware_version(b'\x51\0\0abc\0') is None
    try:
        parse_menu_command('11 00')
    except ValueError:
        pass
    else:
        raise AssertionError('Unexpected A8 arguments accepted')
    candidate, mean, sd = funprint_f0([620, 613, 558, 810])
    assert candidate == packet(0xF0, bytes.fromhex('028a20'))
    assert mean == 650 and 95 < sd < 96
    assert funprint_f0([100, 100, 220, 220])[2] == 60
    assert funprint_f0([131, 131, 131, 132])[1] == 131
    assert funprint_f0([409] * 4)[0] == packet(0xF0, bytes.fromhex('019920'))
    assert parse_menu_command('10') == ('10', None)
    assert parse_menu_command('10 620 613 558 810') == ('10', [620, 613, 558, 810])
    for invalid in ('10 1 2 3', '10 -1 2 3 4', '10 65536 2 3 4', '10 x 2 3 4'):
        try:
            parse_menu_command(invalid)
        except ValueError:
            pass
        else:
            raise AssertionError('Invalid F0 calculator input accepted: ' + invalid)
    assert motion_packet(0xA1, 6)[0] == packet(0xA1, bytes.fromhex('1800'))
    assert motion_packet(0xA0, 6)[0] == packet(0xA0, bytes.fromhex('1800'))
    assert motion_packet(0xA1, 6)[1] == 24
    assert motion_packet(0xA1, 1)[1] == 4
    assert motion_packet(0xA0, 1)[1] == 4
    assert motion_packet(0xA1, 25)[1] == 100
    assert motion_packet(0xA0, 25)[1] == 100
    assert parse_menu_command('3 6,5') == ('3', 6.5)
    assert parse_menu_command('4') == ('4', None)
    assert parse_menu_command('5') == ('5', None)
    assert parse_menu_command('1') == ('1', F0)
    assert parse_menu_command('1 02 8A 20') == ('1', packet(0xF0, bytes.fromhex('028a20')))
    assert parse_menu_command('1 028A20') == parse_menu_command('1 02 8A 20')
    assert parse_menu_command('6 03') == ('6', bytes.fromhex('5178be0001000309ff'))
    assert parse_menu_command('7 00') == ('7', bytes.fromhex('5178d00101000000ff'))
    assert parse_menu_command('7 01') == ('7', bytes.fromhex('5178d00101000107ff'))
    assert parse_menu_command('8') == ('8', bytes.fromhex('5178f40001000000ff'))
    assert parse_menu_command('8 12') == ('8', packet(0xF4, b'\x12'))
    assert parse_menu_command('9 D2 01 00') == ('9', bytes.fromhex('5178d20101000000ff'))
    assert parse_menu_command('9 A3 00') == ('9', packet(0xA3, b''))
    assert parse_menu_command('9 A3 7F 00')[1][3] == 0x7F
    for invalid_command in ('1 00', '1 00832000', '6', '6 04', '7 02', '8 0001',
                            '9 A3', '9 A3 0001 00', '9 XX 00', '9 A3 00 F'):
        try:
            parse_menu_command(invalid_command)
        except ValueError:
            pass
        else:
            raise AssertionError('Invalid menu input accepted: ' + invalid_command)
    assert [f for f in print_packets(3) if f[2] == 0xBE] == [
        bytes.fromhex('5178be0001000309ff')]
    assert packet(0xA3, b'\0') == bytes.fromhex('5178a30001000000ff')
    status = bytes.fromhex('5178a301030001039895ff')
    assert Decoder().feed(status) == [status]
    assert parse_menu_command('3 25') == ('3', 25.0)
    for invalid in (0, -1, 0.01, float('nan'), float('inf'), MAX_MOTION_MM + 0.1):
        try:
            motion_packet(0xA1, invalid)
        except ValueError:
            pass
        else:
            raise AssertionError('Unsafe motion distance was accepted')
    check_layout()
    frames = print_packets()
    raster_frames = [frame for frame in frames if frame[2] == 0xA2]
    assert len(raster_frames) == LABEL_LENGTH_PX
    assert all(len(frame[6:-2]) == PRINT_WIDTH_PX // 8 for frame in raster_frames)
    assert not any(frame[2] == 0xA1 for frame in frames)
    # Both diagonals must end at all four calculated label corners.
    start, end = make_cross_row(0), make_cross_row(LABEL_LENGTH_PX - 1)
    for row in (start, end):
        assert is_black(row, X_OFFSET_PX)
        assert is_black(row, X_OFFSET_PX + LABEL_WIDTH_PX - 1)
    # No mark can escape the label width, regardless of row.
    for y in range(LABEL_LENGTH_PX):
        row = make_cross_row(y)
        assert all(not is_black(row, x) for x in range(X_OFFSET_PX))
        assert all(not is_black(row, x) for x in range(X_OFFSET_PX + LABEL_WIDTH_PX, PRINT_WIDTH_PX))
    # Check that the central crossing is present in the mid-height rows.
    mid = make_cross_row(LABEL_LENGTH_PX // 2)
    assert any(is_black(mid, x) for x in range(X_OFFSET_PX + LABEL_WIDTH_PX // 2 - 4,
                                                X_OFFSET_PX + LABEL_WIDTH_PX // 2 + 4))
    decoder = Decoder()
    recovered = []
    stream = b''.join(frames)
    for start_idx in range(0, len(stream), 13):
        recovered += decoder.feed(stream[start_idx:start_idx+13])
    assert recovered == frames and not decoder.buffer
    ack = bytes.fromhex('5178f00101000107ff')
    assert Decoder().feed(ack) == [ack]
    assert Decoder().feed(ack[:-2] + b'\x00\xff') == []
    print(f'PASS: captured F0, CRC, {LABEL_LENGTH_PX} rows, LSB-first X in '
          f'{LABEL_WIDTH_PX} x {LABEL_LENGTH_PX}, all 4 corners, no automatic A1; '
          'A1=24 units at 6 mm (measured scale); A0 assumed same; max 25 mm; '
          'FunPrint F0 calculator; A8 firmware decoder.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--address', help='BLE MAC/address; omit to scan and select a device')
    parser.add_argument('--settle', type=float, default=3,
                        help='2..15 seconds after sending the raster; not a completion ACK')
    parser.add_argument('--self-test', action='store_true')
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0
    if not 2 <= args.settle <= 15:
        parser.error('--settle must be between 2 and 15')
    check_layout()
    path = Path.cwd() / ('thermoprinter-label-test-' + datetime.now().strftime('%Y%m%d-%H%M%S-%f') + '.log')
    started = time.monotonic()
    with path.open('x', encoding='utf-8') as output:
        def log(message):
            line = f'{time.monotonic()-started:8.3f}s {message}'
            print(line, flush=True)
            output.write(line + '\n')
            output.flush()
        log('Log: ' + str(path))
        log('Experimental captured V5G recipe; interactive commands 1=F0 2=X 3=A1(mm) 4=A0(mm) 5=A3 6=BE 7=D0 8=F4 9=manual 10=FunPrint F0 calculator 11=A8 version 0=exit; paper-out TX allowed; no retries; print A2 TX hex omitted.')
        try:
            asyncio.run(experiment(args, log))
            return 0
        except KeyboardInterrupt:
            log('Interrupted. Disconnecting is not a motor-stop command. Switch printer off if needed.')
            return 130
        except Exception as error:
            log(f'ERROR: {type(error).__name__}: {error}')
            log('No retry. Some data may already have reached the printer; inspect before another run.')
            return 1


if __name__ == '__main__':
    raise SystemExit(main())
