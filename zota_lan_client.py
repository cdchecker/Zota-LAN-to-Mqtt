#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ZOTA SmartSE LAN-клиент (v5: GET + SET)
======================================

Подключается к котлу ZOTA SmartSE по TCP (порт 1977), проходит AUTH,
читает live-данные (GET) и отправляет управляющие команды (SET):
включение/выключение котла, изменение уставок, управление насосами.

ПРОТОКОЛ (little-endian на wire — подтверждено живым AUTH/GET)
------------------------------------------------------------
Заголовок: <u16 link LE><u16 op LE><u16 len LE> = 6 байт
  len = длина payload (cmdType u16 + body)

AUTH_REQUEST (18 байт):
  link=0, op=0, len=12
  payload = <u16 AuthType=0><u16 dev_type><u32 serial LE><u32 password LE>
AUTH_RESULT (10 байт):
  link=0, op=1, len=4
  payload = <u16 AuthType=0><u16 AuthResult=0> (успех)

GET_BOILER_DATA (8 байт, рабочий формат mkx_cmd1):
  link=1, op=0, len=2
  payload = <u16 cmdType=1>
Ответ (67 байт):
  link=1, op=1, len=61
  payload = <u16 cmd=1><u16 result=0> + data (57 байт)

SET-кадр (общий вид):
  link=1, op=0, len = 2 + len(body)
  payload = <u16 cmdType> + body
ACK котла (10 байт):
  link=1, op=1, len=4
  payload = <u16 reqCode (echo cmdType)><u16 repCode>
  repCode: 0=OK, 1=INVALID_ARG, 2=UNSUP_CMD, 3=ACCESS_DENIED,
           4=FAILED, 5=SENSLESS_CMD, 100=TIMEOUT

КОДЫ КОМАНД SMART_SE (cmdType, little-endian в payload)
------------------------------------------------------
  1  = GET_BOILER_DATA    (нет body)
  2  = SET_POWER          body=<u16 stage>          0..3
  3  = SET_WATER          body=<u16 °C>             30..85
  4  = SET_AIR            body=<u16 °C>             2..35
  5  = SET_HYST_MODE      body=<u16>                0=HARD, 1=SOFT
  6  = SET_USE_ON_DELAY   body=<u16 минут>
  9  = SET_USE_LEVEL      body=<u16>                0/1 (уровень/датчик)
 11  = SET_PUMP1_CFG      body=<u8 mode><u8 time>   mode: 0=AUTO,1=ON,2=OFF
 12  = SET_PUMP2_CFG      body=<u8 mode><u8 mEn><u8 air><u8 water>
                                                   mode: 0=ON,1=OFF,2=DHW,3=CH
 14  = SET_BOILER_MODE    body=<u8 mData><u8 tOn><u8 tOff>
                                                   mData bits0-2=Mode(0 SINGLE,
                                                   1 AUX, 2 CASCADE_MASTER,
                                                   3 CASCADE_SLAVE),
                                                   bit3=enHydro, bit4=cascade
                                                   OPEN_LOOP
 17  = START_STOP         body=<u16>                1=ON, 0=OFF

СМЕЩЕНИЯ В data-блоке GET-ответа (57 байт = payload[4:])
  data[7]  = текущая мощность (ступень 0..3)         
  data[8]  = уставка мощности (ступень 0..3)
  data[9]  = уставка воды °C                         
  data[10] = уставка воздуха °C
  data[11] = уставка воды 2 °C
  data[12] = уставка воздуха 2 °C
  data[19] = температура подачи °C                   
  data[33] = насос 1: 1=Работает, 2=Остановлен        
  data[35] = насос 2: 0=Работает, 1=Остановлен

ИСПОЛЬЗОВАНИЕ
-------------
  # Прочитать live-данные
  python3 zota_lan_client.py --ip 192.168.1.50 \\
      --serial 111111 --password 123456 get

  # Включить котёл
  python3 zota_lan_client.py ... set --start-stop on

  # Выключить котёл
  python3 zota_lan_client.py ... set --start-stop off

  # Уставку воды на 50°C
  python3 zota_lan_client.py ... set --water 50

  # Мощность = стадия 2 (9 кВт на 15-кВт котле)
  python3 zota_lan_client.py ... set --power 2

  # Насос 1: on / off / auto (с временем добега 30 мин)
  python3 zota_lan_client.py ... set --pump1 on
  python3 zota_lan_client.py ... set --pump1 off
  python3 zota_lan_client.py ... set --pump1 auto --pump1-time 30

  # Насос 2: on / off
  python3 zota_lan_client.py ... set --pump2 on
  python3 zota_lan_client.py ... set --pump2 off

import argparse
import socket
import struct
import sys
import time


# ─────────────────────────── глобальные флаги ────────────────────────
# VERBOSE=False подавляет отладочные print() в сетевых функциях —
# удобно, когда модуль импортируется из других скриптов (напр. mqtt bridge).
# Меняется извне: `import zota_lan_client as z; z.VERBOSE = False`.
VERBOSE = True


def vprint(*a, **k):
    """Отладочный print, отключаемый через VERBOSE=False."""
    if VERBOSE:
        print(*a, **k)


# ─────────────────────────── протокол ────────────────────────────

def frame(link: int, opcode: int, payload: bytes = b"") -> bytes:
    """6-байтовый заголовок + payload: <u16 link><u16 op><u16 len> LE."""
    if len(payload) > 4096:
        raise ValueError("Oversized frame")
    return struct.pack("<HHH", link, opcode, len(payload)) + payload


def auth_frame(serial: int, password: int, dev_type: int) -> bytes:
    """AUTH_REQUEST (18 байт): link=0, op=0, len=12."""
    payload = struct.pack("<HHII", 0, dev_type, serial, password)
    return frame(0, 0, payload)


