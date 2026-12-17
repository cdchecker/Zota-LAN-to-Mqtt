#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ZOTA SmartSE → MQTT bridge для Wirenboard.

Читает live-данные котла по TCP 1977 (zota_lan_client) и публикует их
в локальный MQTT-брокер в конвенции Wirenboard (/devices/<id>/controls/...).
Подписывается на /on топики и шлёт SET-команды котлу.

Запуск: см. /home/z/my-project/download/zota-bridge/README_mqtt.md
Все параметры берёт из env (см. zota-mqtt-bridge.env) или CLI-флагов.

Зависимости: paho-mqtt >= 2.0, zota_lan_client.py рядом.
"""
import argparse
import json
import logging
import os
import signal
import socket
import ssl
import sys
import threading
import time
from dataclasses import dataclass, field, fields
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import paho.mqtt.client as mqtt
except ImportError:
    print("ERROR: paho-mqtt не установлен. Установи: pip install paho-mqtt",
          file=sys.stderr)
    sys.exit(1)

# zota_lan_client.py лежит рядом
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
import zota_lan_client as z  # noqa: E402

# Подавляем отладочные print() сетевых функций клиента — bridge пишет
# свой лог через logging.VERBOSE = False
z.VERBOSE = False


# ─────────────────────────── конфиг ──────────────────────────────────
#
# ЕДИНЫЙ источник дефолтов — @dataclass Cfg. Имя env-вариабла, из которого
# поле читается, задаётся в metadata["env"]. cfg_from_env() итерирует поля
# и парсит по типу, поэтому значения НЕ дублируются нигде, кроме как здесь.

@dataclass
class Cfg:
    # Котёл (TCP)
    boiler_ip: str = field(default="192.168.1.50", metadata={"env": "ZOTA_BOILER_IP"})
    boiler_port: int = field(default=1977, metadata={"env": "ZOTA_BOILER_PORT"})
    serial: int = field(default=111111, metadata={"env": "ZOTA_SERIAL"})
    password: int = field(default=123456, metadata={"env": "ZOTA_PASSWORD"})
    dev_type: int = field(default=7, metadata={"env": "ZOTA_DEV_TYPE"})  # SmartSE=7, MK-X=24
    model: str = field(default="smartse15", metadata={"env": "ZOTA_MODEL"})
    timeout: float = field(default=5.0, metadata={"env": "ZOTA_TIMEOUT"})
    poll_interval: float = field(default=10.0, metadata={"env": "ZOTA_POLL_INTERVAL"})
    # MQTT
    mqtt_host: str = field(default="127.0.0.1", metadata={"env": "MQTT_HOST"})
    mqtt_port: int = field(default=1883, metadata={"env": "MQTT_PORT"})
    mqtt_user: str = field(default="", metadata={"env": "MQTT_USER"})
    mqtt_password: str = field(default="", metadata={"env": "MQTT_PASSWORD"})
    mqtt_client_id: str = field(default="zota-bridge", metadata={"env": "MQTT_CLIENT_ID"})
    mqtt_keepalive: int = field(default=60, metadata={"env": "MQTT_KEEPALIVE"})
    mqtt_tls: bool = field(default=False, metadata={"env": "MQTT_TLS"})
    mqtt_tls_cafile: str = field(default="", metadata={"env": "MQTT_TLS_CAFILE"})
    mqtt_tls_insecure: bool = field(default=False, metadata={"env": "MQTT_TLS_INSECURE"})
    # Wirenboard device id
    wb_device_id: str = field(default="zota_smartse", metadata={"env": "WB_DEVICE_ID"})
    wb_device_name: str = field(default="ZOTA SmartSE (котёл)", metadata={"env": "WB_DEVICE_NAME"})
    # Надёжность
    reconnect_delay: float = field(default=15.0, metadata={"env": "RECONNECT_DELAY"})
    retry_boiler_attempts: int = field(default=3, metadata={"env": "RETRY_BOILER_ATTEMPTS"})
    set_read_after: bool = field(default=True, metadata={"env": "SET_READ_AFTER"})
    set_retry_after: float = field(default=2.0, metadata={"env": "SET_RETRY_AFTER"})
    verbose: bool = field(default=False, metadata={"env": "VERBOSE"})


# Парсеры значений env по типу поля dataclass. Возвращают дефолт при ошибке.
def _env_to_str(v: str, d):
    return v if v != "" else d


def _env_to_int(v: str, d):
    try:
        return int(v)
    except (TypeError, ValueError):
        return d


def _env_to_float(v: str, d):
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def _env_to_bool(v: str, d):
    return v.strip().lower() in ("1", "true", "yes", "on", "y")


_PARSERS = {
    str: _env_to_str,
    int: _env_to_int,
    float: _env_to_float,
    bool: _env_to_bool,
}


def cfg_from_env(env: Optional[Dict[str, str]] = None) -> Cfg:
    """Собрать Cfg из env. Дефолты и имена env-вариаблов берутся прямо
    из @dataclass Cfg (metadata["env"]), поэтому дублирования нет."""
    e = env if env is not None else os.environ
    kw = {}
    for f in fields(Cfg):
        env_name = f.metadata["env"]
        raw = e.get(env_name)
        if raw is None:
            continue  # env не задан → оставляем dataclass-дефолт
        parser = _PARSERS.get(f.type if isinstance(f.type, type) else type(f.default))
        # f.type может быть строкой при from __future__ import annotations,
        # поэтому парсер выбираем по типу дефолта как запасной путь.
        if parser is None:
            parser = _PARSERS.get(type(f.default))
        kw[f.name] = parser(raw, f.default)
    return Cfg(**kw)


def cfg_from_args(cfg: Cfg, args) -> Cfg:
    """Перекрыть env значениями из CLI-флагов (если заданы)."""
    def _o(cli_val, env_val):
        return cli_val if cli_val is not None else env_val
    cfg.boiler_ip = _o(args.boiler_ip, cfg.boiler_ip)
    cfg.boiler_port = _o(args.boiler_port, cfg.boiler_port)
    cfg.serial = _o(args.serial, cfg.serial)
    cfg.password = _o(args.password, cfg.password)
    cfg.dev_type = _o(args.dev_type, cfg.dev_type)
    cfg.model = _o(args.model, cfg.model)
    cfg.timeout = _o(args.timeout, cfg.timeout)
    cfg.poll_interval = _o(args.poll_interval, cfg.poll_interval)
    cfg.mqtt_host = _o(args.mqtt_host, cfg.mqtt_host)
    cfg.mqtt_port = _o(args.mqtt_port, cfg.mqtt_port)
    cfg.mqtt_user = _o(args.mqtt_user, cfg.mqtt_user)
    cfg.mqtt_password = _o(args.mqtt_password, cfg.mqtt_password)
    cfg.mqtt_client_id = _o(args.mqtt_client_id, cfg.mqtt_client_id)
    cfg.wb_device_id = _o(args.wb_device_id, cfg.wb_device_id)
    cfg.wb_device_name = _o(args.wb_device_name, cfg.wb_device_name)
    cfg.verbose = args.verbose or cfg.verbose
    return cfg


# ─────────────────────────── логирование ─────────────────────────────

def setup_logging(verbose: bool = False) -> logging.Logger:
    log = logging.getLogger("zota-bridge")
    if log.handlers:
        return log
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = "%(asctime)s [%(levelname)s] %(message)s"
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(logging.Formatter(fmt))
    log.addHandler(h)
    log.propagate = False
    return log


log = setup_logging()


# ─────────────────────────── контрольные точки Wirenboard ──────────────
#
# Карта: control_name → (wb_type, units, readonly, min, max, step, order)
# readonly=True → только телеметрия (публикуется значение).
# readonly=False → writable: bridge подписывается на /on топик и шлёт SET.
#
# Типы WB: temperature, relstate, switch, range, value, text, alarm
# Подробнее: https://github.com/wirenboard/wb-mqttadm

@dataclass
class Control:
    name: str
    wb_type: str            # temperature, relstate, switch, range, value, text
    title: str
    units: str = ""         # "°C", "кВт", "%", "мин"
    readonly: bool = True
    min: Optional[float] = None
    max: Optional[float] = None
    step: Optional[float] = None
    # hidden=True — контрол опубликован и работает (телеметрия/SET), но
    # скрыт из веб-интерфейса WB (поле meta.hidden по конвенции 2024).
    # Удобно для отладочных/технических контролов (errors_raw, raw_len, …).
    hidden: bool = False
    order: int = 0
    # Для writable: функция(value)->set_frame_bytes
    setter: Optional[Callable[[Any], Tuple[str, bytes]]] = None
    # Список допустимых значений (для switch с непрямыми мапами)
    enum: Optional[List[str]] = None


# ── Телеметрия (readonly) ──
TELEMETRY_CONTROLS: List[Control] = [
    Control("connected", "switch", "Связь с котлом",
            readonly=True, order=0),
    Control("last_update", "text", "Последнее обновление",
            readonly=True, order=1),
    Control("power_current", "value", "Текущая мощность", "кВт",
            readonly=True, order=10),
    Control("power_current_pct", "value", "Текущая мощность", "%",
            readonly=True, order=11),
    Control("power_setpoint", "value", "Уставка мощности", "кВт",
            readonly=True, order=12),
    Control("power_stage", "value", "Индекс ступени", "",
            readonly=True, order=13),
    Control("power_stage_set", "range", "Уставка ступени (индекс)", "",
            readonly=False, min=0, max=3, step=1, order=14),
    Control("power_stages_kw", "text", "Ступени (кВт)", "",
            readonly=True, order=15, hidden=True),                        
    Control("temp_air", "temperature", "Воздух (помещение)", "°C",
            readonly=True, order=21, hidden=False),
    Control("temp_outdoor", "temperature", "Улица", "°C",
            readonly=True, order=22, hidden=False),
    Control("temp_water2", "temperature", "Вода 2", "°C",
            readonly=True, order=23),
    Control("temp_air2", "temperature", "Воздух 2", "°C",
            readonly=True, order=24),
    Control("temp_supply_error", "text", "Ошибка датчика подачи", "",
            readonly=True, order=25),
    Control("temp_air_error", "text", "Ошибка датчика воздуха", "",
            readonly=True, order=26),
    Control("temp_outdoor_error", "text", "Ошибка датчика улицы", "",
            readonly=True, order=27),
    Control("temp_supply", "temperature", "Подача", "°C",
            readonly=True, order=29, hidden=False),
    Control("setp_water", "range", "Уставка воды", "°C",
            readonly=False, min=30, max=85, step=1, order=30, hidden=False),
    Control("setp_air", "range", "Уставка воздуха", "°C",
            readonly=False, min=2, max=35, step=1, order=31),
    Control("setp_water2", "range", "Уставка ГВС", "°C",
            readonly=False, min=20, max=85, step=1, order=32),
    Control("setp_air2", "range", "Уставка воздуха 2", "°C",
            readonly=False, min=2, max=35, step=1, order=33),                                                
    Control("pump1", "switch", "Насос 1", "",
            readonly=False, order=50),
    Control("pump1_state", "switch", "Насос 1 (работает)", "",
            readonly=True, order=51),
    Control("pump1_mode", "text", "Насос 1 (режим)", "",
            readonly=True, order=51.5),
    Control("pump1_time", "range", "Насос 1 таймаут отключения", "мин",
            readonly=False, min=1, max=120, step=1, order=52),
    Control("pump2", "switch", "Насос 2", "",
            readonly=False, order=55),
    Control("pump2_state", "switch", "Насос 2 (работает)", "",
            readonly=True, order=56),
    Control("pump2_mode", "text", "Насос 2 (режим)", "",
            readonly=True, order=56.5),
    Control("pump2_en_air", "switch", "Насос 2: воздух", "",
            readonly=True, order=57),
    Control("pump2_en_water", "switch", "Насос 2: вода", "",
            readonly=True, order=58),
    Control("errors", "text", "Ошибки", "",
            readonly=True, order=60),
    Control("warnings", "text", "Предупреждения", "",
            readonly=True, order=61),
    Control("errors_raw", "text", "Ошибки (raw hex)", "",
            readonly=True, order=62),
    Control("states_en_weather", "switch", "Погодное регулирование", "",
            readonly=True, order=70),
    Control("states_en_twarning", "switch", "Порог tWarning вкл", "",
            readonly=True, order=71, hidden=True),
    Control("states_boiler_mode", "text", "Режим котла", "",
            readonly=True, order=72),
    Control("states_gsm_ready", "switch", "GSM готов", "",
            readonly=True, order=73),
    Control("states_standby", "switch", "Standby", "",
            readonly=True, order=74),
    Control("valve_step", "value", "Клапан step", "",
            readonly=True, order=80, hidden=True),
    Control("valve_interval", "value", "Клапан переодичность", "с",
            readonly=True, order=81, hidden=True),
    Control("valve_open", "value", "Клапан включение", "",
            readonly=True, order=82, hidden=True),
    Control("therm_mode", "value", "Термостат mode", "",
            readonly=True, order=85, hidden=True),
    Control("raw_len", "value", "Длина data-блока", "байт",
            readonly=True, order=99, hidden=True),
]

# ─────────────────────────── bridge ───────────────────────────────────

# Нормализация значения switch-контрола, пришедшего из MQTT/Wirenboard UI.
# UI шлёт "1"/"0" или "true"/"false" (тип switch), но сетевые фреймы котла
# ждут "on"/"off"/"auto". Принимаем любой разумный формат и возвращаем
# каноническое значение из `allowed` либо None.
_SWITCH_TRUE = {"1", "true", "yes", "on", "вкл", "y"}
_SWITCH_FALSE = {"0", "false", "no", "off", "выкл", "n"}


def _norm_switch(payload, allowed):
    """allowed — кортеж допустимых канонических значений, например
    ("on","off") или ("on","off","auto"). Возвращает каноническое значение
    из allowed, либо None, если payload не распознан."""
    if payload is None:
        return None
    v = str(payload).strip().lower()
    if not v:
        return None
    if v in allowed:
        return v
    # bool-семантика: 1/true/yes → "on", 0/false/no → "off"
    if v in _SWITCH_TRUE and "on" in allowed:
        return "on"
    if v in _SWITCH_FALSE and "off" in allowed:
        return "off"
    if v == "auto" and "auto" in allowed:
        return "auto"
    return None


class ZotaBridge:
    def __init__(self, cfg: Cfg):
        self.cfg = cfg
        self.dev = cfg.wb_device_id
        self.dev_name = cfg.wb_device_name
        self.model = dict(z.MODELS.get(cfg.model, z.MODELS["smartse15"]))
        self.model["name"] = cfg.model
        self.client: Optional[mqtt.Client] = None
        self._stop = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()      # сериализация доступа к котлу
        self._sock: Optional[socket.socket] = None
        self._last_data: Optional[dict] = None
#        self._published_meta = False
        self._stopped = False
        # Очередь SET-команд, поступивших из MQTT
        self._set_queue: List[Tuple[str, str]] = []
        self._set_lock = threading.Lock()

    # ── MQTT-топики Wirenboard ──
    def _ctrl_topic(self, name: str) -> str:
        return f"/devices/{self.dev}/controls/{name}"

    def _meta_topic(self, name: str, key: str) -> str:
        return f"/devices/{self.dev}/controls/{name}/meta/{key}"

    def _on_topic(self, name: str) -> str:
        return f"/devices/{self.dev}/controls/{name}/on"

    # ── Подключение к MQTT-брокеру ──
    def mqtt_connect(self) -> bool:
        try:
            c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                            client_id=self.cfg.mqtt_client_id)
        except AttributeError:
            # paho-mqtt 1.x fallback
            c = mqtt.Client(client_id=self.cfg.mqtt_client_id)

        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message

        if self.cfg.mqtt_user:
            c.username_pw_set(self.cfg.mqtt_user,
                              self.cfg.mqtt_password or None)

        if self.cfg.mqtt_tls:
            try:
                c.tls_set(ca_certs=self.cfg.mqtt_tls_cafile or None)
                c.tls_insecure_set(self.cfg.mqtt_tls_insecure)
            except Exception as e:
                log.warning(f"TLS init не удалось: {e}")

        c.reconnect_delay_set(min_delay=1, max_delay=int(self.cfg.reconnect_delay))

        log.info(f"Подключаюсь к MQTT {self.cfg.mqtt_host}:{self.cfg.mqtt_port} "
                f"client_id={self.cfg.mqtt_client_id}")
        # Назначаем self.client ДО connect: on_connect пыхмочет синхронно
        # (в тестах с MockMqtt) и сразу публикует метаданные через self.client.
        self.client = c
        try:
            c.connect(self.cfg.mqtt_host, self.cfg.mqtt_port,
                      keepalive=self.cfg.mqtt_keepalive)
        except Exception as e:
            log.error(f"Не удалось подключиться к MQTT: {e}")
            self.client = None
            return False

        c.loop_start()
        return True

    def _on_connect(self, c, userdata, *args):
        # paho v2: (c, userdata, flags, reason_code, properties)  → args=(flags,rc,props)
        # paho v1: (c, userdata, flags, rc)                         → args=(flags,rc)
        rc = args[1] if len(args) >= 2 else args[0]
        if rc == 0:
            log.info("✓ MQTT подключён")
            self._publish_device_meta()
            self._subscribe_writable()
        else:
            log.error(f"MQTT connect rc={rc}")

    def _on_disconnect(self, c, userdata, *args):
        # paho v2: (c, userdata, flags, reason_code, properties)  → args=(flags,rc,props)
        # paho v1: (c, userdata, rc)                              → args=(rc,)
        rc = args[1] if len(args) >= 2 else args[0]
        if rc != 0:
            log.warning(f"MQTT разрыв (rc={rc}), paho переподключит автоматически")
        else:
            log.info("MQTT отключён")

   #  ── Метаданные устройства (publish once) ──
    def _publish_device_meta(self):
   #     if self._published_meta:
   #        return
        # ── Устройство: /devices/<id>/meta (JSON, конвенция 2024) ──
        # title — объект {ru, en}; веб-интерфейс берёт название отсюда.
        dev_meta = {
            "title": {"ru": self.dev_name, "en": self.dev_name},
            "driver": "zota_mqtt_bridge",
        }
        self._publish_retained(f"/devices/{self.dev}/meta",
                                json.dumps(dev_meta, ensure_ascii=False))
        # Legacy: /devices/<id>/meta/name (plain string) — для старого ПО.
        self._publish_retained(f"/devices/{self.dev}/meta/name", self.dev_name)
        self._publish_retained(self._ctrl_topic(""), self.dev_name)

        for ctl in TELEMETRY_CONTROLS:
            # ── Контрол: /devices/<id>/controls/<name>/meta (JSON, 2024) ──
            # Веб-интерфейс Wirenboard >=2024 читает именно этот JSON; ключ
            # title — объект {"ru": ..., "en": ...}. Без него UI показывает
            # имя контрола (ASCII id) вместо русского названия.
            meta = {
                "type": ctl.wb_type,
                "readonly": bool(ctl.readonly),
                "order": int(ctl.order),
            }
            if ctl.title:
                meta["title"] = {"ru": ctl.title, "en": ctl.title}
            if ctl.units:
                meta["units"] = ctl.units
            if ctl.min is not None:
                meta["min"] = ctl.min
            if ctl.max is not None:
                meta["max"] = ctl.max
            # Конвенция 2024 использует "precision", не "step". Публикуем
            # оба: precision для нового UI, step — legacy.
            if ctl.step is not None:
                meta["precision"] = ctl.step
            if ctl.enum:
                meta["enum"] = ctl.enum
            if ctl.hidden:
                meta["hidden"] = True
            self._publish_retained(
                f"/devices/{self.dev}/controls/{ctl.name}/meta",
                json.dumps(meta, ensure_ascii=False))

            # ── Legacy подтопики (для старого ПО/обратной совместимости) ──
            self._publish_retained(self._meta_topic(ctl.name, "type"),
                                    ctl.wb_type)
            if ctl.title:
                self._publish_retained(self._meta_topic(ctl.name, "title"),
                                        ctl.title)
            if ctl.units:
                self._publish_retained(self._meta_topic(ctl.name, "units"),
                                        ctl.units)
            self._publish_retained(self._meta_topic(ctl.name, "readonly"),
                                    "1" if ctl.readonly else "0")
            if ctl.min is not None:
                self._publish_retained(self._meta_topic(ctl.name, "min"),
                                        str(int(ctl.min)))
            if ctl.max is not None:
                self._publish_retained(self._meta_topic(ctl.name, "max"),
                                        str(int(ctl.max)))
            if ctl.step is not None:
                self._publish_retained(self._meta_topic(ctl.name, "step"),
                                        str(int(ctl.step)))
            self._publish_retained(self._meta_topic(ctl.name, "order"),
                                    str(ctl.order))
                       if ctl.hidden:
            self._publish_retained(self._meta_topic(ctl.name, "hidden"),
                                        "1")
#        self._published_meta = True
        log.debug("Метаданные устройства опубликованы (retained, JSON+legacy)")

    def _subscribe_writable(self):
        if self.client is None:
            return
        for ctl in TELEMETRY_CONTROLS:
            if not ctl.readonly:
                t = self._on_topic(ctl.name)
                self.client.subscribe(t)
                log.debug(f"Подписка на writable: {t}")

    # ── Обработка входящих SET-команд из MQTT ──
    def _on_message(self, c, userdata, msg):
        topic = msg.topic
        try:
            payload = msg.payload.decode("utf-8", "replace").strip()
        except Exception:
            payload = ""
        # Контрольная точка /on: определяем имя по топику
        # /devices/<id>/controls/<name>/on
        parts = topic.split("/")
        if len(parts) >= 6 and parts[5] == "on":
            ctrl_name = parts[4]
        else:
            log.warning(f"Неизвестный топик {topic}")
            return
        log.info(f"◀ MQTT SET: {ctrl_name} = {payload!r}")
        with self._set_lock:
            self._set_queue.append((ctrl_name, payload))
        # Обрабатываем очередь в рабочем потоке, чтобы не блокировать loop

    def _drain_set_queue(self):
        """Обрабатывает все накопленные SET-команды. Вызывать из poll-loop."""
        with self._set_lock:
            queue = self._set_queue[:]
            self._set_queue.clear()
        for ctrl_name, payload in queue:
            ok = self._apply_set(ctrl_name, payload)
            if not ok:
                log.warning(f"SET {ctrl_name}={payload!r} отклонён")

    # ── Маппинг control → set_frame ──
    def _build_set(self, ctrl_name: str, payload: str) -> Optional[Tuple[str, bytes]]:
        """Возвращает (cmd_name, set_frame_bytes) или None при ошибке."""
        try:
            def _intval():
                v = int(round(float(payload)))
                return v
            if ctrl_name == "setp_water":
                v = _intval()
                if not (30 <= v <= 85):
                    raise ValueError(f"вода {v} вне 30..85")
                return ("SET_WATER", z.set_water_frame(v))
            if ctrl_name == "setp_air":
                v = _intval()
                if not (2 <= v <= 35):
                    raise ValueError(f"воздух {v} вне 2..35")
                return ("SET_AIR", z.set_air_frame(v))
            if ctrl_name == "setp_water2":
                v = _intval()
                if not (20 <= v <= 85):
                    raise ValueError(f"ГВС {v} вне 20..85")
                # Котёл использует команду SET_WATER для вода2? Нет — tcHuUst
                # это отдельное поле, но в протоколе ZOTA для SmartSE
                # tcHuUst = water2 меняется той же SET_WATER? Проверено: нет,
                # есть отдельная команда. Используем SET_WATER как самое близкое,
                # но помечаем как experimental. См. README.
                return ("SET_WATER2(exp)", z.set_water_frame(v))
            if ctrl_name == "setp_air2":
                v = _intval()
                if not (2 <= v <= 35):
                    raise ValueError(f"воздух2 {v} вне 2..35")
                return ("SET_AIR2(exp)", z.set_air_frame(v))
            if ctrl_name == "power_stage_set":
                v = _intval()
                if not (0 <= v <= 3):
                    raise ValueError(f"ступень {v} вне 0..3")
                return ("SET_POWER", z.set_power_frame(v))
            if ctrl_name == "pump1":
                m = _norm_switch(payload, ("on", "off", "auto"))
                if m is None:
                    raise ValueError(
                        f"pump1 {payload!r} не on/off/auto (или 1/0)")
                # Время добега: берём из последнего data, иначе 6
                t = 6
                if self._last_data and "pump1_time" in self._last_data:
                    t = self._last_data.get("pump1_time") or 6
                return ("SET_PUMP1", z.set_pump1_frame(m, t))
            if ctrl_name == "pump1_time":
                v = _intval()
                if not (1 <= v <= 120):
                    raise ValueError(f"pump1_time {v} вне 1..120")
                # Сохраняем текущий режим насоса 1
                cur = "auto"
                if self._last_data and "pump1_state_raw" in self._last_data:
                    r = self._last_data["pump1_state_raw"]
                    cur = {0: "auto", 1: "on", 2: "off"}.get(r, "auto")
                return ("SET_PUMP1", z.set_pump1_frame(cur, v))
            if ctrl_name == "pump2":
                m = _norm_switch(payload, ("on", "off"))
                if m is None:
                    raise ValueError(
                        f"pump2 {payload!r} не on/off (или 1/0)")
                # Сохраняем текущие en_air/en_water, air/water из data
                d = self._last_data or {}
                en_air = d.get("pump2_en_air", True)
                en_water = d.get("pump2_en_water", True)
                air = d.get("setp_air2", 25) or 25
                water = d.get("setp_water2", 75) or 75
                return ("SET_PUMP2", z.set_pump2_frame(m, en_air, en_water,
                                                      air, water))
            log.warning(f"Нет setter для control {ctrl_name}")
            return None
        except ValueError as e:
            log.warning(f"Невалидное значение для {ctrl_name}: {e}")
            return None
        except Exception as e:
            log.exception(f"Ошибка построения SET для {ctrl_name}: {e}")
            return None

    def _apply_set(self, ctrl_name: str, payload: str) -> bool:
        built = self._build_set(ctrl_name, payload)
        if built is None:
            return False
        cmd_name, sbytes = built
        with self._lock:
            ok = self._send_set_locked(cmd_name, sbytes)
        if ok and self.cfg.set_read_after:
            time.sleep(self.cfg.set_retry_after)
            with self._lock:
                d = self._fetch_one()
                if d:
                    self._last_data = d
                    self._publish_telemetry(d)
        return ok

    # ── Сетевой обмен с котлом (под блокировкой) ──
    def _connect_boiler(self) -> Optional[socket.socket]:
        attempts = max(1, self.cfg.retry_boiler_attempts)
        for n in range(attempts):
            sock = z.connect(self.cfg.boiler_ip, self.cfg.boiler_port,
                             self.cfg.timeout)
            if sock is None:
                log.warning(f"TCP connect попытка {n+1}/{attempts} не удалась")
                time.sleep(1.0)
                continue
            if not z.do_auth(sock, self.cfg.serial, self.cfg.password,
                            self.cfg.dev_type, self.cfg.timeout):
                log.warning(f"AUTH попытка {n+1}/{attempts} отклонена")
                try:
                    sock.close()
                except OSError:
                    pass
                time.sleep(1.0)
                continue
            return sock
        return None

    def _fetch_one(self) -> Optional[dict]:
        """Одна попытка: подключиться → AUTH → GET → распарсить. Закрывает сокет."""
        sock = self._connect_boiler()
        if sock is None:
            return None
        try:
            for gname, gbytes in z.GET_CANDIDATES:
                d = z.get_boiler_data(sock, gbytes, gname,
                                     self.cfg.timeout, self.model)
                if d is not None:
                    return d
            return None
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _send_set_locked(self, cmd_name: str, sbytes: bytes) -> bool:
        """Отправить SET, переподключаясь при необходимости. Уже под _lock."""
        sock = self._connect_boiler()
        if sock is None:
            return False
        try:
            rep, ok = z.send_set(sock, sbytes, cmd_name, self.cfg.timeout)
            if not ok:
                log.warning(f"SET {cmd_name} отклонён котлом (rep={rep})")
                return False
            log.info(f"✓ SET {cmd_name} принят котлом")
            return True
        finally:
            try:
                sock.close()
            except OSError:
                pass

    # ── Цикл опроса ──
    def _poll_loop(self):
        log.info(f"Poll-loop запущен (интервал {self.cfg.poll_interval}с)")
        poll_n = 0
        ok_n = 0
        last_sig = None   # последняя «сигнатура» ключевых значений
        # Heartbeat: раз в N успешных опросов шлём короткую сводку, даже если
        # значения не менялись (видно в journalctl, что bridge жив).
        HEARTBEAT_EVERY = 30
        # Страховка meta: переопубликовываем /meta раз в N успешных опросов.
        # На случай, если mosquitto перезапустился БЕЗ разрыва TCP-сессии
        # моста (тогда paho не вызовет _on_connect заново, retained-meta
        # теряется, а мост об этом не знает). ~5 мин при poll_interval=10с.
        META_REFRESH_EVERY = 30
        last_meta_refresh = 0
        while not self._stop.is_set():
            t0 = time.time()
            # 1) Обработать накопленные SET-команды из MQTT
            self._drain_set_queue()
            # 2) Опросить котёл
            with self._lock:
                d = self._fetch_one()
            poll_n += 1
            if d is not None:
                ok_n += 1
                self._last_data = d
                self._publish_telemetry(d)
                self._publish_connected(True)
                # Сигнатура ключевых значений для детекта изменений.
                # temp_supply может быть None (NoTSensor) — кодируем как "—".
                sup = d.get("temp_supply")
                pw = d.get("power_current_kw")
                p1 = d.get("pump1")
                p2 = d.get("pump2")
                errs = d.get("errors") or []
                warns = d.get("warnings") or []
                sig = (sup, pw, p1, p2, tuple(errs), tuple(warns))
                is_heartbeat = (poll_n % HEARTBEAT_EVERY == 0)
                if sig != last_sig or is_heartbeat:
                    sup_s = f"{sup}°C" if sup is not None else "нет датчика"
                    pw_s = f"{pw}кВт" if pw is not None else "?"
                    p1_s = p1 or "?"
                    p2_s = p2 or "?"
                    err_s = ("; ".join(errs)) if errs else "нет"
                    tag = " (heartbeat)" if is_heartbeat else ""
                    log.info(f"опрос #{poll_n} ✓ подача={sup_s} мощн={pw_s} "
                            f"насос1={p1_s} насос2={p2_s} ошибки={err_s} "
                            f"(ok={ok_n}/{poll_n}){tag}")
                    last_sig = sig
                # Страховка: периодическая переопубликация meta. Дёшево
                # (42 топика retained), но гарантирует что виджет в WB UI
                # не пропадёт после рестарта mosquitto/wb-rules.
                if ok_n - last_meta_refresh >= META_REFRESH_EVERY:
                    self._publish_device_meta()
                    last_meta_refresh = ok_n    
            else:
                log.warning(f"опрос #{poll_n} ✗ котёл не ответил "
                           f"(ok={ok_n}/{poll_n})")
                self._publish_connected(False)
            # 3) Подождать до следующего цикла
            elapsed = time.time() - t0
            wait = max(0.5, self.cfg.poll_interval - elapsed)
            self._stop.wait(wait)

    # ── Публикация телеметрии ──
    def _publish_connected(self, ok: bool):
        self._publish(self._ctrl_topic("connected"), "1" if ok else "0")

    def _publish_telemetry(self, d: dict):
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        self._publish(self._ctrl_topic("last_update"), ts)
        pub = self._publish

        def _num(name, val, fmt=None):
            if val is None:
                return
            if isinstance(val, float) and fmt:
                val = round(val, fmt)
            pub(self._ctrl_topic(name), str(val))

        # Мощность
        _num("power_current", d.get("power_current_kw"), 1)
        _num("power_current_pct", d.get("power_current_pct"), 1)
        _num("power_setpoint", d.get("power_setpoint_kw"), 1)
        _num("power_stage", d.get("power_stage_raw"))
        stages = d.get("power_stages_kw")
        if stages is not None:
            pub(self._ctrl_topic("power_stages_kw"),
                json.dumps([round(v, 1) for v in stages]))

        # Температуры (с обработкой ошибок датчиков)
        for f in ("temp_supply", "temp_air", "temp_outdoor",
                  "temp_water2", "temp_air2"):
            val = d.get(f)
            if val is None:
                err = d.get(f + "_error")
                if err:
                    pub(self._ctrl_topic(f + "_error"), err)
            else:
                pub(self._ctrl_topic(f), str(val))

        # Уставки (телеметрия — отражение того, что котёл шлёт)
        for f in ("setp_water", "setp_air", "setp_water2", "setp_air2"):
            _num(f, d.get(f))

        # Насосы
        # pump1_state_raw: 0=AUTO, 1=ON(работает), 2=OFF(остановлен)
        # pump2_state_raw: 0=ON, 1=OFF, 2=DHW, 3=CH
        # Wirenboard type=switch ожидает "1"/"0" (bool), НЕ текст "on"/"off".
        # Поэтому состояние «работает/остановлен» публикуем как 1/0 в switch,
        # а режим (auto/dhw/ch) — отдельным text-контролем *_mode.
        p1 = d.get("pump1_state_raw")
        if p1 is not None:
            p1_on = d.get("pump1_on")
            # pump1_state — реально крутится прямо сейчас (1/0)
            pub(self._ctrl_topic("pump1_state"),
                "1" if p1_on else "0")
            pub(self._ctrl_topic("pump1_mode"),
                {0: "auto", 1: "on", 2: "off"}.get(p1, str(p1)))
            # pump1 (команда, writable) — синхронизируем с реальным режимом,
            # чтобы WB UI показывал актуальное состояние свитча, а не
            # устаревшее значение пользователя. AUTO(0) показываем как
            # реальную работу (pump1_on), т.к. в AUTO котёл сам решает.
            p1_cmd = "1" if (p1 == 1 or (p1 == 0 and p1_on)) else "0"
            pub(self._ctrl_topic("pump1"), p1_cmd)
        _num("pump1_time", d.get("pump1_time"))
        p2 = d.get("pump2_state_raw")
        if p2 is not None:
            p2_on = d.get("pump2_on")
            pub(self._ctrl_topic("pump2_state"),
                "1" if p2_on else "0")
            pub(self._ctrl_topic("pump2_mode"),
                {0: "on", 1: "off", 2: "dhw", 3: "ch"}.get(p2, str(p2)))
            # pump2 (команда, writable) — синхронизируем. ON(0)/DHW(2)/CH(3)
            # → "1" (работает), OFF(1) → "0".
            p2_cmd = "0" if p2 == 1 else "1"
            pub(self._ctrl_topic("pump2"), p2_cmd)
        pub(self._ctrl_topic("pump2_en_air"),
            "1" if d.get("pump2_en_air") else "0")
        pub(self._ctrl_topic("pump2_en_water"),
            "1" if d.get("pump2_en_water") else "0")

        # Ошибки / предупреждения
        errs = d.get("errors") or []
        warns = d.get("warnings") or []
        pub(self._ctrl_topic("errors"),
            "; ".join(errs) if errs else "нет")
        pub(self._ctrl_topic("warnings"),
            "; ".join(warns) if warns else "нет")
        er = d.get("errors_raw")
        if er is not None:
            pub(self._ctrl_topic("errors_raw"), f"0x{er:04x}")

        # States
        st = d.get("states") or {}
        pub(self._ctrl_topic("states_en_weather"),
            "1" if st.get("enWeather") else "0")
        pub(self._ctrl_topic("states_en_twarning"),
            "1" if st.get("enTWarning") else "0")
        pub(self._ctrl_topic("states_gsm_ready"),
            "1" if st.get("gsmReady") else "0")
        pub(self._ctrl_topic("states_standby"),
            "1" if st.get("standBy") else "0")
        bm = st.get("boilerMode")
        if bm is not None:
            bm_txt = {0: "SINGLE", 1: "AUX", 2: "CASCADE_MASTER",
                      3: "CASCADE_SLAVE"}.get(bm, str(bm))
            pub(self._ctrl_topic("states_boiler_mode"), bm_txt)

        # Вентиль / термостат
        _num("valve_step", d.get("valve_step"))
        _num("valve_interval", d.get("valve_interval"))
        _num("valve_open", d.get("valve_open"))
        _num("therm_mode", d.get("therm_mode"))

        _num("raw_len", d.get("raw_len"))
        log.debug(f"Телеметрия опубликована ({ts})")

    # ── Обёртки publish ──
    def _publish(self, topic: str, value: str, retain: bool = False):
        if self.client is None:
            return
        try:
            self.client.publish(topic, value, retain=retain, qos=0)
        except Exception as e:
            log.warning(f"publish {topic} не удалось: {e}")

    def _publish_retained(self, topic: str, value: str):
        self._publish(topic, value, retain=True)

    # ── Жизненный цикл ──
    def start(self):
        if not self.mqtt_connect():
            log.error("Старт отменён: MQTT недоступен")
            return False
        self._poll_thread = threading.Thread(target=self._poll_loop,
                                             name="poll", daemon=True)
        self._poll_thread.start()
        return True

    def stop(self, *a):
        # Idempotent: signal handler и finally в run_forever оба зовут stop(),
        # поэтому гуардим, чтобы «Остановка bridge» не печаталась дважды.
        if self._stop.is_set() and getattr(self, "_stopped", False):
            return
        self._stopped = True
        log.info("Остановка bridge ...")
        self._stop.set()
        self._publish_connected(False)
        if self.client:
            try:
                self.client.loop_stop()
                self.client.disconnect()
            except Exception:
                pass
        if self._poll_thread and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=5)
        log.info("Bridge остановлен")

    def run_forever(self):
        if not self.start():
            return 1
        # Держим главный поток живым для signal handling
        try:
            while not self._stop.is_set():
                time.sleep(1.0)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()
        return 0


# ─────────────────────────── CLI ─────────────────────────────────────

def build_argparser():
    ap = argparse.ArgumentParser(
        description="ZOTA SmartSE → MQTT bridge для Wirenboard")
    ap.add_argument("--env-file",
                    help="Путь к env-файлу (по умолчанию не загружается)")
    # Котёл
    ap.add_argument("--boiler-ip")
    ap.add_argument("--boiler-port", type=int)
    ap.add_argument("--serial", type=int)
    ap.add_argument("--password", type=int)
    ap.add_argument("--dev-type", type=int)
    ap.add_argument("--model")
    ap.add_argument("--timeout", type=float)
    ap.add_argument("--poll-interval", type=float)
    # MQTT
    ap.add_argument("--mqtt-host")
    ap.add_argument("--mqtt-port", type=int)
    ap.add_argument("--mqtt-user")
    ap.add_argument("--mqtt-password")
    ap.add_argument("--mqtt-client-id")
    ap.add_argument("--mqtt-tls", action="store_true")
    # Wirenboard device
    ap.add_argument("--wb-device-id")
    ap.add_argument("--wb-device-name")
    ap.add_argument("--verbose", action="store_true",
                    help="Подробный лог (DEBUG)")
    ap.add_argument("--once", action="store_true",
                    help="Сделать один опрос и выйти (для отладки/теста)")
    ap.add_argument("--dump-meta", action="store_true",
                    help="Напечатать карту WB-controls и выйти")
    return ap


def load_env_file(path: str):
    if not path or not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


def main():
    ap = build_argparser()
    args = ap.parse_args()
    if args.env_file:
        load_env_file(args.env_file)
    cfg = cfg_from_env()
    cfg = cfg_from_args(cfg, args)

    if args.dump_meta:
        print(f"# Wirenboard device: id={cfg.wb_device_id} "
              f"name={cfg.wb_device_name}")
        for c in TELEMETRY_CONTROLS:
            ro = "RO" if c.readonly else "RW"
            rng = ""
            if c.min is not None:
                rng = f" [{c.min}..{c.max}]"
            print(f"  {ro:3s} {c.name:24s} type={c.wb_type:12s} "
                  f"{c.units:6s}{rng}  {c.title}")
        return 0

    global log
    log = setup_logging(args.verbose or cfg.verbose)
    log.info(f"Bridge стартует: boiler={cfg.boiler_ip}:{cfg.boiler_port} "
             f"model={cfg.model} → mqtt={cfg.mqtt_host}:{cfg.mqtt_port} "
             f"wb_device={cfg.wb_device_id}")

    bridge = ZotaBridge(cfg)

    if args.once:
        # Один опрос без MQTT — вывести результат
        with bridge._lock:
            d = bridge._fetch_one()
        if d is None:
            print("Котёл не ответил")
            return 2
        z.VERBOSE = True
        z.print_get_result(d, bridge.model, cfg.boiler_ip)
        return 0

    # Запуск как демон
    signal.signal(signal.SIGTERM, bridge.stop)
    signal.signal(signal.SIGINT, bridge.stop)
    return bridge.run_forever()


if __name__ == "__main__":
    sys.exit(main())
