#!/usr/bin/env python3
"""Проверка штатного режима TAG (V5X) на MXW01 через CyberpunkIdPrinter.

Запуск из окружения CyberpunkIdPrinter с установленным .[printer].
Не вызывает LabelPrinter, calibrate, feed, retract. Не меняет библиотеку.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
from pathlib import Path
import sys
import time
from dataclasses import replace
from unittest.mock import patch
from datetime import datetime

LOG = logging.getLogger("mxw01_test")


def arguments():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--timini-path", type=Path, help="Путь к закреплённому TiMini-Print")
    p.add_argument("--address", help="BLE-адрес MXW01 (без него — поиск и выбор)")
    p.add_argument("--copies", type=int, choices=range(1, 11), default=3,
                   metavar="1..10", help="Число этикеток (по умолчанию 3)")
    p.add_argument("--pair", action="store_true", help="Выполнить системное BLE-сопряжение (по умолчанию отключено)")
    p.add_argument("--batch", action="store_true", help="Одна серия одинаковых копий вместо отдельных заданий")
    p.add_argument("--plain", action="store_true", help="Контрольный тест: обычный режим вместо TAG")
    p.add_argument("--width-mm", type=float, default=40)
    p.add_argument("--height-mm", type=float, default=30)
    p.add_argument("--roll-width-mm", type=float, default=57)
    p.add_argument("--offset-x-mm", type=float, default=0)
    p.add_argument("--blackening", type=int, choices=range(1, 6), default=3)
    p.add_argument("--scan-timeout", type=float, default=15)
    p.add_argument("--timeout", type=float, default=20)
    p.add_argument("--log-dir", type=Path, default=Path.cwd())
    args = p.parse_args()
    for key in ("width_mm", "height_mm", "roll_width_mm", "scan_timeout", "timeout"):
        v = getattr(args, key)
        if not math.isfinite(v) or v <= 0:
            p.error(f"{key}: требуется положительное конечное число")
    if not math.isfinite(args.offset_x_mm):
        p.error("offset-x-mm: требуется конечное число")
    if args.width_mm > min(48, args.roll_width_mm) or args.height_mm > 100:
        p.error("Для этого теста ширина <= 48 мм и ширины ленты, высота <= 100 мм")
    return args


def setup_logging(folder):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"mxw01_labels_{datetime.now():%Y%m%d_%H%M%S_%f}.log"
    fmt = logging.Formatter("%(asctime)s.%(msecs)03d %(levelname)-8s %(name)s: %(message)s", "%H:%M:%S")
    file = logging.FileHandler(path, encoding="utf-8")
    file.setLevel(logging.DEBUG)
    file.setFormatter(fmt)
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.INFO)
    console.setFormatter(fmt)
    logging.basicConfig(level=logging.DEBUG, handlers=[file, console], force=True)
    LOG.info("Лог: %s", path.resolve())
    return path


def ask(prompt):
    try:
        return input(prompt).strip()
    except EOFError:
        return "q"


def record_observation(prompt):
    observation = ask(prompt + "\n(Enter — пропустить, q — завершить): ")
    LOG.info("Наблюдение оператора: %s", observation or "не записано")
    return observation.casefold() != "q"


def connection_plan_without_pairing(original, device):
    plan = original(device)
    if device.profile_key != "v5x" or device.name.strip().upper() != "MXW01":
        return plan
    LOG.info("MXW01: pairing_hint=%s -> False (прямое BLE-подключение)", plan.pairing_hint)
    return replace(plan, pairing_hint=False, attempts=tuple(
        replace(attempt, pairing_hint=False) for attempt in plan.attempts))


async def run(args):
    # Импорт после разбора аргументов: --help работает и без зависимостей.
    from cyberwall_id_printer import MediaConfig, PaperType, Printer, TiMiniBackend
    from cyberwall_id_printer.backends.timini import load_timini

    path = args.timini_path or os.environ.get("CYBERWALL_TIMINI_PATH")
    if not path:
        candidates = [Path.cwd() / "../TiMini-Print", Path(__file__).resolve().parent / "../TiMini-Print"]
        path = next((p.resolve() for p in candidates if (p / "timiniprint/__init__.py").is_file()), None)
    root = load_timini(path)
    LOG.info("TiMini-Print: %s", root)
    from timiniprint.reporting import Reporter, ReportSink

    class LogSink(ReportSink):
        def emit(self, message):
            level = {"debug": logging.DEBUG, "warning": logging.WARNING,
                     "error": logging.ERROR}.get(message.level, logging.INFO)
            LOG.log(level, "TiMini [%s] %s%s", message.level,
                    message.detail or message.short,
                    f" | {message.context}" if message.context else "")

    class TestBackend(TiMiniBackend):
        def _connection_options(self, device):
            # Не инициализировать неподходящий принтер даже при ошибочном адресе.
            if device.profile_key != "v5x" or device.protocol_family.value != "v5x":
                raise ValueError(f"Ожидался V5X, найден {device.profile_key}")
            if device.name.strip().upper() != "MXW01":
                raise ValueError(f"Ожидался MXW01, найден {device.name!r}")
            return {"reporter": Reporter([LogSink()])}

        def snapshot(self):
            # Диагностика закреплённой версии; никаких запросов к принтеру.
            if self._connected is None:
                return
            controller = self._connected._prepared.runtime_controller
            if controller is not None:
                LOG.info("V5X snapshot: %s", controller.debug_snapshot())

    backend = TestBackend(path=root, blackening=args.blackening, timeout=args.timeout,
                          connect_attempts=1, scan_timeout=args.scan_timeout)
    LOG.info("Поиск принтеров (%.0f с)...", args.scan_timeout)
    devices = await backend.scan()
    for device in devices:
        LOG.info("BLE: %s | %s | %s", device['name'], device['address'], device['profile'])
    matches = [d for d in devices if d['name'].strip().upper() == 'MXW01' and d['profile'] == 'v5x']
    if args.address:
        matches = [d for d in matches if d['address'].casefold() == args.address.casefold()]
    if not matches:
        raise RuntimeError("MXW01 (v5x) не найден. Включи принтер, отключи другие приложения и проверь адрес.")
    if len(matches) == 1:
        selected = matches[0]
    else:
        for i, d in enumerate(matches, 1):
            print(f"{i}. {d['name']} — {d['address']}")
        choice = ask("Номер принтера (q — выход): ")
        if choice.casefold() == 'q':
            return
        if not choice.isdecimal() or not 1 <= int(choice) <= len(matches):
            raise ValueError("Неверный номер принтера")
        selected = matches[int(choice)-1]

    media = MediaConfig(paper_type=PaperType.CONTINUOUS if args.plain else PaperType.LABELS,
                        width_mm=args.width_mm, height_mm=args.height_mm,
                        roll_width_mm=args.roll_width_mm, offset_x_mm=args.offset_x_mm, dpi=203.2)
    mode = "PLAIN (0x00)" if args.plain else "TAG (0x01)"
    LOG.info("Принтер: %s; режим: %s; носитель: %s; копий: %d; batch=%s",
             selected, mode, media, args.copies, args.batch)
    print("\nВставь рулон отдельных этикеток, закрой крышку и убери выступающие снятые наклейки.")
    print("Запомни исходное положение края ленты. Не двигай ленту между заданиями.")
    if ask("Enter — подключиться и начать тест, q — отмена: ").casefold() == 'q':
        return

    async with Printer(backend, media=media) as printer:
        if args.pair:
            LOG.info("Системное сопряжение: штатная политика TiMini (--pair).")
            caps = await printer.connect(selected['address'])
        else:
            # connector_with_timeout импортирует эту функцию при подключении.
            # Временно меняем только pairing_hint для MXW01, не файлы библиотеки.
            from timiniprint import devices as timini_devices
            original_plan = timini_devices.bluetooth_connection_plan
            with patch.object(timini_devices, "bluetooth_connection_plan",
                              lambda device: connection_plan_without_pairing(original_plan, device)):
                caps = await printer.connect(selected['address'])
        LOG.info("Подключено: %s", caps)
        if caps.profile != "v5x" or not caps.hardware_labels or caps.head_width_px != 384:
            raise RuntimeError("Неожиданные возможности принтера: тест остановлен до печати")
        backend.snapshot()
        jobs = 1 if args.batch else args.copies
        for index in range(1, jobs + 1):
            copies = args.copies if args.batch else 1
            account_id = f"{index:09d}"
            name = "ТЕСТ ПЕЧАТИ"
            LOG.info("Задание %d/%d: ID=%s, copies=%d, mode=%s", index, jobs, account_id, copies, mode)
            started = time.monotonic()
            result = await printer.print_id(account_id, name, copies=copies)
            LOG.info("Результат за %.2f с: %s", time.monotonic()-started, result)
            backend.snapshot()
            if not record_observation("Проверь: попал ли рисунок в наклейку, есть ли лишняя подача/втягивание, "
                                      "где остановился край? Запиши наблюдение"):
                LOG.info("Оператор завершил тест.")
                return
            # Не посылаем никаких команд движения или опроса между заданиями.
            # Следующее задание только после осмотра предыдущего.
        LOG.info("Все задания отправлены. Физический результат определяется осмотром, не статусом sent.")
    LOG.info("Соединение закрыто.")


def main():
    args = arguments()
    setup_logging(args.log_dir)
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        LOG.warning("Тест прерван. Перед повтором осмотри бумагу.")
        return 130
    except Exception:
        LOG.exception("Тест остановлен. Задание автоматически НЕ повторяется. Проверь бумагу.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