# GET-кандидаты. Перебираются по очереди, с переподключением.
GET_CANDIDATES = [
    ("mkx_cmd1",  frame(1, 0, struct.pack("<H", 1))),  # рабочий
    ("op1_len0",  frame(1, 1, b"")),
    ("op0_len0",  frame(1, 0, b"")),
    ("op1_cmd1",  frame(1, 1, struct.pack("<H", 1))),
    ("link1_op3", frame(1, 3, b"")),
    ("link1_op2", frame(1, 2, b"")),
    ("link2_op1", frame(2, 1, b"")),
]


# ──── Коды команд SmartSE (cmdType, из PROTOCOL_DEFINE.SMART_SE_CMD_TYPE) ────

CMD_GET_BOILER_DATA   = 1
CMD_SET_POWER         = 2
CMD_SET_WATER         = 3
CMD_SET_AIR           = 4
CMD_SET_HYST_MODE     = 5
CMD_SET_USE_ON_DELAY  = 6
CMD_SET_USE_LEVEL     = 9
CMD_SET_PUMP1_CFG     = 11
CMD_SET_PUMP2_CFG     = 12
CMD_SET_BOILER_MODE   = 14
CMD_START_STOP        = 17


# ──── Коды ответа котла (CMD_RESPONSE) ────

CMD_RESPONSE = {
    0:   "RES_OK",
    1:   "RES_INVALID_ARG",
    2:   "RES_UNSUP_CMD",
    3:   "RES_ACCESS_DENIED",
    4:   "RES_FAILED",
    5:   "RES_SENSLESS_CMD",
    100: "RES_TIMEOUT",
    101: "RES_SOCKET_CLOSED",
}


# ──── Коды режимов (из Define.java) ────

PUMP1_MODE = {"auto": 0, "on": 1, "off": 2}
PUMP2_MODE = {"on": 0, "off": 1, "dhw": 2, "ch": 3}
BOILER_MODE = {"single": 0, "aux": 1, "cascade_master": 2, "cascade_slave": 3}


def _recv_exactly(sock: socket.socket, n: int, timeout: float):
    sock.settimeout(timeout)
    buf = b""
    while len(buf) < n:
        try:
            chunk = sock.recv(n - len(buf))
        except socket.timeout:
            return None
        if not chunk:
            return None
        buf += chunk
    return buf


def read_frame(sock: socket.socket, timeout: float):
    """Прочитать одну рамку. Возвращает (link, op, payload) или None."""
    header = _recv_exactly(sock, 6, timeout)
    if header is None:
        return None
    link, op, length = struct.unpack("<HHH", header)
    if link > 2 or op > 4 or length > 4096:
        return None
    payload = b""
    if length:
        payload = _recv_exactly(sock, length, timeout)
        if payload is None:
            return None
    return link, op, payload


# ──── Построение SET-кадров ────

def set_frame(cmd_type: int, body: bytes) -> bytes:
    """SET-кадр: link=1, op=0, payload = <u16 cmdType LE> + body."""
    return frame(1, 0, struct.pack("<H", cmd_type) + body)


def set_power_frame(stage: int) -> bytes:
    """SET_POWER: body = <u16 stage>, 0..3."""
    return set_frame(CMD_SET_POWER, struct.pack("<H", stage))


def set_water_frame(temp_c: int) -> bytes:
    """SET_WATER: body = <u16 °C>, 30..85."""
    return set_frame(CMD_SET_WATER, struct.pack("<H", temp_c))


def set_air_frame(temp_c: int) -> bytes:
    """SET_AIR: body = <u16 °C>, 2..35."""
    return set_frame(CMD_SET_AIR, struct.pack("<H", temp_c))


def set_hyst_mode_frame(mode: int) -> bytes:
    """SET_HYST_MODE: 0=HARD, 1=SOFT."""
    return set_frame(CMD_SET_HYST_MODE, struct.pack("<H", mode))


def set_use_level_frame(value: int) -> bytes:
    """SET_USE_LEVEL: 0/1."""
    return set_frame(CMD_SET_USE_LEVEL, struct.pack("<H", value))


def set_start_stop_frame(on: bool) -> bytes:
    """START_STOP: 1=ON, 0=OFF."""
    return set_frame(CMD_START_STOP, struct.pack("<H", 1 if on else 0))


def set_pump1_frame(mode: str, run_time_min: int = 6) -> bytes:
    """SET_PUMP1_CFG: body = <u8 mode><u8 time>.
       mode: auto=0, on=1, off=2; time=минуты (1..120, только в auto).
       Время по умолчанию = 6 (поведение приложения ZOTA Net: оно шлёт
       текущее значение ползунка даже в режимах ON/OFF, где котёл это
       игнорирует). Подтверждено перехватом от телефона 11-27 00:03:07."""
    if mode not in PUMP1_MODE:
        raise ValueError(f"Pump1 mode '{mode}' неизвестен; "
                         f"доступные: {list(PUMP1_MODE)}")
    return set_frame(CMD_SET_PUMP1_CFG, bytes([PUMP1_MODE[mode],
                                               run_time_min & 0xFF]))


def set_pump2_frame(mode: str, en_air: bool = True, en_water: bool = True,
                    air: int = 25, water: int = 75) -> bytes:
    """SET_PUMP2_CFG: body = <u8 mode><u8 mEn><u8 air><u8 water>.
       mode: on=0, off=1, dhw=2, ch=3; mEn: bit0=enAir, bit1=enWater.
       По умолчанию enAir+enWater оба включены, air=25°C, water=75°C
       (поведение приложения ZOTA Net: оно ВСЕГДА шлёт полную конфигурацию
       насоса 2, даже для простого ON/OFF; перехват 11-27 00:03:07 показал
       body=00 03 19 4b для насос 2 ВКЛ).
       Если хочешь только переключить mode и не трогать пороги — передай
       en_air=False, en_water=False, air=0, water=0."""
    if mode not in PUMP2_MODE:
        raise ValueError(f"Pump2 mode '{mode}' неизвестен; "
                         f"доступные: {list(PUMP2_MODE)}")
    m_en = (1 if en_air else 0) | (2 if en_water else 0)
    return set_frame(CMD_SET_PUMP2_CFG, bytes([PUMP2_MODE[mode], m_en,
                                              air & 0xFF, water & 0xFF]))


