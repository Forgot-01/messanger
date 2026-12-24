// Нагрузочный тест WebSocket-шлюза /api/v1/chats/ws/ (k6).
//
// Что меряет:
//   1. Ёмкость: сколько одновременных WS-соединений держит сервер (время connect / ws.ready,
//      ошибки подключения, неожиданные разрывы).
//   2. Доставку: задержка «POST сообщения -> событие пришло получателю по WS» (p50/p95/p99)
//      и потери (событие не пришло за LOST_TIMEOUT секунд).
//
// Как устроено: каждый VU = одно WS-соединение пользователя U. Если VU — «отправитель»
// (доля SENDERS), он раз в SEND_EVERY секунд шлёт по HTTP сообщение ОТ ИМЕНИ собеседника U
// в их общий direct-чат и ждёт это сообщение в своём сокете. Отправка и приём в одном VU —
// поэтому задержку можно посчитать без синхронизации между VU.
// Direct-чаты доставляются стратегией FANOUT_ON_WRITE (subscribe не нужен).
//
// Поток сообщений ≈ CONNS × SENDERS / SEND_EVERY msg/s.
//
// Примеры (из корня проекта):
//   k6 run -e CONNS=50 -e RAMP=10s -e HOLD=30s loadtests/k6/ws.js                     # smoke
//   k6 run -e CONNS=5000 -e RAMP=3m -e HOLD=5m -e SENDERS=0 loadtests/k6/ws.js        # только ёмкость
//   k6 run -e CONNS=2000 -e RAMP=2m -e HOLD=5m -e SENDERS=0.25 -e SEND_EVERY=2 loadtests/k6/ws.js  # 250 msg/s
//
// Ограничение сервера: WS_MAX_CONNECTIONS_PER_USER=2 (лишние соединения выбиваются).
// Поэтому нужно users в seed >= CONNS / 2, лучше >= CONNS (одно соединение на юзера).

import http from 'k6/http';
import { WebSocket } from 'k6/websockets';
import { setTimeout, setInterval, clearInterval } from 'k6/timers';
import { SharedArray } from 'k6/data';
import { Trend, Counter, Rate } from 'k6/metrics';
import exec from 'k6/execution';
import { sleep } from 'k6';

const BASE = __ENV.BASE_URL || 'http://localhost:8000';
const WS_URL = (__ENV.WS_URL || BASE.replace(/^http/, 'ws')) + '/api/v1/chats/ws/';
const CONNS = Number(__ENV.CONNS || 50);
const RAMP = __ENV.RAMP || '30s';
const HOLD = __ENV.HOLD || '2m';
const SENDERS = Number(__ENV.SENDERS ?? 0.2); // доля соединений, которые ещё и отправляют
const SEND_EVERY = Number(__ENV.SEND_EVERY || 2); // секунд между сообщениями одного отправителя
const LOST_TIMEOUT = Number(__ENV.LOST_TIMEOUT || 10); // сек: не пришло — считаем потерянным
const SLO_DELIVERY_P95 = Number(__ENV.SLO_DELIVERY_P95 || 300); // ms
const SLO_DELIVERY_P99 = Number(__ENV.SLO_DELIVERY_P99 || 1000); // ms

const users = new SharedArray('users', () =>
  JSON.parse(open('../data/users.json')).filter((u) => u.chat_ids.length > 0),
);
if (CONNS > users.length * 2) {
  throw new Error(`CONNS=${CONNS} > 2 × users (${users.length}): сервер будет выбивать соединения. Засей больше юзеров.`);
}

// chat_id -> индексы участников (для поиска собеседника)
const membersByChat = {};
users.forEach((u, i) => u.chat_ids.forEach((c) => (membersByChat[c] = membersByChat[c] || []).push(i)));

// ---- Метрики ----
const wsReady = new Trend('ws_ready_time', true); // от начала connect до получения ws.ready
const wsConnectFailed = new Rate('ws_connect_failed');
const wsUnexpectedClose = new Counter('ws_unexpected_close');
const wsFrames = new Counter('ws_frames_received');
const delivery = new Trend('ws_delivery_latency', true);
const deliveredOk = new Rate('ws_delivery_ok');
const msgSent = new Counter('ws_msgs_sent');
const msgSendFailed = new Counter('ws_msgs_send_failed');

