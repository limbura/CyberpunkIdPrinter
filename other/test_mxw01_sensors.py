"""MXW01 V5X: position-dependent A1 status research, without printing.

Run in the existing printer venv:
    python other/test_mxw01_sensors.py
    python other/test_mxw01_sensors.py --address 48:0F:57:40:E4:5C
    python other/test_mxw01_sensors.py --self-test

Positions are commanded displacements, NOT measured motor/encoder positions.
No automatic calibration, printing, pairing or motion retries.
Keep the printer in sight; Ctrl+C/disconnection is NOT a motor-stop command.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
from datetime import datetime
import logging
from pathlib import Path
import time

# Reuse the working capture-based protocol helpers from the neighboring script.
from test_mxw01_bleak_v2 import (
    ADDRESS, CTRL, NOTIFY, INIT, SERIAL, FIRMWARE, STATUS, packet, payload,
)

LOG = logging.getLogger("mxw01_sensors")
MAX_FORWARD = 10
MAX_REVERSE = 10
MAX_SCAN = 128
FIELDS = [
    "timestamp", "origin", "run", "point", "commanded_position_mm",
    "step_mm", "sample", "note", "response_ms", "flags", "payload_length",
    "task_state", "battery_pct", "temperature_c", "error_group", "error_code",
    "candidate_u16_le_p8_p9",
    *[f"p{i}" for i in range(10)],
    "payload_hex", "trailing_hex", "raw_hex",
]


def parse_status(frame):
    if frame[:3] != bytes.fromhex("22 21 A1"):
        raise ValueError("Not an A1 V5X frame")
    p = payload(frame)
    if p is None or len(p) < 8:
        raise ValueError("Short or invalid A1 payload")
    result = {
        "flags": frame[3], "payload_length": len(p),
        "task_state": p[0], "battery_pct": p[3], "temperature_c": p[4],
        "error_group": p[6], "error_code": p[7],
        "candidate_u16_le_p8_p9": int.from_bytes(p[8:10], "little") if len(p) >= 10 else None,
        "payload_hex": p.hex(" ").upper(),
        "trailing_hex": frame[6 + len(p):].hex(" ").upper(),
        "raw_hex": frame.hex(" ").upper(),
    }
    result.update({f"p{i}": p[i] if i < len(p) else None for i in range(10)})
    return result


def move_packet(mm):
    if type(mm) is not int or mm == 0 or not -MAX_REVERSE <= mm <= MAX_FORWARD:
        raise ValueError("Motion must be a nonzero integer, at most 10 mm")
    return packet(0xA3 if mm > 0 else 0xA4, abs(mm).to_bytes(2, "little"))


def scan_steps(distance, step):
    if not 1 <= distance <= MAX_SCAN or not 1 <= step <= 5:
        raise ValueError("Scan: 1..128 mm, step: 1..5 mm")
    return [step] * (distance // step) + ([distance % step] if distance % step else [])


async def ask(prompt):
    return (await asyncio.to_thread(input, prompt)).strip()


async def integer(prompt, default, low, high):
    while True:
        try:
            value = int((await ask(prompt)) or default)
            if low <= value <= high:
                return value
        except ValueError:
            pass
        print(f"Введите целое число от {low} до {high}.")


class SensorLab:
    def __init__(self, client, ctrl, output, samples, settle):
        self.client, self.ctrl = client, ctrl
        self.output = output
        self.csv = csv.DictWriter(output, fieldnames=FIELDS, delimiter=";")
        self.csv.writeheader()
        output.flush()
        self.samples, self.settle = samples, settle
        self.events = asyncio.Queue()
        self.position = 0
        self.origin = 1
        self.run = 0

    def notification(self, characteristic, data):
        frame = bytes(data)
        LOG.info("RX %s: %s", characteristic.uuid, frame.hex(" ").upper())
        self.events.put_nowait((time.monotonic(), frame))

    async def send(self, data):
        LOG.info("TX AE01: %s", data.hex(" ").upper())
        await asyncio.wait_for(self.client.write_gatt_char(self.ctrl, data, response=False), 5)

    async def query(self, data, opcode, timeout=5):
        # Drop old notifications from the response queue, not from the raw log.
        while not self.events.empty():
            self.events.get_nowait()
        started = time.monotonic()
        await self.send(data)
        prefix = bytes((0x22, 0x21, opcode))
        while True:
            remaining = started + timeout - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Нет ответа {opcode:02X}")
            try:
                received, frame = await asyncio.wait_for(self.events.get(), remaining)
            except asyncio.TimeoutError:
                raise TimeoutError(f"Нет ответа {opcode:02X}") from None
            if received >= started and frame.startswith(prefix) and payload(frame) is not None:
                return frame, (received - started) * 1000

    async def initialize(self):
        await self.send(INIT)
        await asyncio.sleep(.015)
        try:
            frame, _ = await self.query(SERIAL, 0xA7, 3)
            LOG.info("A7: %s", payload(frame).hex(" "))
        except TimeoutError:
            LOG.warning("A7 не ответил; проверяем B1")
        await asyncio.sleep(.05)
        frame, _ = await self.query(FIRMWARE, 0xB1)
        if not payload(frame):
            raise RuntimeError("Пустой ответ B1; движение запрещено")
        LOG.info("Прошивка V5X: %s", payload(frame).decode("ascii", errors="replace"))

    async def measure(self, point, step, note, count=None):
        safe = True
        for index in range(1, (self.samples if count is None else count) + 1):
            frame, elapsed = await self.query(STATUS, 0xA1)
            row = parse_status(frame)
            self.csv.writerow({
                **row, "timestamp": datetime.now().isoformat(timespec="milliseconds"),
                "origin": self.origin, "run": self.run, "point": point,
                "commanded_position_mm": self.position, "step_mm": step,
                "sample": index, "note": note, "response_ms": round(elapsed, 2),
            })
            self.output.flush()
            LOG.info("origin=%d run=%d point=%d pos=%+d mm sample=%d "
                     "p=%s candidate=%s state=%d error=%d/%d",
                     self.origin, self.run, point, self.position, index,
                     row["payload_hex"], row["candidate_u16_le_p8_p9"],
                     row["task_state"], row["error_group"], row["error_code"])
            safe &= (row["task_state"] == 0 and
                     (row["error_group"], row["error_code"]) == (0, 0))
            await asyncio.sleep(.12)
        return safe

    async def move(self, mm):
        frame = move_packet(mm)
        # No retry: if a motion reply is lost, actual position is uncertain.
        ack, _ = await self.query(frame, frame[2])
        if payload(ack) != b"\x00":
            raise RuntimeError(f"Неожиданный ответ движения: {ack.hex(' ')}")
        self.position += mm
        LOG.info("Запрошено движение %+d мм; координата %+d мм; ждём %.2f с",
                 mm, self.position, self.settle)
        # ACK is not assumed to be a motor-completion notification.
        await asyncio.sleep(self.settle)

    async def sweep(self, steps, note):
        if not await self.measure(0, 0, note):
            LOG.warning("Исходное состояние не нормальное; проход отменён.")
            return
        for point, mm in enumerate(steps, 1):
            await self.move(mm)
            if not await self.measure(point, mm, note):
                LOG.warning("Ненулевой статус/ошибка A1; проход остановлен. Проверь ленту.")
                return
        LOG.info("Проход завершён: %d шагов, %d мм запрошенного движения.", len(steps), sum(steps))

    async def menu(self):
        while True:
            print(f"\nКоордината: {self.position:+d} мм (расчётная), начало отсчёта #{self.origin}")
            print("1 — Только измерить A1 (без движения)\n"
                  "2 — Подать вперёд и измерить A1\n"
                  "3 — Втянуть назад и измерить A1\n"
                  "4 — Автоматический проход вперёд с измерениями\n"
                  "5 — Новый ноль координаты после ручной установки бумаги\n"
                  "0 — Выход")
            choice = await ask("Команда: ")
            if choice == "0":
                return
            if choice == "5":
                self.origin += 1
                self.position = 0
                LOG.info("Новое начало отсчёта #%d (без движения)", self.origin)
                continue
            if choice not in ("1", "2", "3", "4"):
                continue
            self.run += 1
            if choice == "1":
                note = await ask("Что находится у датчика/крышки (комментарий): ")
                await self.measure(0, 0, note)
            elif choice in ("2", "3"):
                limit = MAX_FORWARD if choice == "2" else MAX_REVERSE
                mm = await integer(f"Расстояние, 1..{limit} мм [1]: ", 1, 1, limit)
                if choice == "3":
                    mm = -mm
                    print("Следи, чтобы этикетка не отклеилась и не замялась при втягивании.")
                note = await ask("Комментарий к перемещению: ")
                if not await self.measure(0, 0, note, count=1):
                    LOG.warning("Ненулевой статус/ошибка A1; движение отменено.")
                    continue
                await self.move(mm)
                await self.measure(1, mm, note)
            else:
                distance = await integer("Общая длина прохода, мм [96]: ", 96, 1, MAX_SCAN)
                step = await integer("Шаг, мм [1]: ", 1, 1, 5)
                steps = scan_steps(distance, step)
                note = await ask("Описание ленты и исходной позиции: ")
                print(f"Будет {len(steps)} перемещений, {distance} мм вперёд. "
                      "Убедись, что бумаги достаточно и она свободно движется.")
                if (await ask("Начать? y — да: ")).lower() == "y":
                    await self.sweep(steps, note)


async def run(args, output):
    from bleak import BleakClient, BleakScanner
    LOG.info("Поиск MXW01: %s", args.address)
    device = await BleakScanner.find_device_by_address(args.address, timeout=15)
    if device is None:
        raise RuntimeError("Принтер не найден; отключи FunPrint и проверь питание")
    async with BleakClient(device, timeout=20, pair=False) as client:
        ctrl = client.services.get_characteristic(CTRL)
        notify = client.services.get_characteristic(NOTIFY)
        if not ctrl or not notify or "write-without-response" not in ctrl.properties:
            raise RuntimeError("Не найдены ожидаемые AE01/AE02")
        lab = SensorLab(client, ctrl, output, args.samples, args.settle)
        await client.start_notify(notify, lab.notification)
        try:
            await lab.initialize()
            await lab.menu()
        finally:
            if client.is_connected:
                await client.stop_notify(notify)


def self_test():
    closed = parse_status(bytes.fromhex("22 21 A1 03 0A 00 00 00 00 64 19 00 00 00 B4 00 00"))
    opened = parse_status(bytes.fromhex("22 21 A1 03 0A 00 00 00 00 64 19 00 01 01 2A 0C 00"))
    assert closed["candidate_u16_le_p8_p9"] == 180
    assert opened["candidate_u16_le_p8_p9"] == 3114
    assert closed["battery_pct"] == 100 and closed["temperature_c"] == 25
    assert opened["error_group"] == opened["error_code"] == 1
    assert closed["trailing_hex"] == "00" and closed["p9"] == 0
    assert move_packet(5).hex() == "2221a3000200050041ff"
    assert move_packet(-5).hex() == "2221a4000200050041ff"
    assert scan_steps(7, 3) == [3, 3, 1]
    assert len(scan_steps(96, 1)) == 96
    for invalid in (0, 11, -11, 1.5):
        try:
            move_packet(invalid)
        except ValueError:
            pass
        else:
            raise AssertionError("Unsafe motion accepted")
    print("PASS: known A1 frames, raw sensor candidate, motion packets, bounds and scan steps")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--address", default=ADDRESS)
    parser.add_argument("--samples", type=int, default=3, help="A1 samples at each position (1..10)")
    parser.add_argument("--settle", type=float, default=.8, help="Seconds after each motion ACK (0.2..5)")
    parser.add_argument("--log-dir", type=Path, default=Path.cwd())
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0
    if not 1 <= args.samples <= 10 or not .2 <= args.settle <= 5:
        parser.error("--samples must be 1..10; --settle must be 0.2..5")
    args.log_dir.mkdir(parents=True, exist_ok=True)
    stem = args.log_dir / f"mxw01_sensors_{datetime.now():%Y%m%d_%H%M%S_%f}"
    log_path, csv_path = stem.with_suffix(".log"), stem.with_suffix(".csv")
    logging.basicConfig(
        level=logging.INFO,
        handlers=[logging.FileHandler(log_path, encoding="utf-8"), logging.StreamHandler()],
        format="%(asctime)s.%(msecs)03d %(levelname)s %(message)s", datefmt="%H:%M:%S",
    )
    LOG.info("LOG: %s; CSV: %s", log_path.resolve(), csv_path.resolve())
    try:
        with csv_path.open("x", encoding="utf-8-sig", newline="") as output:
            asyncio.run(run(args, output))
    except (KeyboardInterrupt, EOFError):
        LOG.warning("Остановлено пользователем. Отключение BLE не останавливает двигатель.")
        return 130
    except Exception:
        LOG.exception("Тест остановлен; повторов движения нет. Проверь положение бумаги.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