def set_boiler_mode_frame(mode: str, t_on: int = 60, t_off: int = 75,
                          en_hydro: bool = False,
                          cascade_open_loop: bool = False) -> bytes:
    """SET_BOILER_MODE: body = <u8 mData><u8 tOn><u8 tOff>.
       mData: bits0-2 = Mode, bit3 = enHydro, bit4 = cascade OPEN_LOOP."""
    if mode not in BOILER_MODE:
        raise ValueError(f"Boiler mode '{mode}' неизвестен; "
                         f"доступные: {list(BOILER_MODE)}")
    m_data = BOILER_MODE[mode] & 0x07
    if en_hydro:
        m_data |= 0x08
    if cascade_open_loop:
        m_data |= 0x10
    return set_frame(CMD_SET_BOILER_MODE, bytes([m_data, t_on & 0xFF,
                                                 t_off & 0xFF]))


# ─────────────────────────── модели ──────────────────────────────

MODELS = {
    "smartse15": {"boiler_kw": 15,
                  "stages": {0: 0, 1: 6, 2: 9, 3: 15}, "stage_count": 4},
    "smartse9":  {"boiler_kw": 9,
                  "stages": {0: 0, 1: 3, 2: 6, 3: 9}, "stage_count": 4},
    "smartse6":  {"boiler_kw": 6,
                  "stages": {0: 0, 1: 3, 2: 6}, "stage_count": 3},
    "mkx":       {"boiler_kw": 18,
                  "stages": {0: 0, 1: 3, 2: 6, 3: 9, 4: 12, 5: 15, 6: 18},
                  "stage_count": 7},
}
DEFAULT_MODEL = "smartse15"


# ─────────────────────────── парсер GET ───────────────────────────
#
# Схема data-блока 57 байт восстановлена из декомпиляции APK ZOTA Net 2.8.10
# (ru.vashkpi.zota.library.boilers.smartSE.frames.Data.read()).
# Порядок read() = точные смещения; сумма размеров = 57 ✓.
#
# Поля температур — это int16 LE (PROTOCOL_DEFINE.Helper.read16).
# Если значение >= 16384 (0x4000 = Constants.tErrors), это код ошибки датчика:
#   0x4000 (16384) = TSensorShort     (короткое замыкание датчика)
#   0x4001 (16385) = NoTSensor        (датчик НЕ подключён)
#   0x4002 (16386) = TSensorReverseConnect (перепутана полярность)
#   0x4003 (16387) = TSensorError     (прочая ошибка датчика)
# См. boiler/frames/Define.java → CodeError.

DATA_OFFSETS = {
    "version":              0,    # u8
    "powerkWt":             1,    # u16 LE (паспортная мощность, десятки Вт)
    "power_current_stage":  3,    # u8 (powerStages[1], текущая ступень)
    "power_setpoint_stage": 4,    # u8 (powerStages[2], уставка ступени)
    "power_stage3":         5,    # u8 (powerStages[3])
    "power_stage4":         6,    # u8 (powerStages[4])
    "powerCur":             7,    # u8 (тек. % мощности 0..100)
    "powerUst":             8,    # u8 (уставка % мощности)
    "setp_water":           9,    # u8 (уставка воды °C)
    "setp_air":            10,    # u8 (уставка воздуха °C)
    "setp_water2":         11,    # u8 (tcHuUst, уставка воды2/ГВС)
    "setp_air2":           12,    # u8 (уставка воздуха2)
    "tdhwUst":             13,    # u8 (уставка DHW)
    "wfUst":               14,    # u8 (wf уставка)
    "tWarning":            15,    # u8 (порог предупреждения о низкой t°)
    "weathOAir":           16,    # s8 (погодный датчик наружного воздуха °C)
    "weathWater":          17,    # u8 (погодная уставка воды)
    "weathTUst":           18,    # u8
    # ── Temperatures (5 × int16 LE = 10 байт) ──
    "temp_supply":         19,    # s16 (подача/теплоноситель °C)
    "temp_air":            21,    # s16 (воздух помещения °C)  ← датчик воздуха
    "temp_outdoor":        23,    # s16 (улица °C)             ← уличный датчик
    "temp_water2":         25,    # s16 (вода2)
    "temp_air2":           27,    # s16 (воздух2)
    # ── Errors / Warnings (int16 LE каждое) ──
    "errors":              29,    # u16 (битовые флаги ошибок)
    "warnings":           31,    # u16 (битовые флаги предупреждений)
    # ── Pump1 (mode + time, 2 байта) ──
    "pump1_state":         33,    # u8 (mode: 0=AUTO, 1=ON, 2=OFF)
    "pump1_time":          34,    # u8 (время добега, мин)
    # ── Pump2 (mode + mEn, 2 байта) ──
    "pump2_state":         35,    # u8 (mode: 0=ON, 1=OFF, 2=DHW, 3=CH)
    "pump2_mEn":           36,    # u8 (bit0=enAir, bit1=enWater)
    # ── CascadeCfg / ModeAux / Outputs / States ──
    "cascadeCfg":          37,    # u16
    "modeAux_tOn":         39,    # u8
    "modeAux_tOff":        40,    # u8
    "outputs":             41,    # u16 (битовые флаги выходов)
    "states":              43,    # u16 (битовые флаги состояний)
    # ── Valve (7 байт) ──
    "valve_mode":          45,    # u8
    "valve_mEnable":       46,    # u8
    "valve_step":          47,    # u8
    "valve_interval":     48,    # u16 LE
    "valve_open":         50,    # u16 LE
    # ── ThermostatData (5 байт) ──
    "therm_mode":          52,    # u8
    "therm_mData":         53,    # u8
    "therm_air":           54,    # u8
    "therm_water":         55,    # u8
    "therm_power":         56,    # u8
}