function durToMs(s) {
  const m = String(s).match(/^(\d+(?:\.\d+)?)(ms|s|m|h)$/);
  if (!m) throw new Error(`bad duration ${s}`);
  return Number(m[1]) * { ms: 1, s: 1000, m: 60000, h: 3600000 }[m[2]];
}
const SESSION_END_OFFSET_MS = durToMs(RAMP) + durToMs(HOLD);

export const options = {
  scenarios: {
    ws: {
      executor: 'ramping-vus',
      startVUs: 0,
      stages: [
        { duration: RAMP, target: CONNS }, // плавно набираем соединения (не DDoS'им accept)
        { duration: HOLD, target: CONNS }, // держим и гоняем сообщения
        { duration: '10s', target: 0 },
      ],
      gracefulRampDown: '30s',
      gracefulStop: '30s',
    },
  },
  thresholds: {
    ws_connect_failed: ['rate<0.01'],
    ws_unexpected_close: ['count<1'],
    ws_ready_time: ['p(95)<1000'],
    ...(SENDERS > 0 && {
      ws_delivery_latency: [`p(95)<${SLO_DELIVERY_P95}`, `p(99)<${SLO_DELIVERY_P99}`],
      ws_delivery_ok: ['rate>0.99'],
    }),
  },
  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
};

export default function () {
  const vu = exec.vu.idInTest; // 1..CONNS
  const me = users[(vu - 1) % users.length];
  const chatId = me.chat_ids[0];
  const peer = users[membersByChat[chatId].find((i) => users[i].id !== me.id)];
  const isSender = SENDERS > 0 && peer && (vu % Math.round(1 / SENDERS) === 0);

  // сессия живёт до конца фазы HOLD, потом закрываем сами (это не «неожиданный» разрыв)
  const sessionMs = Math.max(1000, exec.scenario.startTime + SESSION_END_OFFSET_MS - Date.now());
  // VU перезапустился уже после конца HOLD (фаза ramp-down) — соединение не открываем
  if (exec.scenario.startTime + SESSION_END_OFFSET_MS - Date.now() <= 1000) {
    sleep(1);
    return;
  }

  const t0 = Date.now();
  let ready = false;
  let closingByUs = false;
  let failCounted = false;
  const markFailed = () => {
    if (!ready && !failCounted) {
      failCounted = true;
      wsConnectFailed.add(true);
    }
  };
  let seq = 0;
  const pending = {}; // marker -> {start, id}
  let sendTimer = null;
  let lostTimer = null;

  const ws = new WebSocket(`${WS_URL}?token=${encodeURIComponent(me.token)}`, 'chat.v1');

  ws.addEventListener('open', () => {
    setTimeout(() => {
      closingByUs = true;
      ws.close();
    }, sessionMs);
  });

  ws.addEventListener('message', (e) => {
    wsFrames.add(1);
    const raw = e.data;

    if (!ready && raw.includes('"ws.ready"')) {
      ready = true;
      wsReady.add(Date.now() - t0);
      wsConnectFailed.add(false);
      if (isSender) startSending();
      return;
    }
    if (raw.includes('"ws.ping"')) {
      ws.send('{"op":"pong"}'); // иначе сервер закроет соединение по heartbeat timeout
      return;
    }
    // ищем свои сообщения по маркеру в content (или по id, если content в событии нет)
    for (const marker in pending) {
      const p = pending[marker];
      if (raw.includes(marker) || (p.id && raw.includes(p.id))) {
        delivery.add(Date.now() - p.start);
        deliveredOk.add(true);
        delete pending[marker];
        break;
      }
    }
  });

  ws.addEventListener('error', (e) => {
    markFailed();
    console.warn(`VU${vu} ws error: ${e.error}`);
  });

  ws.addEventListener('close', () => {
    if (sendTimer) clearInterval(sendTimer);
    if (lostTimer) clearInterval(lostTimer);
    if (!ready) markFailed();
    else if (!closingByUs) wsUnexpectedClose.add(1);
    // что не пришло до закрытия — не считаем потерей, если закрыли сами в конце теста
  });

  function startSending() {
    // разносим старты отправителей, чтобы не было «залпов»
    setTimeout(() => {
      sendTimer = setInterval(sendOne, SEND_EVERY * 1000);
    }, Math.random() * SEND_EVERY * 1000);

    lostTimer = setInterval(() => {
      const now = Date.now();
      for (const marker in pending) {
        if (now - pending[marker].start > LOST_TIMEOUT * 1000) {
          deliveredOk.add(false);
          delete pending[marker];
        }
      }
    }, 1000);
  }

  function sendOne() {
    const marker = `lt-${vu}-${++seq}-${Date.now()}`;
    const entry = { start: Date.now(), id: null };
    pending[marker] = entry;
    msgSent.add(1);
    // asyncRequest не блокирует event loop — входящие WS-кадры обрабатываются вовремя
    http
      .asyncRequest('POST', `${BASE}/api/v1/chats/${chatId}/messages/`, JSON.stringify({ content: marker, message_type: 'text' }), {
        headers: { Authorization: `Bearer ${peer.token}`, 'Content-Type': 'application/json' },
        tags: { name: 'POST /chats/{id}/messages/ (ws test)' },
        responseCallback: http.expectedStatuses(201),
      })
      .then((res) => {
        if (res.status !== 201) {
          msgSendFailed.add(1);
          delete pending[marker]; // не отправилось — это не потеря доставки
          return;
        }
        try {
          entry.id = res.json('id');
        } catch (_) {
          /* матчим по маркеру */
        }
      });
  }
}

