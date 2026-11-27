#!/usr/bin/env python3
"""MXW01: исследование V5X напрямую через Bleak, без TiMini-Print.
Растр QR 384x211 извлечён из перехвата FunPrint и встроен в скрипт.
Версия 2: ручной редактор одиночных пакетов AE01 (пункт 10).
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import logging
import time
import zlib
from datetime import datetime
from pathlib import Path

LOG = logging.getLogger('mxw01')
ADDRESS = '48:0F:57:40:E4:5C'
CTRL = '0000ae01-0000-1000-8000-00805f9b34fb'
NOTIFY = '0000ae02-0000-1000-8000-00805f9b34fb'
BULK = '0000ae03-0000-1000-8000-00805f9b34fb'
INIT = bytes.fromhex('51 78 A8 00 01 00 00 00 FF')
SERIAL = bytes.fromhex('22 21 A7 00 00 00 00 00')
FIRMWARE = bytes.fromhex('22 21 B1 00 01 00 00 00 FF')
STATUS = bytes.fromhex('22 21 A1 00 01 00 00 00 FF')
CAL_B2 = bytes.fromhex('22 21 B2 00 01 00 00 00 00')
CAL_A3 = bytes.fromhex('22 21 A3 00 02 00 00 00 00 00')
FINAL = bytes.fromhex('22 21 AD 00 01 00 00 00 00')
RASTER_HEIGHT = 211
RASTER_Z = 'eJztmTGK20AUhp+ZkFWhrFoXAnnRCVIGlnWxFzHMBSTUbMCsZtFCXAjrAgJfI0WKdLnGLrpAghoXgyeSm+CZebPIshOI31/O+3iM34xHxQdwdJTitz9VjtSahxetplS2dPBLk3f150Z/Bkyk8GDlr7oah2QU3wT8XbL7bOV/RPfeQqYan/k434Qn4GWK85KP50sHX/9tnkE3H/S8uvkY53tevrvP5S/8PteNeZ8dPDd4AFFNrPQ+G2YsnZSvdP5FVUWl7Of1XUXFRqUj+S8swHkWabz0Rf4o7PPchpAvtZr0xPxOzO38FPJbrSZfX4tgbZ/QtmlYVB7WZNu6+CKqtZrnPVfio5WH6XQVPd0crvl+WT3Z5wNhWG+KdByvFNvZx7OvSX3UPW8fP8ZP0P67jjdr+P4BzP3veWSeACud7/5zsEP+AErdg2T6WubgGysvkc30/FbrxaCNk7v3Vr57f/hi6et8ljy6+OuDtf79nyD3v3tvtwzmFt5+wP33gmm1N/pb+DaYSftAOz7Saz2fIAfQ8wuTv5rhfAAmH6+R97njea30/TdZqdDfyz2txqBobwA7L9ZwuDb4dCDv7n94f5QqcoHeZ5YL4z4P5dlc2PE9D46PD4VCoVAoFAqFQqFQKBQKhTI0/9ZXmv3P7ytj8pV/ePKVw3ylcPtK029enq908uN9pe/2lQbf+8rynL4SngPMV3re/+grh/U/yld+wvjS9JXxQF/p8ptH+EqNvzxfmX2YfUN9Yghfz+srLT40Xjv848riK4fwb/nE+NJ8pflBOn1+AwjNrzU='
RASTER_SHA = '87adf3550fea094cc8e13ebd1ee983ef0ab1a9611933591b02106c32a8033bfe'


def raster():
    data = zlib.decompress(base64.b64decode(RASTER_Z))
    if len(data) != 48 * RASTER_HEIGHT or hashlib.sha256(data).hexdigest() != RASTER_SHA:
        raise ValueError('Повреждён встроенный растр')
    return data


def crc8(payload):
    crc = 0
    for value in payload:
        crc ^= value
        for _ in range(8):
            crc = ((crc << 1) ^ (7 if crc & 0x80 else 0)) & 255
    return crc


def packet(opcode, payload, *, flags=0, footer=None, prefix=b'\x22\x21'):
    """Стандартный CRC8/FF или явно заданные два байта окончания."""
    if len(prefix) != 2 or not 0 <= opcode <= 255 or not 0 <= flags <= 255:
        raise ValueError('Некорректный заголовок')
    if footer is None:
        footer = bytes([crc8(payload), 255])
    if len(footer) != 2 or len(payload) > 65535:
        raise ValueError('Некорректная длина данных или окончания')
    return prefix + bytes([opcode, flags]) + len(payload).to_bytes(2, 'little') + payload + footer


def split_packet(frame):
    if len(frame) < 8 or len(frame) != 8 + int.from_bytes(frame[4:6], 'little'):
        raise ValueError('Длина пакета не соответствует заголовку')
    return frame[:2], frame[2], frame[3], frame[6:-2], frame[-2:]


def hex_field(value, default, *, size=None):
    if not value:
        result = default
    elif value == '-':
        result = b''
    else:
        result = bytes.fromhex(value)
    if size is not None and len(result) != size:
        raise ValueError(f'Требуется ровно {size} байт')
    return result


def footer_mode(data, footer):
    if footer == b'\0\0':
        return 'zero'
    if footer == bytes([crc8(data), 255]):
        return 'crc'
    return 'hex'


def hx(data):
    return data.hex(' ').upper()



def start_packet(height, tag=True):
    return bytes.fromhex('22 21 A9 00 04 00') + height.to_bytes(2, 'little') + bytes([0x30, int(tag), 0, 0])


def payload(frame):
    if len(frame) < 8 or frame[:2] != b'\x22\x21':
        return None
    n = int.from_bytes(frame[4:6], 'little')
    return frame[6:6+n] if len(frame) >= n+6 else None


async def ask(prompt):
    return (await asyncio.to_thread(input, prompt)).strip()


class Lab:
    def __init__(self, client, ctrl, bulk):
        self.client, self.ctrl, self.bulk = client, ctrl, bulk
        self.events = asyncio.Queue()
        self.density = 98
        self.chunk = 480
        self.delay = 0.050
        self.start_delay = 0.095
        self.ack_delay = 0.043
        self.cal_delay = 0.780
        self.tag = True
        self.paused = False
        self.limit = bulk.max_write_without_response_size
        self.last_manual = None

    def notification(self, characteristic, data):
        frame = bytes(data)
        LOG.info('RX %s: %s', characteristic.uuid, frame.hex(' ').upper())
        if frame in tuple(bytes.fromhex(s) for s in ('AA01','5178AE0101001070FF','2221A800010020E0FF','2221AE0101001070FF','2221AE0001000000')):
            self.paused = True
        elif frame in tuple(bytes.fromhex(s) for s in ('AA00','5178AE0101000000FF','2221A80001003090FF','2221AE0101000000FF','2221AE0001001000')):
            self.paused = False
        self.events.put_nowait(frame)

    def drain(self):
        while not self.events.empty():
            self.events.get_nowait()

    async def send(self, data):
        LOG.info('TX AE01: %s', data.hex(' ').upper())
        await self.client.write_gatt_char(self.ctrl, data, response=False)

    async def wait(self, opcode, timeout=10):
        end = time.monotonic() + timeout
        while True:
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f'Нет ответа {opcode:02X}')
            try:
                frame = await asyncio.wait_for(self.events.get(), remaining)
            except asyncio.TimeoutError:
                raise TimeoutError(f'Нет ответа {opcode:02X}') from None
            if frame[:3] == bytes([0x22, 0x21, opcode]):
                return frame

    async def query(self, data, opcode, timeout=10):
        self.drain()
        await self.send(data)
        return await self.wait(opcode, timeout)

    async def initialize(self):
        await self.send(INIT)
        await asyncio.sleep(.015)
        try:
            serial = await self.query(SERIAL, 0xA7, 3)
            LOG.info('A7: %s', payload(serial))
        except TimeoutError:
            LOG.warning('A7 не ответил; продолжаем к B1')
        await asyncio.sleep(.05)
        fw = await self.query(FIRMWARE, 0xB1, 5)
        LOG.info('Прошивка: %s', (payload(fw) or b'').rstrip(b'\0').decode('ascii', errors='replace'))

    async def status(self):
        frame = await self.query(STATUS, 0xA1, 5)
        p = payload(frame)
        if p is None or len(p) < 8:
            LOG.warning('Неизвестный формат A1: %s', frame.hex(' '))
            return None
        LOG.info('A1: state=%d battery=%d%% temperature=%d C error=%d/%d', p[0],p[3],p[4],p[6],p[7])
        return p

    async def calibrate(self):
        await self.query(CAL_B2, 0xB2)
        await asyncio.sleep(self.cal_delay)
        await self.query(CAL_A3, 0xA3)
        LOG.info('Обе команды подтверждены; физическое позиционирование оцениваем визуально')

    async def print_test(self):
        p = await self.status()
        if p is None or p[0] != 0 or p[6] or p[7]:
            raise RuntimeError('Принтер не сообщил состояние готовности; печать не начата')
        await self.send(packet(0xA2, bytes([self.density])))
        await asyncio.sleep(self.start_delay)
        ack = await self.query(start_packet(RASTER_HEIGHT,self.tag), 0xA9)
        if payload(ack) != b'\0':
            raise RuntimeError(f'A9 не подтвердил старт: {ack.hex()}')
        await asyncio.sleep(self.ack_delay)
        data = raster()
        # Never exceed the GATT write-without-response limit reported by Bleak.
        cap = min(self.chunk, self.bulk.max_write_without_response_size)
        if cap <= 0:
            raise RuntimeError('Некорректный лимит AE03')
        if cap != self.chunk:
            LOG.warning('Запрошено %d байт, доступно %d; точный размер блока FunPrint не воспроизводится',self.chunk,cap)
        LOG.info('Растр: %d bytes, SHA256=%s, chunk=%d, delay=%.0f ms, TAG=%s',len(data),RASTER_SHA,cap,self.delay*1000,self.tag)
        for i in range(0,len(data),cap):
            deadline = time.monotonic()+15
            while self.paused:
                if time.monotonic()>deadline:
                    raise TimeoutError('Принтер не снял паузу передачи')
                await asyncio.sleep(.02)
            block=data[i:i+cap]
            LOG.debug('TX AE03 offset=%d length=%d data=%s',i,len(block),block.hex())
            await self.client.write_gatt_char(self.bulk,block,response=False)
            if i+cap<len(data):
                await asyncio.sleep(self.delay)
        await asyncio.sleep(.18)
        await self.send(FINAL)
        t=time.monotonic()
        await self.wait(0xAA,25)
        LOG.info('Получено AA через %.3f с после AD; проверь физическую остановку',time.monotonic()-t)

    async def settings(self):
        for attr, title, low, high, scale in [('chunk','Размер блока, байт',1,480,1),('delay','Интервал блоков, мс',0,1000,1000),('start_delay','A2 -> A9, мс',0,2000,1000),('ack_delay','Ответ A9 -> растр, мс',0,2000,1000),('cal_delay','Ответ B2 -> A3, мс',0,5000,1000)]:
            s=await ask(f'{title} [{getattr(self,attr)*scale:g}]: ')
            if s:
                try:
                    n=int(s)
                    if not low<=n<=high: raise ValueError()
                    setattr(self,attr,n if scale==1 else n/scale)
                except ValueError:
                    print(f'Допустимо {low}–{high}, оставлено прежнее значение')
        s=await ask(f'Режим [1=TAG, 0=PLAIN; сейчас {int(self.tag)}]: ')
        if s in ('0','1'): self.tag=s=='1'
        LOG.info('Настройки: chunk=%d delay=%s start=%s ack=%s cal=%s tag=%s',self.chunk,self.delay,self.start_delay,self.ack_delay,self.cal_delay,self.tag)

    async def manual(self):
        """Редактор одиночного пакета AE01. Не запускает автоматические цепочки."""
        presets = {
            '1': ('A3 — вперёд', packet(0xA3, b'\x05\x00')),
            '2': ('A4 — назад', packet(0xA4, b'\x05\x00')),
            '3': ('B2 — предполагаемый запуск калибровки', CAL_B2),
            '4': ('A3 00 00 — предполагаемое завершающее позиционирование', CAL_A3),
            '5': ('A1 — статус', STATUS),
            '6': ('A2 — интенсивность', packet(0xA2, bytes([self.density]))),
            '7': ('A9 — начало печати (только команда, без растра)', start_packet(RASTER_HEIGHT, self.tag)),
            '8': ('AD — завершение передачи', FINAL),
            '9': ('B1 — версия прошивки', FIRMWARE),
            '10': ('A7 — серийный номер', SERIAL),
        }
        while True:
            print('\nРучной редактор пакетов AE01 (HEX):')
            for key, (title, frame) in presets.items():
                print(f'{key} — {title}: {hx(frame)}')
            print('n — произвольная команда; r — последний отправленный вручную пакет; 0 — назад')
            choice = (await ask('Шаблон: ')).lower()
            if choice in ('0', 'q'):
                return
            if choice == 'r':
                if self.last_manual is None:
                    print('Ещё нет отправленного вручную пакета')
                    continue
                original, mode = self.last_manual
            elif choice == 'n':
                original = packet(0xA3, b'\x05\x00')
                mode = 'crc'
            elif choice in presets:
                original = presets[choice][1]
                _, _, _, data, footer = split_packet(original)
                mode = footer_mode(data, footer)
            else:
                continue
            prefix, opcode, flags, data, footer = split_packet(original)
            try:
                prefix = hex_field(await ask(f'Префикс [{hx(prefix)}]: '), prefix, size=2)
                opcode = hex_field(await ask(f'Код команды [{opcode:02X}]: '), bytes([opcode]), size=1)[0]
                flags = hex_field(await ask(f'Флаги [{flags:02X}]: '), bytes([flags]), size=1)[0]
                data = hex_field(await ask(f'Данные [{hx(data) or "пусто"}] (Enter — оставить, - — очистить): '), data)
                if len(data) > 65535:
                    raise ValueError('Данные слишком длинные')
                mode = (await ask(f'Окончание: crc=CRC8 FF, zero=00 00, hex=ручное [{mode}]: ')).lower() or mode
                if mode == 'crc':
                    footer = None
                elif mode == 'zero':
                    footer = b'\0\0'
                elif mode == 'hex':
                    footer = hex_field(await ask(f'Два байта окончания [{hx(footer)}]: '), footer, size=2)
                else:
                    raise ValueError('Выбери crc, zero или hex')
                frame = packet(opcode, data, flags=flags, footer=footer, prefix=prefix)
                limit = self.ctrl.max_write_without_response_size
                if len(frame) > limit:
                    raise ValueError(f'Пакет {len(frame)} байт превышает лимит AE01 {limit}; не отправлен')
                wait_s = float((await ask('Окно наблюдения за ответами, с [5]: ')) or '5')
                if not 0 <= wait_s <= 60:
                    raise ValueError('Окно должно быть 0–60 секунд')
            except ValueError as exc:
                print(f'Ошибка ввода: {exc}. Пакет не отправлен.')
                continue
            print(f'Пакет ({len(frame)} байт): {hx(frame)}')
            print(f'Длина данных: {len(data)}; CRC8 данных: {crc8(data):02X}')
            if len(data) == 2:
                print(f'Данные как uint16 LE: {int.from_bytes(data, "little")} (физический смысл неизвестен)')
            if opcode in (0xA3, 0xA4) and len(data) == 2 and int.from_bytes(data, 'little') > 20:
                print('ВНИМАНИЕ: аргумент больше 20; возможна большая протяжка. Это не предел безопасности.')
            if opcode == 0xA9:
                print('ВНИМАНИЕ: отправляется только A9, без изображения и AD; возможен незавершённый режим печати.')
            print('Неизвестные команды могут изменить состояние принтера. Держи кнопку питания доступной.')
            if (await ask('Отправить один раз? y — да: ')).lower() != 'y':
                continue
            LOG.info('MANUAL prefix=%s opcode=%02X flags=%02X length=%d data=%s footer=%s mode=%s wait=%.2fs',
                     hx(prefix), opcode, flags, len(data), hx(data), hx(frame[-2:]), mode, wait_s)
            self.drain()
            await self.send(frame)
            self.last_manual = (frame, mode)
            # Не требуем ответа с тем же opcode: экспериментальная команда
            # может не отвечать или прислать уведомления другого типа.
            end = time.monotonic() + wait_s
            received = 0
            while end > time.monotonic():
                try:
                    reply = await asyncio.wait_for(self.events.get(), end-time.monotonic())
                except asyncio.TimeoutError:
                    break
                received += 1
                LOG.info('MANUAL RX #%d: %s', received, hx(reply))
            LOG.info('MANUAL: уведомлений за окно %.2fs: %d (0 не обязательно ошибка)', wait_s, received)
            observation = await ask('Дождись остановки механики. Наблюдение (Enter — пропустить): ')
            LOG.info('MANUAL наблюдение: %s', observation or '—')

    async def menu(self):
        while True:
            print('''\n1 — Запрос состояния принтера (A1)
2 — Печать QR-шаблона по алгоритму FunPrint
3 — Полная калибровка (B2 + A3 00 00)
4 — Только B2 (предположительно запуск калибровки / поиск границы)
5 — Только A3 00 00 (предположительно завершающее позиционирование)
6 — Подача вперёд (A3 05 00)
7 — Втягивание назад (A4 05 00)
8 — Изменение интенсивности
9 — Настройка интервалов, размера блока и режима печати
10 — Ручной редактор команд (код, флаги, данные, окончание)
0 — Выход''')
            choice=await ask('Команда: ')
            if choice in ('0','q'): return
            if choice not in tuple(str(i) for i in range(1,11)): continue
            LOG.info('Выбран пункт %s',choice)
            if choice=='1': await self.status()
            elif choice=='2': await self.print_test()
            elif choice=='3': await self.calibrate()
            elif choice=='4': await self.query(CAL_B2,0xB2)
            elif choice=='5': await self.query(CAL_A3,0xA3)
            elif choice=='6': await self.send(packet(0xA3,b'\x05\x00'))
            elif choice=='7':
                if (await ask('Все выступающие этикетки сняты? y — да: ')).lower()!='y': continue
                await self.send(packet(0xA4,b'\x05\x00'))
            elif choice=='8':
                s=await ask(f'Интенсивность 88..100 [{self.density}]: ')
                if s:
                    try:
                        n=int(s)
                        if not 88<=n<=100: raise ValueError()
                        self.density=n
                        await self.send(packet(0xA2,bytes([n])))
                    except ValueError: print('Введите целое число 88..100')
            elif choice=='9': await self.settings()
            elif choice=='10': await self.manual()
            if choice in ('2','3','4','5','6','7'):
                observation=await ask('Дождись остановки механики. Наблюдение (Enter — пропустить): ')
                LOG.info('Наблюдение: %s',observation or '—')


async def run(args):
    from bleak import BleakClient, BleakScanner
    LOG.info('Поиск MXW01: %s',args.address)
    device=await BleakScanner.find_device_by_address(args.address,timeout=15)
    if device is None:
        raise RuntimeError('Принтер не найден; проверь питание и отключи FunPrint')
    async with BleakClient(device,timeout=20,pair=False) as client:
        ctrl=client.services.get_characteristic(CTRL)
        bulk=client.services.get_characteristic(BULK)
        notify=client.services.get_characteristic(NOTIFY)
        if not all((ctrl,bulk,notify)) or any('write-without-response' not in ch.properties for ch in (ctrl,bulk)):
            raise RuntimeError('Не найдены ожидаемые характеристики V5X')
        lab=Lab(client,ctrl,bulk)
        LOG.info('Подключено; MTU=%s, AE03 write limit=%s',client.mtu_size,lab.limit)
        await client.start_notify(notify,lab.notification)
        try:
            await lab.initialize()
            await lab.menu()
        finally:
            if client.is_connected: await client.stop_notify(notify)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--address',default=ADDRESS,help='BLE MAC адрес MXW01')
    parser.add_argument('--log-dir',type=Path,default=Path.cwd())
    args=parser.parse_args()
    args.log_dir.mkdir(parents=True,exist_ok=True)
    path=args.log_dir/f'mxw01_bleak_{datetime.now():%Y%m%d_%H%M%S_%f}.log'
    file=logging.FileHandler(path,encoding='utf-8'); file.setLevel(logging.DEBUG)
    console=logging.StreamHandler(); console.setLevel(logging.INFO)
    logging.basicConfig(level=logging.DEBUG,handlers=[file,console],format='%(asctime)s.%(msecs)03d %(levelname)-8s %(name)s: %(message)s',datefmt='%H:%M:%S')
    LOG.info('Лог: %s',path.resolve())
    try:
        asyncio.run(run(args))
    except (KeyboardInterrupt,EOFError):
        LOG.warning('Остановлено пользователем. Проверь бумагу.')
    except Exception:
        LOG.exception('Тест остановлен; команды автоматически не повторяются. Проверь принтер.')
        return 1
    return 0


if __name__=='__main__':
    raise SystemExit(main())