# Коды ошибок датчиков температуры (>= 16384 = ошибка)
T_SENSOR_ERRORS = {
    16384: "КЗ датчика",
    16385: "Датчик не подключён",
    16386: "Перепутана полярность",
    16387: "Ошибка датчика",
}
T_ERROR_THRESHOLD = 16384
TEMP_FIELDS = ("temp_supply", "temp_air", "temp_outdoor",
               "temp_water2", "temp_air2")


def _u8(p, off):
    return p[off] if 0 <= off < len(p) else 0


def _u16(p, off):
    return struct.unpack("<H", p[off:off+2])[0] if off+1 < len(p) else 0


def _s8(p, off):
    v = _u8(p, off)
    return v if v < 128 else v - 256


def _decode_temp(value: int):
    """Декодирует int16 температуры: либо °C, либо None + текст ошибки."""
    if value >= T_ERROR_THRESHOLD:
        return None, T_SENSOR_ERRORS.get(value, f"Ошибка датчика ({value})")
    return value, None


def decode_power(stage_raw, model):
    return model["stages"].get(stage_raw)


def parse_data(data: bytes, model: dict) -> dict:
    d = {"raw_len": len(data), "model": model}

    # ── Мощность: powerStages = значения ступеней × 2 (ZotaSeekBar.Format.HALF),
    #    powerCur/powerUst = ИНДЕКСЫ в этом массиве (0 = выкл, 1..N = ступени).
    #    Реальная мощность (кВт) = powerStages[idx] / 2.
    #    Источник: BaseSettingsSetFactory.java:27 — .values(powerStages).valueIndex(powerUst)
    #    и SmartSeThermostatPeriod.java:277 — getStages()[power] / 2.
    d["power_stages_raw"] = [
        _u8(data, DATA_OFFSETS["power_current_stage"]),  # stages[1]
        _u8(data, DATA_OFFSETS["power_setpoint_stage"]),# stages[2]
        _u8(data, DATA_OFFSETS["power_stage3"]),         # stages[3]
        _u8(data, DATA_OFFSETS["power_stage4"]),         # stages[4]
    ]
    # КВт-значения ступеней (формат HALF = /2)
    d["power_stages_kw"] = [v / 2.0 for v in d["power_stages_raw"]]

    cur_idx = _u8(data, DATA_OFFSETS["powerCur"])   # индекс текущей ступени
    ust_idx = _u8(data, DATA_OFFSETS["powerUst"])   # индекс уставки
    d["power_stage_raw"] = cur_idx
    d["power_setpoint_stage_raw"] = ust_idx

    def _stage_kw(idx):
        # idx=0 → выкл (0 кВт); idx 1..4 → power_stages[idx-1]/2
        if idx == 0:
            return 0.0
        if 1 <= idx <= 4:
            return d["power_stages_kw"][idx - 1]
        return None

    cur_kw = _stage_kw(cur_idx)
    if cur_kw is None:
        d["power_current_kw"] = d["power_current_pct"] = None
        d["power_current_note"] = f"индекс ступени {cur_idx} вне диапазона 0..4"
    else:
        d["power_current_kw"] = cur_kw
        d["power_current_pct"] = round(cur_kw / model["boiler_kw"] * 100, 1)
        d["power_current_note"] = None

    setp_kw = _stage_kw(ust_idx)
    if setp_kw is None:
        d["power_setpoint_kw"] = d["power_setpoint_pct"] = None
        d["power_setpoint_note"] = f"индекс уставки {ust_idx} вне диапазона 0..4"
    else:
        d["power_setpoint_kw"] = setp_kw
        d["power_setpoint_pct"] = round(setp_kw / model["boiler_kw"] * 100, 1)
        d["power_setpoint_note"] = None

    # Сверка с жёсткой таблицей модели (для диагностики расхождений)
    d["power_cur_idx"] = cur_idx
    d["power_ust_idx"] = ust_idx

    # ── Уставки (u8, °C) ──
    d["setp_water"]  = _u8(data, DATA_OFFSETS["setp_water"])
    d["setp_air"]    = _u8(data, DATA_OFFSETS["setp_air"])
    d["setp_water2"] = _u8(data, DATA_OFFSETS["setp_water2"])
    d["setp_air2"]   = _u8(data, DATA_OFFSETS["setp_air2"])
    d["tdhwUst"]     = _u8(data, DATA_OFFSETS["tdhwUst"])
    d["wfUst"]       = _u8(data, DATA_OFFSETS["wfUst"])
    d["tWarning"]    = _u8(data, DATA_OFFSETS["tWarning"])

    # ── Погодные уставки ──
    d["weathOAir"]   = _s8(data, DATA_OFFSETS["weathOAir"])    # s8 (может быть -50)
    d["weathWater"]  = _u8(data, DATA_OFFSETS["weathWater"])
    d["weathTUst"]   = _u8(data, DATA_OFFSETS["weathTUst"])

    # ── Температуры (int16 LE, с кодами ошибок датчиков) ──
    for f in TEMP_FIELDS:
        raw = _u16(data, DATA_OFFSETS[f])
        val, err = _decode_temp(raw)
        d[f] = val
        d[f + "_raw"] = raw
        d[f + "_error"] = err

    # ── Ошибки и предупреждения (битовые поля int16) ──
    err_raw = _u16(data, DATA_OFFSETS["errors"])
    d["errors_raw"] = err_raw
    d["errors"] = []
    if err_raw & 0x01: d["errors"].append("Критический перегрев теплоносителя")
    if err_raw & 0x02: d["errors"].append("Перегрев реле")
    if err_raw & 0x04: d["errors"].append("Перегрев теплоносителя")
    if err_raw & 0x08: d["errors"].append("Потеряна связь с платой управления")
    if err_raw & 0x10: d["errors"].append("Отсутствует теплоноситель")
    if err_raw & 0x20: d["errors"].append("Обрыв предохранителя")
    ws = (err_raw >> 6) & 3
    if ws: d["errors"].append(f"Неисправность датчика воды (code={ws})")
    as_ = (err_raw >> 8) & 3
    if as_: d["errors"].append(f"Неисправность датчика помещения (code={as_})")
    es = (err_raw >> 10) & 3
    if es: d["errors"].append(f"Неисправность внешнего датчика (code={es})")

    warn_raw = _u16(data, DATA_OFFSETS["warnings"])
    d["warnings_raw"] = warn_raw
    d["warnings"] = []
    if warn_raw & 0x01: d["warnings"].append("Низкая температура воды")

    # ── Насосы ──
    p1 = _u8(data, DATA_OFFSETS["pump1_state"])
    d["pump1_state_raw"] = p1
    # На SmartSE mode и статус совпадают: котёл шлёт текущее состояние как mode
    PUMP1_MODE = {0: "AUTO", 1: "ON", 2: "OFF"}
    if p1 == 1:
        d["pump1_on"], d["pump1"] = True, "Работает"
    elif p1 == 2:
        d["pump1_on"], d["pump1"] = False, "Остановлен"
    elif p1 == 0:
        d["pump1_on"], d["pump1"] = None, f"AUTO (mode={p1})"
    else:
        d["pump1_on"], d["pump1"] = None, f"Неизвестно (state={p1})"
    d["pump1_time"] = _u8(data, DATA_OFFSETS["pump1_time"])

    p2 = _u8(data, DATA_OFFSETS["pump2_state"])
    d["pump2_state_raw"] = p2
    PUMP2_MODE = {0: "ON", 1: "OFF", 2: "DHW", 3: "CH"}
    if p2 == 0:
        d["pump2_on"], d["pump2"] = True, "Работает"
    elif p2 == 1:
        d["pump2_on"], d["pump2"] = False, "Остановлен"
    else:
        d["pump2_on"], d["pump2"] = None, f"{PUMP2_MODE.get(p2, '?')} (mode={p2})"
    d["pump2_mEn"] = _u8(data, DATA_OFFSETS["pump2_mEn"])
    d["pump2_en_air"] = bool(d["pump2_mEn"] & 1)
    d["pump2_en_water"] = bool(d["pump2_mEn"] & 2)

    # ── CascadeCfg / ModeAux / Outputs / States ──
    d["cascadeCfg_raw"] = _u16(data, DATA_OFFSETS["cascadeCfg"])
    d["modeAux_tOn"] = _u8(data, DATA_OFFSETS["modeAux_tOn"])
    d["modeAux_tOff"] = _u8(data, DATA_OFFSETS["modeAux_tOff"])
    d["outputs_raw"] = _u16(data, DATA_OFFSETS["outputs"])
    states_raw = _u16(data, DATA_OFFSETS["states"])
    d["states_raw"] = states_raw
    d["states"] = {
        "externalOff":   bool(states_raw & 0x0001),
        "enWeather":     bool(states_raw & 0x0002),
        "enTWarning":    bool(states_raw & 0x0004),
        "enHydro":       bool(states_raw & 0x0008),
        "editGSM":       bool(states_raw & 0x0010),
        "enDelay":       bool(states_raw & 0x0020),
        "fineRegul":     "SOFT" if states_raw & 0x0040 else "HARD",
        "enLevelSensor": bool(states_raw & 0x0080),
        "gsmReady":      bool(states_raw & 0x0100),
        "standBy":       bool(states_raw & 0x0200),
        "boilerMode":    (states_raw >> 10) & 7,
    }

    # ── Valve (7 байт) ──
    d["valve_mode"] = _u8(data, DATA_OFFSETS["valve_mode"])
    d["valve_mEnable"] = _u8(data, DATA_OFFSETS["valve_mEnable"])
    d["valve_step"] = _u8(data, DATA_OFFSETS["valve_step"])
    d["valve_interval"] = _u16(data, DATA_OFFSETS["valve_interval"])
    d["valve_open"] = _u16(data, DATA_OFFSETS["valve_open"])

    # ── ThermostatData (5 байт) ──
    d["therm_mode"] = _u8(data, DATA_OFFSETS["therm_mode"])
    d["therm_mData"] = _u8(data, DATA_OFFSETS["therm_mData"])
    d["therm_air"] = _u8(data, DATA_OFFSETS["therm_air"])
    d["therm_water"] = _u8(data, DATA_OFFSETS["therm_water"])
    d["therm_power"] = _u8(data, DATA_OFFSETS["therm_power"])

    return d
    d["unknown_42_50"] = data[42:51].hex(" ") if len(data) >= 51 else ""
    return d


