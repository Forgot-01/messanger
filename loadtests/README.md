# Нагрузочное тестирование REST API

Цель: получить **максимальный RPS** и **p95 / p99** латентности на ключевых ручках.

```
loadtests/
  seed.py        # создаёт юзеров, direct-чаты, сообщения -> data/users.json
  k6/rest.js     # REST: smoke / load / stress, таблица rps/p50/p95/p99/errors
  k6/ws.js       # WebSocket: ёмкость соединений + задержка доставки сообщений
  data/          # users.json и result-*.json (в .gitignore)
```

## Почему k6

- **Open model** (`constant-arrival-rate`): запросы подаются с фиксированной частотой, даже если
  сервер тормозит. Closed model (N юзеров + sleep, как в Locust по умолчанию) занижает p99 — медленный
  сервер сам себе снижает нагрузку (coordinated omission).
- Один Go-бинарь легко выдаёт 10–30k rps с одного ядра-двух, генератор не становится узким местом
  (Locust на Python упирается в GIL и требует `--processes`).
- Пороги (SLO) прямо в скрипте → exit code ≠ 0, можно встроить в CI.

## Какие ручки и почему

| ключ (`ONLY=`)         | ручка                                | доля | зачем                                         |
|------------------------|--------------------------------------|-----:|-----------------------------------------------|
| `list_messages`        | `GET /api/v1/chats/{id}/messages/`   | 35%  | самая частая: открыть чат / скролл истории    |
| `list_chats`           | `GET /api/v1/chats/`                 | 25%  | главный экран, тяжёлый запрос (join'ы, last msg) |
| `send_message`         | `POST /api/v1/chats/{id}/messages/`  | 15%  | основная запись: БД + outbox + Kafka + idempotency |
| `chat_detail`          | `GET /api/v1/chats/{id}/`            | 10%  |                                               |
| `unread_notifications` | `GET /api/v1/notifications/unread_count/` | 10% | клиенты дёргают часто (поллинг бейджа)     |
| `my_profile`           | `GET /api/v1/profiles/my/`           | 5%   |                                               |

Login/register **не** включены в общий микс: они специально медленные (argon2) и редкие.
Если нужно — замерь отдельно, это другая история (CPU-bound хеширование).

## Подготовка стенда

1. **Отдельная БД / стенд**, не прод. Seed создаёт сотни пользователей и тысячи сообщений.
2. В `.env` стенда (или в environment сервиса `app` в docker-compose):
   ```
   RATE_LIMITER_ENABLED=False        # иначе login/create_chat = 4 req / 5 мин, send = 10 msg/s на юзера
   ACCESS_TOKEN_EXPIRE_MINUTES=240   # по умолчанию 5 мин — токены протухнут посреди теста
   ```
   Остальное — как в проде: тот же `GUNICORN_WORKERS`, тот же postgres.conf, `ENVIRONMENT=production`,
   логи не в DEBUG. Иначе цифры ни о чём.
3. Поднять: `docker compose up -d` (+ `docker compose -f docker-compose.monitoring.yml up -d` — Grafana
   нужна, чтобы видеть, **что** упёрлось: CPU воркеров, пул коннектов, Postgres, Redis, Kafka).
4. Установить k6: `sudo snap install k6` или через docker (`grafana/k6`, см. ниже).

## Запуск

```bash
cd /home/forgot/messanger

# 1. данные (200 юзеров = 100 direct-чатов, по 50 сообщений)
.venv/bin/python loadtests/seed.py --base-url http://localhost:8000 --users 200 --messages 50

# 2. smoke — сценарий рабочий? должно быть 0% ошибок
k6 run -e MODE=smoke loadtests/k6/rest.js

# 3. stress — ищем предел: RPS растёт 10 -> MAX_RATE за DURATION
k6 run -e MODE=stress -e MAX_RATE=3000 -e DURATION=10m loadtests/k6/rest.js

# 4. load — фиксированный RPS ~70% от найденного предела, снимаем честные p95/p99
k6 run -e MODE=load -e RATE=700 -e DURATION=10m loadtests/k6/rest.js

# 5. изолированно одна ручка (её собственный потолок)
k6 run -e MODE=stress -e ONLY=send_message -e MAX_RATE=2000 loadtests/k6/rest.js
```

Через docker без установки:
```bash
docker run --rm --network host -u $(id -u) -v "$PWD:/w" -w /w grafana/k6 run -e MODE=smoke loadtests/k6/rest.js
```

Перезапуск seed с теми же `--prefix` может упасть на создании уже существующих direct-чатов —
либо очисти БД стенда, либо используй другой `--prefix`.

## Как читать результат

```
endpoint                         rps   p50 ms   p95 ms   p99 ms   max ms   errors
GET /chats/{id}/messages/      245.0     12.3     35.1     80.4    310.2    0.00%
...
TOTAL                          700.0     ...
```

- **Предел RPS** (из stress): последний уровень, на котором p99 < SLO и ошибок < 1%. Смотреть по
  графику в Grafana (`fastapi-sli-overview`) — момент, где p99 «ломается вверх» или растут 5xx.
  Если `dropped_iterations > 0` — сервер уже не успевает, k6 не может подать заданный поток.
- **p95 / p99** — брать из `load`-прогона на фиксированном RPS, а не из stress (там нагрузка всё время
  меняется и перцентили смешаны).
- SLO по умолчанию: p95 < 200 ms, p99 < 500 ms, ошибки < 1%. Менять: `-e SLO_P95=100 -e SLO_P99=300`.
- Полный JSON каждого прогона → `loadtests/data/result-*.json` (для сравнения «до/после» оптимизаций).

## Правила, без которых цифры врут

1. **Генератор и приложение на одной машине конкурируют за CPU.** Лучше запускать k6 с другой машины
   в той же сети. Если на одной — ограничь: `taskset -c 16-19 k6 run ...` и не давай `app` эти ядра
   (`cpuset` в compose). В отчёте честно пиши, на каком железе мерил.
2. Прогон **≥ 5–10 минут**, первые ~30 с — прогрев (пулы коннектов, кеши). p99 на 30-секундном
   прогоне — шум.
3. Повтори каждый прогон **2–3 раза**, разброс > 10–15% — что-то мешает (фон, swap, термотроттлинг).
4. Данных должно быть «как в жизни»: пустая таблица messages отвечает за 1 мс, а на 10 млн строк —
   нет. Для реалистичности увеличь `--messages` / `--users`.
5. Меняй **одну вещь за раз** (воркеры, pool size, индекс) и сравнивай с baseline.
6. Помимо k6 смотри на сервер: CPU воркеров gunicorn, `pg_stat_activity`, размер пула SQLAlchemy,
   Redis latency, лаг Kafka/outbox. Цифра RPS без ответа «что упёрлось» мало полезна.

## WebSocket (`k6/ws.js`)

Две вещи, которые важны для мессенджера:

1. **Ёмкость** — сколько одновременных соединений держит шлюз: время connect и до `ws.ready`,
   процент неудачных подключений, неожиданные разрывы (slow consumer, heartbeat timeout, падение воркера).
2. **Задержка доставки** — от `POST /messages/` до прихода события `new_message` получателю по WS.
   Это полный путь: БД → outbox → Kafka/Debezium → delivery router → Redis stream → gateway → сокет.

Как устроено: каждый VU — одно WS-соединение пользователя U. Часть VU (`SENDERS`) раз в `SEND_EVERY`
секунд шлёт по HTTP сообщение **от имени собеседника** U в их общий direct-чат и ждёт его в своём сокете.
Отправка и приём в одном VU, поэтому задержка считается точно, без синхронизации часов.
Сообщение ищется по уникальному маркеру в `content` (или по `id` из ответа POST). Если оно не пришло за
`LOST_TIMEOUT` (10 с), оно считается потерянным. На `ws.ping` скрипт отвечает `{"op":"pong"}`.

**Лимит сервера:** `WS_MAX_CONNECTIONS_PER_USER=2`, поэтому пользователей в seed должно быть не меньше
`CONNS / 2`, а лучше не меньше `CONNS`. Иначе сервер начнёт выбивать «лишние» соединения.

```bash
# пользователей под нужное число соединений (сообщений мало — тут они не важны)
.venv/bin/python loadtests/seed.py --users 2000 --messages 5 --prefix lt_ws_

# smoke
k6 run -e CONNS=50 -e RAMP=10s -e HOLD=30s loadtests/k6/ws.js

# ёмкость: только держим соединения, без сообщений. Поднимай CONNS, пока не появятся ошибки/разрывы
k6 run -e CONNS=2000 -e RAMP=3m -e HOLD=5m -e SENDERS=0 loadtests/k6/ws.js

# доставка под нагрузкой: 2000 соединений, ~250 msg/s (2000 × 0.25 / 2)
k6 run -e CONNS=2000 -e RAMP=2m -e HOLD=5m -e SENDERS=0.25 -e SEND_EVERY=2 loadtests/k6/ws.js
```

Параметры: `CONNS`, `RAMP`, `HOLD`, `SENDERS` (доля отправителей, 0 = только соединения), `SEND_EVERY` (сек),
`LOST_TIMEOUT` (сек), `SLO_DELIVERY_P95` / `SLO_DELIVERY_P99` (ms, по умолчанию 300 / 1000), `WS_URL`
(если WS идёт через другой адрес, например nginx).

Поток сообщений ≈ `CONNS × SENDERS / SEND_EVERY` msg/s.

Пример вывода:
```
Соединения
  сессий открыто              2000
  connect (TCP+upgrade)  p50  1.1 ms   p95 2.4 ms   p99 7.5 ms
  до ws.ready            p50  1.0 ms   p95 3.0 ms   p99 8.1 ms
  ошибки подключения          0.00%
  неожиданные разрывы         0
Доставка сообщений
  отправлено                  1871  (~93.5 msg/s за HOLD), ошибок POST: 0
  доставлено вовремя          99.98%
  latency POST->WS       p50  30.0 ms   p95 50.0 ms   p99 52.0 ms
```

На что смотреть параллельно в Grafana / Prometheus:
- `chat_ws_delivery_latency_seconds` — серверная часть задержки (от события до постановки в очередь
  сокета). Если она маленькая, а k6 показывает большую задержку, время теряется до gateway: outbox, Kafka.
- Лаг consumer group в Kafka и длина Redis stream шлюза: растут — доставка не успевает.
- Вытеснения соединений (`slow consumer`, `heartbeat timeout`) и память воркеров: каждое соединение — это
  asyncio-задачи и очередь на 256 сообщений.

Подводные камни:
- **Лимит файловых дескрипторов**: каждое соединение — это fd и на стороне k6, и на сервере. Проверь
  `ulimit -n` (и `nofile` в контейнере). В nginx `worker_connections 10240` — выше этого через nginx не пройдёт.
- **Эфемерные порты**: с одного IP к одному `host:port` получится ~28k соединений
  (`net.ipv4.ip_local_port_range`). Для большего — несколько IP / машин с k6.
- Соединения набирай плавно (`RAMP`). Разом 5000 upgrade'ов проверяют обработку `accept`, а не реальную работу.
- Если между k6 и приложением стоит nginx, это тоже часть замера: сравни прогон напрямую на `:8000`
  и через nginx.

## Что дальше

- Кривая «RPS / соединения в зависимости от `GUNICORN_WORKERS`» (2/4/8/16) покажет, где упирается в БД,
  а не в Python.
- Комбинированный прогон: `rest.js` (load) и `ws.js` одновременно, в двух терминалах. Так выглядит
  реальная нагрузка: REST-трафик и живые сокеты вместе.
- Доставка в supergroup / большие группы (стратегия `ACTIVE_SUBSCRIBERS`, нужен `op: subscribe`): один
  отправитель и сотни получателей, проверка fan-out.
