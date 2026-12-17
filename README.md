# ZOTA SmartSE → MQTT bridge для Wirenboard

Котёл ZOTA SmartSE подключается по локальной сети (TCP 1977) с собственным
двоичным протоколом (AUTH + GET + SET). Этот bridge опрашивает котёл каждые
10 секунд и публикует live-данные в локальный MQTT-брокер Wirenboard в
конвенции `/devices/<id>/controls/<ctrl>`. Управляющие топики (`/on`)
позволяют из правил Wirenboard и UI включать/выключать насосы, менять
уставки температуры и ступени мощности — без облака ZOTA.

## Что отдаёт bridge

### Устройство
```
/devices/zota_smartse/meta/name = "ZOTA SmartSE (котёл)"
```

### Телеметрия (readonly, публикуется при каждом опросе)

| Control | Тип | Что значит |
|---|---|---|
| `connected` | switch | 1 = связь с котлом есть, 0 = нет |
| `last_update` | text | Время последнего успешного опроса |
| `power_current` | value | Текущая мощность, кВт |
| `power_current_pct` | value | Текущая мощность, % от паспортной |
| `power_setpoint` | value | Уставка мощности, кВт |
| `power_stage` | value | Индекс текущей ступени (0 = выкл) |
| `power_stages_kw` | text | Массив значений ступеней, кВт (JSON) |
| `temp_supply` | temperature | Подача (теплоноситель), °C |
| `temp_air` | temperature | Воздух помещения, °C (None = датчик отключён) |
| `temp_outdoor` | temperature | Улица, °C (None = датчик отключён) |
| `temp_water2` | temperature | Вода 2 |
| `temp_air2` | temperature | Воздух 2 |
| `temp_*_error` | text | Текст ошибки датчика (если значение None) |
| `pump1_state` | switch | Насос 1: Включён/Выключён/Автоматический |
| `pump2_state` | switch | Насос 2: Включён/Выключён/Режим ГВС/Режим ЦО |
| `pump2_en_air` / `pump2_en_water` | switch | Насос 2: какие контуры активны |
| `errors` | text | Список ошибок через `;` |
| `warnings` | text | Список предупреждений через `;` |
| `errors_raw` | text | Сырой битовый регистр ошибок (hex) |
| `states_en_weather` | switch | Погодное регулирование |
| `states_boiler_mode` | text | Одиночный / Вспомогательный / Каскад Ведущий / Каскад Ведомый |
| `states_gsm_ready` | switch | GSM-модуль готов |
| `valve_step` / `valve_interval` / `valve_open` | value | Клапан |
| `therm_mode` | value | Термостат |
| `raw_len` | value | Длина data-блока (должна быть 57) |

### Управляемые топики (writable, подписка на `/on`)

Публикуешь в `/devices/zota_smartse/controls/<ctrl>/on` — bridge отправит
SET-команду котлу и перечитает телеметрию.

| Control | Тип | Диапазон | Что делает |
|---|---|---|---|
| `setp_water` | range °C | 30..85 | Уставка воды |
| `setp_air` | range °C | 2..35 | Уставка воздуха |
| `setp_water2` | range °C | 20..85 | Уставка ГВС (experimental) |
| `setp_air2` | range °C | 2..35 | Уставка воздуха 2 (experimental) |
| `power_stage_set` | range | 0..3 | Уставка ступени мощности (индекс) |
| `pump1` | switch | on / off / auto | Режим насоса 1 (Таймаут отключения — из `pump1_time`) |
| `pump1_time` | range мин | 1..120 | Таймаут отключения насоса 1 (режим сохраняется текущий) |
| `pump2` | switch | on / off | Режим насоса 2 (конфигурация — из телеметрии) |

> `setp_water2` / `setp_air2` помечены experimental — для них в протоколе
> SmartSE нет отдельной команды; bridge использует `SET_WATER`/`SET_AIR`,
> но котёл может не различать основной и второй контуры через эти команды.

## Установка

### Требования
- Wirenboard (или любой Debian/Ubuntu с systemd)
- Python 3.8+
- MQTT-брокер (на Wirenboard — `wb-mqtt` или `mosquitto`)
- Котёл ZOTA SmartSE в той же сети, его IP, serial и password

### Быстрая установка (рекомендуется)

Скопируй папку `zota-bridge/` на Wirenboard и запусти установщик:

```bash
# на Wirenboard, под root
scp -r zota-bridge/ root@wirenboard:/tmp/
cd /tmp/zota-bridge
sudo bash install.sh
```

Установщик:
1. Создаст системного пользователя `zota`
2. Положит bridge в `/opt/zota-bridge/`
3. Создаст venv и установит `paho-mqtt`
4. Положит env-шаблон в `/etc/zota/zota-mqtt-bridge.env` (chmod 600)
5. Зарегистрирует и включит systemd-сервис `zota-mqtt-bridge`

### Настройка

Отредактируй `/etc/zota/zota-mqtt-bridge.env`:

```bash
sudo nano /etc/zota/zota-mqtt-bridge.env
```