def looks_like_boiler_data(payload: bytes) -> bool:
    if len(payload) < 4 + 57:
        return False
    data = payload[4:]
    setp = _u8(data, 9)
    return 5 <= setp <= 95


# ─────────────────────────── сетевой цикл ─────────────────────────

def do_auth(sock, serial, password, dev_type, timeout):
    areq = auth_frame(serial, password, dev_type)
    vprint(f"[tcp] отправляю AUTH_REQUEST (18 байт): {areq.hex(' ')}")
    sock.sendall(areq)
    for _ in range(20):
        fr = read_frame(sock, timeout)
        if fr is None:
            vprint("[tcp] нет ответа на AUTH (timeout)")
            return False
        link, op, payload = fr
        vprint(f"[tcp] ← фрейм type={link} op={op} len={len(payload)} "
              f"payload={payload.hex(' ')}")
        if (link, op) == (0, 1):
            if len(payload) == 4 and struct.unpack("<HH", payload) == (0, 0):
                vprint("[tcp] AUTH_RESULT = 0")
                vprint("[tcp] ★★★ АВТОРИЗАЦИЯ ПРОШЛА ★★★")
                return True
            vprint(f"[tcp] AUTH_RESULT = {payload.hex(' ')} (отклонено)")
            return False
    vprint("[tcp] AUTH_RESULT не получен за 20 фреймов")
    return False