// ---- Итоговая сводка ----
export function handleSummary(data) {
  const m = data.metrics;
  const v = (name, key) => (m[name] && m[name].values[key] !== undefined ? m[name].values[key] : undefined);
  const ms = (x) => (x === undefined ? '-' : `${x.toFixed(1)} ms`);
  const n = (x) => (x === undefined ? '0' : String(Math.round(x)));
  const pct = (x) => (x === undefined ? '-' : `${(x * 100).toFixed(2)}%`);
  const durSec = data.state.testRunDurationMs / 1000;
  const holdSec = durToMs(HOLD) / 1000;

  const sent = v('ws_msgs_sent', 'count') || 0;
  const failed = Object.entries(m)
    .filter(([, x]) => x.thresholds && Object.values(x.thresholds).some((t) => !t.ok))
    .map(([k]) => `  ✗ ${k}`);

  const text = `
WS test: CONNS=${CONNS} RAMP=${RAMP} HOLD=${HOLD} SENDERS=${SENDERS} SEND_EVERY=${SEND_EVERY}s  (${durSec.toFixed(0)}s total)

Соединения
  peak VUs (соединений)       ${n(v('vus_max', 'max'))}
  сессий открыто              ${n(v('ws_sessions', 'count'))}
  connect (TCP+upgrade)  p50  ${ms(v('ws_connecting', 'med'))}   p95 ${ms(v('ws_connecting', 'p(95)'))}   p99 ${ms(v('ws_connecting', 'p(99)'))}
  до ws.ready            p50  ${ms(v('ws_ready_time', 'med'))}   p95 ${ms(v('ws_ready_time', 'p(95)'))}   p99 ${ms(v('ws_ready_time', 'p(99)'))}
  ошибки подключения          ${pct(v('ws_connect_failed', 'rate'))}
  неожиданные разрывы         ${n(v('ws_unexpected_close', 'count'))}

Доставка сообщений
  отправлено                  ${n(sent)}  (~${(sent / holdSec).toFixed(1)} msg/s за HOLD), ошибок POST: ${n(v('ws_msgs_send_failed', 'count'))}
  доставлено вовремя          ${pct(v('ws_delivery_ok', 'rate'))}
  latency POST->WS       p50  ${ms(v('ws_delivery_latency', 'med'))}   p95 ${ms(v('ws_delivery_latency', 'p(95)'))}   p99 ${ms(v('ws_delivery_latency', 'p(99)'))}   max ${ms(v('ws_delivery_latency', 'max'))}
  POST (под WS-нагрузкой) p95 ${ms(m['http_req_duration'] && m['http_req_duration'].values['p(95)'])}   p99 ${ms(m['http_req_duration'] && m['http_req_duration'].values['p(99)'])}
  кадров получено всего       ${n(v('ws_frames_received', 'count'))}

${failed.length ? `SLO нарушены:\n${failed.join('\n')}` : 'Все пороги выполнены'}
`;
  const stamp = new Date().toISOString().replace(/[:.]/g, '-');
  return {
    stdout: text,
    [`loadtests/data/result-ws-${CONNS}-${stamp}.json`]: JSON.stringify(data, null, 1),
  };
}