Проверь минимум:
- `ZOTA_BOILER_IP` — IP котла в локальной сети
- `ZOTA_SERIAL` — со страницы котла в облаке ZOTA
- `ZOTA_PASSWORD` - из меню котла (возможно установить любые 6 цифр)
- `ZOTA_MODEL` — `smartse15` / `smartse9` / `smartse6` / `mkx`
- `MQTT_HOST` — `127.0.0.1` (если broker на той же WB)

### Запуск

```bash
sudo systemctl enable --now zota-mqtt-bridge
sudo systemctl status zota-mqtt-bridge
sudo journalctl -u zota-mqtt-bridge -f
```

### Проверка топиков

```bash
mosquitto_sub -h 127.0.0.1 -t '/devices/zota_smartse/#' -v
```

Должны поехать значения: `temp_supply`, `pump1_state`, `power_current`, ...
Датчики, которые не подключены (воздух, улица), не публикуют значение
в `temp_air`, но публикуют текст в `temp_air_error` = "Датчик не подключён".

## Управление котлом (примеры)

```bash
# Выключить насос 1
mosquitto_pub -h 127.0.0.1 -t '/devices/zota_smartse/controls/pump1/on' -m 'off'

# Включить насос 1
mosquitto_pub -h 127.0.0.1 -t '/devices/zota_smartse/controls/pump1/on' -m 'on'

# Уставка воды 55°C
mosquitto_pub -h 127.0.0.1 -t '/devices/zota_smartse/controls/setp_water/on' -m '55'

# Ступень мощности = 2 (для smartse15 → 9 кВт)
mosquitto_pub -h 127.0.0.1 -t '/devices/zota_smartse/controls/power_stage_set/on' -m '2'
```

В правилах Wirenboard эти топики видны как обычные controls — можно делать
автоматику по температуре, расписанию, внешним датчикам.

## Использование в правилах Wirenboard

В wb-rules (JS):

```javascript
defineVirtualDevice('zota_control', {
  title: 'Управление котлом ZOTA',
  cells: {
    pump1: { type: 'switch', value: false },
    setp_water: { type: 'range', min: 30, max: 85, value: 50 },
  }
});

// Управление через bridge
defineRule('zota_pump1_toggle', {
  whenChanged: 'zota_control.pump1',
  then: function(v) {
    dev['zota_smartse']['pump1'] = v ? 'on' : 'off';
  }
});

// Реакция на аварию котла
defineRule('zota_error_alert', {
  whenChanged: 'zota_smartse.errors',
  then: function(v) {
    if (v && v !== 'нет') {
      log.error('ZOTA котёл: ' + v);
      // отправить уведомление, включить резервный обогрев и т.д.
    }
  }
});
```

## Отладка

```bash
# Один опрос без MQTT (вывод в консоль)
cd /opt/zota-bridge
venv/bin/python zota_mqtt_bridge.py --once \
  --boiler-ip 192.168.1.50 --serial 111111 --password 123456

# Карта всех WB-controls
venv/bin/python zota_mqtt_bridge.py --dump-meta

# Подробный лог
venv/bin/python zota_mqtt_bridge.py --env-file /etc/zota/zota-mqtt-bridge.env --verbose

## Надёжность

- При разрыве с MQTT paho переподключается автоматически (`reconnect_delay_set`).
- При разрыве с котлом bridge переподключается каждый цикл опроса
  (до `RETRY_BOILER_ATTEMPTS` попыток AUTH+GET за один цикл).
- `SET_READ_AFTER=true` — после команды управления bridge перечитывает
  телеметрию и публикует её, чтобы UI сразу видел результат.
- Все SET-команды валидируются по диапазону; невалидные отклоняются
  с записью в лог.

## Файлы

| Файл | Назначение |
|---|---|
| `zota_mqtt_bridge.py` | Bridge |
| `zota_lan_client.py` | TCP-клиент котла (AUTH + GET + SET + parse_data) |
| `zota-mqtt-bridge.env` | Шаблон конфигурации (→ `/etc/zota/`) |
| `zota-mqtt-bridge.service` | systemd unit (→ `/etc/systemd/system/`) |
| `install.sh` | Установщик |

## Тесты

Офлайн-тест (mock TCP-сервер котла + mock MQTT) проверяет полный цикл:
- парсинг data-блока → публикация телеметрии (включая NoTSensor для
  отключённых датчиков)
- метаданные WB-controls (retained)
- MQTT-команда `pump1=off` → корректный SET-кадр котлу + ACK
- валидация диапазонов

## Известные ограничения / TODO

- `setp_water2` / `setp_air2` — experimental (см. выше).
- Команды `SET_HYST_MODE`, `SET_USE_LEVEL`, `SET_BOILER_MODE`,
  `CMD_START_STOP` не выведены как controls (можно добавить по запросу).
- Нет кэширования последнего хорошего состояния: если котёл не отвечает,
  топики остаются с последним значением (кроме `connected=0`).
- poll-loop однопоточный: пока идёт SET, новый опрос ждёт (через `_lock`).