def connect(ip, port, timeout):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    vprint(f"[tcp] подключаюсь к {ip}:{port} ...")
    try:
        sock.connect((ip, port))
    except (socket.timeout, OSError) as e:
        vprint(f"[tcp] не удалось подключиться: {e}")
        return None
    vprint("[tcp] подключено.")
    return sock


def get_boiler_data(sock, get_bytes, get_name, timeout, model):
    """Отправить GET и распарсить data-блок. Возвращает dict или None."""
    vprint(f"[tcp] отправляю GET ({get_name}, {len(get_bytes)} байт): "
          f"{get_bytes.hex(' ')}")
    sock.sendall(get_bytes)
    for _ in range(40):
        fr = read_frame(sock, timeout)
        if fr is None:
            vprint("[tcp] нет больше фреймов (timeout)")
            break
        link, op, payload = fr
        vprint(f"[tcp] ← фрейм type={link} op={op} len={len(payload)} "
              f"payload={payload.hex(' ')}")
        if (link, op) == (1, 1) and len(payload) >= 4:
            cmd, result = struct.unpack("<HH", payload[:4])
            data = payload[4:]
            if cmd == 1 and result == 0 and looks_like_boiler_data(payload):
                vprint(f"[tcp] ★★★ DATA ДЕКОДИРОВАНА "
                      f"(data блок {len(data)} байт) ★★★")
                return parse_data(data, model)
            if looks_like_boiler_data(payload):
                vprint(f"[tcp] ✓ data похож, ACK нестандартный cmd={cmd} "
                      f"result={result}")
                return parse_data(data, model)
        if looks_like_boiler_data(payload):
            data = payload[4:] if len(payload) >= 4 else payload
            vprint(f"[tcp] ✓ нетипичный ACK, но data похож")
            return parse_data(data, model)
    vprint("[tcp] Data-фрейм не получен")
    return None


def send_set(sock, set_bytes, cmd_name, timeout):
    """Отправить SET-кадр и дождаться ACK. Возвращает (rep_code, ok)."""
    vprint(f"[tcp] отправляю SET ({cmd_name}, {len(set_bytes)} байт): "
          f"{set_bytes.hex(' ')}")
    sock.sendall(set_bytes)
    for _ in range(20):
        fr = read_frame(sock, timeout)
        if fr is None:
            vprint("[tcp] нет ответа на SET (timeout)")
            return None, False
        link, op, payload = fr
        vprint(f"[tcp] ← фрейм type={link} op={op} len={len(payload)} "
              f"payload={payload.hex(' ')}")
        if (link, op) == (1, 1) and len(payload) >= 4:
            req_code, rep_code = struct.unpack("<HH", payload[:4])
            rep_name = CMD_RESPONSE.get(rep_code, f"UNKNOWN({rep_code})")
            vprint(f"[tcp] ACK reqCode={req_code} repCode={rep_code} "
                  f"({rep_name})")
            return rep_code, (rep_code == 0)
    vprint("[tcp] ACK не получен")
    return None, False


# ──── команды CLI ────

def cmd_get(args, model):
    """GET: прочитать live-данные."""
    if args.get == "auto":
        candidates = GET_CANDIDATES
    else:
        match = [c for c in GET_CANDIDATES if c[0] == args.get]
        if not match:
            print(f"[!] Неизвестный --get {args.get}. Доступные: "
                  f"{[c[0] for c in GET_CANDIDATES]}")
            return False
        candidates = match

    for name, gbytes in candidates:
        sock = connect(args.ip, args.port, args.timeout)
        if sock is None:
            return False
        try:
            if not do_auth(sock, args.serial, args.password,
                          args.dev_type, args.timeout):
                return False
            d = get_boiler_data(sock, gbytes, name, args.timeout, model)
            if d is not None:
                print(f"\n[tcp] ★ РАБОЧИЙ GET: {name}")
                print(f"[tcp] В следующий раз: --get {name}\n")
                print_get_result(d, model, args.ip)
                return True
        finally:
            try:
                sock.close()
            except OSError:
                pass
    print("\n=== ОШИБКА: ни один кандидат GET не дал data-фрейм ===")
    return False


def cmd_set(args, model):
    """SET: отправить одну или несколько SET-команд, потом опционально GET."""
    sets = []
    if args.start_stop is not None:
        on = args.start_stop in ("on", "1", "true")
        sets.append(("START_STOP " + ("ON" if on else "OFF"),
                     set_start_stop_frame(on)))
    if args.power is not None:
        sets.append((f"SET_POWER stage={args.power}",
                     set_power_frame(args.power)))
    if args.water is not None:
        sets.append((f"SET_WATER {args.water}°C",
                     set_water_frame(args.water)))
    if args.air is not None:
        sets.append((f"SET_AIR {args.air}°C", set_air_frame(args.air)))
    if args.hyst is not None:
        sets.append((f"SET_HYST_MODE {args.hyst}",
                     set_hyst_mode_frame(args.hyst)))
    if args.use_level is not None:
        sets.append((f"SET_USE_LEVEL {args.use_level}",
                     set_use_level_frame(args.use_level)))
    if args.pump1 is not None:
        sets.append((f"SET_PUMP1 {args.pump1} time={args.pump1_time}",
                     set_pump1_frame(args.pump1, args.pump1_time)))
    if args.pump2 is not None:
        sets.append((f"SET_PUMP2 {args.pump2}",
                     set_pump2_frame(args.pump2, args.pump2_en_air,
                                     args.pump2_en_water,
                                     args.pump2_air, args.pump2_water)))
    if args.boiler_mode is not None:
        sets.append((f"SET_BOILER_MODE {args.boiler_mode} "
                     f"tOn={args.boiler_t_on} tOff={args.boiler_t_off}",
                     set_boiler_mode_frame(args.boiler_mode,
                                            args.boiler_t_on,
                                            args.boiler_t_off,
                                            args.boiler_en_hydro,
                                            args.boiler_cascade_open_loop)))
    if not sets:
        print("[!] Не указано ни одной SET-команды. См. --help.")
        return False

    sock = connect(args.ip, args.port, args.timeout)
    if sock is None:
        return False
    try:
        if not do_auth(sock, args.serial, args.password,
                       args.dev_type, args.timeout):
            return False

        all_ok = True
        for name, sbytes in sets:
            print()
            rep, ok = send_set(sock, sbytes, name, args.timeout)
            if not ok:
                all_ok = False
                if rep == 3:
                    print("[!] ACCESS_DENIED — нужно AUTH в той же сессии")
                break   # далее слать нет смысла, auth слетела
            time.sleep(0.2)

        if not all_ok:
            print("\n=== ОШИБКА SET ===")
            return False

        print("\n[tcp] ★ SET-команды отправлены и приняты котлом (RES_OK)")

        # Опционально: прочитать live-данные после SET, чтобы подтвердить
        if args.read_after:
            print("\n── повторный GET (проверка) ──")
            time.sleep(1.0)
            get_name = args.get if args.get != "auto" else "mkx_cmd1"
            match = [c for c in GET_CANDIDATES if c[0] == get_name]
            if not match:
                match = GET_CANDIDATES[:1]  # mkx_cmd1
            gbytes = match[0][1]
            gname = match[0][0]
            d = get_boiler_data(sock, gbytes, gname, args.timeout, model)
            if d is not None:
                print_get_result(d, model, args.ip)
        return True
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _fmt_temp(d, field):
    """Форматирует температуру: '24°C' или '— (датчик не подключён)'."""
    val = d.get(field)
    err = d.get(field + "_error")
    if err:
        return f"— ({err})"
    return f"{val}°C"


def print_get_result(d, model, ip):
    print("── Мощность ──")
    print(f"  Ступени котла (data[3:7], ×2→кВт): "
          f"{[v for v in d['power_stages_raw']]} → "
          f"{[round(v,1) for v in d['power_stages_kw']]} кВт")
    if d["power_current_kw"] is not None:
        print(f"  Текущая мощность : {d['power_current_kw']} кВт "
              f"({d['power_current_pct']}% от {model['boiler_kw']} кВт) "
              f"[индекс ступени {d['power_stage_raw']}]")
    else:
        print(f"  Текущая мощность : ??? (индекс {d['power_stage_raw']})")
        if d.get("power_current_note"):
            print(f"    ⚠ {d['power_current_note']}")
    if d["power_setpoint_kw"] is not None:
        print(f"  Уставка мощности : {d['power_setpoint_kw']} кВт "
              f"({d['power_setpoint_pct']}%) "
              f"[индекс уставки {d['power_setpoint_stage_raw']}]")
    else:
        print(f"  Уставка мощности : ??? (индекс {d['power_setpoint_stage_raw']})")
        if d.get("power_setpoint_note"):
            print(f"    ⚠ {d['power_setpoint_note']}")
    print(f"  Доп.: powerCur(индекс)={d.get('power_cur_idx')} "
          f"powerUst(индекс)={d.get('power_ust_idx')}")

    print("\n── Уставки (°C) ──")
    print(f"  вода={d['setp_water']}  воздух={d['setp_air']}  "
          f"вода2/ГВС={d['setp_water2']}  воздух2={d['setp_air2']}")
    print(f"  DHW={d['tdhwUst']}  wf={d['wfUst']}  "
          f"tWarning={d['tWarning']}  погода={d['weathOAir']}°C/"
          f"уст.воды={d['weathWater']}")

    print("\n── Текущие t° (датчики) ──")
    print(f"  подача  = {_fmt_temp(d, 'temp_supply')}")
    print(f"  воздух  = {_fmt_temp(d, 'temp_air')}      "
          f"(помещение, data[21:23])")
    print(f"  улица   = {_fmt_temp(d, 'temp_outdoor')}      "
          f"(внешний датчик, data[23:25])")
    print(f"  вода2   = {_fmt_temp(d, 'temp_water2')}")
    print(f"  воздух2 = {_fmt_temp(d, 'temp_air2')}")

    print("\n── Насосы ──")
    print(f"  Насос 1: {d['pump1']}  (data[33]={d['pump1_state_raw']}; "
          f"time={d['pump1_time']}мин)")
    p2_extra = (f", enAir={d['pump2_en_air']}, enWater={d['pump2_en_water']}"
                if "pump2_en_air" in d else "")
    print(f"  Насос 2: {d['pump2']}  (data[35]={d['pump2_state_raw']}{p2_extra})")

    if d.get("errors"):
        print("\n── ⚠ Ошибки ──")
        for e in d["errors"]:
            print(f"  • {e}")
    if d.get("warnings"):
        print("\n── ⚠ Предупреждения ──")
        for w in d["warnings"]:
            print(f"  • {w}")

    print("\n── Состояния (states data[43:45]) ──")
    st = d.get("states", {})
    st_items = []
    if st.get("externalOff"): st_items.append("externalOff")
    if st.get("enWeather"): st_items.append("погодное регулирование")
    if st.get("enTWarning"): st_items.append("tWarning вкл")
    if st.get("enHydro"): st_items.append("гидрораспределитель")
    if st.get("enDelay"): st_items.append("задержка")
    if st.get("enLevelSensor"): st_items.append("уровневый датчик")
    if st.get("gsmReady"): st_items.append("GSM готов")
    if st.get("standBy"): st_items.append("standBy")
    st_items.append(f"регулирование={st.get('fineRegul','?')}")
    bm = st.get("boilerMode", -1)
    bm_name = {0: "SINGLE", 1: "AUX", 2: "CASCADE_MASTER",
               3: "CASCADE_SLAVE"}.get(bm, f"?{bm}")
    st_items.append(f"режим котла={bm_name}")
    print(f"  states_raw=0x{d.get('states_raw',0):04x} → {', '.join(st_items)}")
    print(f"  outputs_raw=0x{d.get('outputs_raw',0):04x}  "
          f"cascadeCfg_raw=0x{d.get('cascadeCfg_raw',0):04x}  "
          f"modeAux tOn={d.get('modeAux_tOn')}/tOff={d.get('modeAux_tOff')}")

    print("\n── Вентиль (valve data[45:52]) ──")
    print(f"  mode={d.get('valve_mode')} mEnable=0x{d.get('valve_mEnable',0):02x} "
          f"step={d.get('valve_step')} interval={d.get('valve_interval')} "
          f"open={d.get('valve_open')}")

    print("\n── Термостат (data[52:57]) ──")
    print(f"  mode={d.get('therm_mode')} mData=0x{d.get('therm_mData',0):02x} "
          f"air={d.get('therm_air')} water={d.get('therm_water')} "
          f"power={d.get('therm_power')}")

    print(f"\n=== УСПЕХ: live-данные от котла {ip} (минуя облако) ===")


# ─────────────────────────── CLI ─────────────────────────────────

def main():
    ap = argparse.ArgumentParser(
        description="ZOTA SmartSE LAN-клиент (TCP 1977, AUTH + GET + SET)")
    ap.add_argument("--ip", required=True)
    ap.add_argument("--port", type=int, default=1977)
    ap.add_argument("--serial", type=int, required=True)
    ap.add_argument("--password", type=int, required=True)
    ap.add_argument("--dev-type", type=int, default=7,
                    help="SmartSE = 7, MK-X = 24")
    ap.add_argument("--model", default=DEFAULT_MODEL,
                    choices=sorted(MODELS.keys()),
                    help=f"Модель котла (по умолчанию {DEFAULT_MODEL})")
    ap.add_argument("--timeout", type=float, default=5.0)
    ap.add_argument("--get", default="auto",
                    help="'auto' или имя GET-кандидата: "
                         + str([c[0] for c in GET_CANDIDATES]))

    sub = ap.add_subparsers(dest="command", required=True,
                            help="Команда: get | set")

    sub.add_parser("get", help="Прочитать live-данные")

    sp_set = sub.add_parser("set", help="Отправить управляющую команду")
    sp_set.add_argument("--start-stop", choices=("on", "off", "1", "0",
                                                 "true", "false"),
                        help="Включить/выключить котёл")
    sp_set.add_argument("--power", type=int, choices=(0, 1, 2, 3),
                        help="Уставка мощности (ступень 0..3)")
    sp_set.add_argument("--water", type=int,
                        help="Уставка воды °C (30..85)")
    sp_set.add_argument("--air", type=int,
                        help="Уставка воздуха °C (2..35)")
    sp_set.add_argument("--hyst", type=int, choices=(0, 1),
                        help="Hysteresis mode: 0=HARD, 1=SOFT")
    sp_set.add_argument("--use-level", type=int, choices=(0, 1),
                        help="Уровень/датчик: 0/1")
    sp_set.add_argument("--pump1", choices=("on", "off", "auto"),
                        help="Насос 1: on/off/auto")
    sp_set.add_argument("--pump1-time", type=int, default=6,
                        help="Время добега насоса 1 (мин, 1..120; "
                             "по умолчанию 6 — как в приложении ZOTA Net)")
    sp_set.add_argument("--pump2", choices=("on", "off", "dhw", "ch"),
                        help="Насос 2: on/off/dhw/ch")
    sp_set.add_argument("--pump2-en-air", dest="pump2_en_air",
                        action=argparse.BooleanOptionalAction, default=True,
                        help="Насос 2: порог по воздуху (по умолчанию вкл, "
                             "как в приложении; --no-pump2-en-air для выкл)")
    sp_set.add_argument("--pump2-en-water", dest="pump2_en_water",
                        action=argparse.BooleanOptionalAction, default=True,
                        help="Насос 2: порог по воде (по умолчанию вкл; "
                             "--no-pump2-en-water для выкл)")
    sp_set.add_argument("--pump2-air", type=int, default=25,
                        help="Насос 2: порог воздуха °C (по умолчанию 25, "
                             "как в приложении)")
    sp_set.add_argument("--pump2-water", type=int, default=75,
                        help="Насос 2: порог воды °C (по умолчанию 75, "
                             "как в приложении)")
    sp_set.add_argument("--boiler-mode",
                        choices=("single", "aux", "cascade_master",
                                 "cascade_slave"),
                        help="Режим котла")
    sp_set.add_argument("--boiler-t-on", type=int, default=60,
                        help="Режим котла: температура включения °C")
    sp_set.add_argument("--boiler-t-off", type=int, default=75,
                        help="Режим котла: температура выключения °C")
    sp_set.add_argument("--boiler-en-hydro", action="store_true",
                        help="Режим котла: гидрораспределитель")
    sp_set.add_argument("--boiler-cascade-open-loop", action="store_true",
                        help="Режим котла: каскад OPEN_LOOP")
    sp_set.add_argument("--read-after", action="store_true",
                        help="После SET выполнить GET и показать live-данные")

    args = ap.parse_args()

    model = dict(MODELS[args.model])
    model["name"] = args.model

    print("=== ZOTA SmartSE LAN-клиент (v5 GET+SET) ===")
    print(f"   serial={args.serial}  password={args.password}  "
          f"dev_type={args.dev_type}  model={args.model}  cmd={args.command}")
    if args.command == "get":
        print(f"   get={args.get}\n")
        ok = cmd_get(args, model)
    elif args.command == "set":
        print(f"   ступени: {model['stages']} (макс {model['boiler_kw']} кВт)\n")
        ok = cmd_set(args, model)
    else:
        print(f"[!] Неизвестная команда: {args.command}")
        ok = False

    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
