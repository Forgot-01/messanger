// Нагрузочный тест REST-ручек мессенджера (k6, open model).
//
// Режимы (env MODE):
//   smoke  — 1 rps, 30s: проверить, что сценарий вообще работает (0% ошибок)
//   load   — постоянные RATE rps в течение DURATION: снять p95/p99 при заданной нагрузке
//   stress — RPS линейно растёт от 10 до MAX_RATE: найти точку, где ломается p99 / растут ошибки
//
// ONLY=<ключ ручки> — гонять только одну ручку (изолированный замер), например ONLY=send_message
//
// Примеры (из корня проекта):
//   k6 run -e MODE=smoke  loadtests/k6/rest.js
//   k6 run -e MODE=load   -e RATE=300 -e DURATION=5m loadtests/k6/rest.js
//   k6 run -e MODE=stress -e MAX_RATE=3000 -e DURATION=10m loadtests/k6/rest.js
//   k6 run -e MODE=load   -e RATE=500 -e ONLY=list_messages loadtests/k6/rest.js

import http from 'k6/http';
import { check } from 'k6';
import { SharedArray } from 'k6/data';
import exec from 'k6/execution';

const BASE = __ENV.BASE_URL || 'http://localhost:8000';
const API = `${BASE}/api/v1`;
const MODE = __ENV.MODE || 'smoke';
const RATE = Number(__ENV.RATE || 100);
const MAX_RATE = Number(__ENV.MAX_RATE || 2000);
const DURATION = __ENV.DURATION || (MODE === 'stress' ? '10m' : '5m');
const ONLY = __ENV.ONLY || '';

// SLO, по которым тест «проходит/падает». Подправь под свои цели.
const SLO_P95 = Number(__ENV.SLO_P95 || 200); // ms
const SLO_P99 = Number(__ENV.SLO_P99 || 500); // ms

const users = new SharedArray('users', () =>
  JSON.parse(open('../data/users.json')).filter((u) => u.chat_ids.length > 0),
);

// ---- Ручки и их доля в общем трафике (профиль «типичного» клиента мессенджера) ----
// Чтение сильно преобладает над записью. Если есть прод-трафик — возьми реальные доли из
// Prometheus: sum by (handler) (rate(http_requests_total[1d]))
const ENDPOINTS = {
  list_chats: {
    tag: 'GET /chats/',
    weight: 25,
    run: (u, p) => http.get(`${API}/chats/?limit=30`, p),
  },
  list_messages: {
    tag: 'GET /chats/{id}/messages/',
    weight: 35,
    run: (u, p) => http.get(`${API}/chats/${pick(u.chat_ids)}/messages/?limit=30`, p),
  },
  send_message: {
    tag: 'POST /chats/{id}/messages/',
    weight: 15,
    expect: 201,
    run: (u, p) =>
      http.post(
        `${API}/chats/${pick(u.chat_ids)}/messages/`,
        JSON.stringify({ content: `load ${Date.now()} ${Math.random()}`, message_type: 'text' }),
        p,
      ),
  },
  chat_detail: {
    tag: 'GET /chats/{id}/',
    weight: 10,
    run: (u, p) => http.get(`${API}/chats/${pick(u.chat_ids)}/`, p),
  },
  unread_notifications: {
    tag: 'GET /notifications/unread_count/',
    weight: 10,
    run: (u, p) => http.get(`${API}/notifications/unread_count/`, p),
  },
  my_profile: {
    tag: 'GET /profiles/my/',
    weight: 5,
    run: (u, p) => http.get(`${API}/profiles/my/`, p),
  },
};

const active = Object.entries(ENDPOINTS).filter(([key]) => !ONLY || key === ONLY);
if (active.length === 0) throw new Error(`ONLY=${ONLY}: нет такой ручки. Есть: ${Object.keys(ENDPOINTS)}`);
const totalWeight = active.reduce((s, [, e]) => s + e.weight, 0);

function pick(arr) {
  return arr[Math.floor(Math.random() * arr.length)];
}

function pickEndpoint() {
  let r = Math.random() * totalWeight;
  for (const [key, e] of active) {
    r -= e.weight;
    if (r <= 0) return [key, e];
  }
  return active[active.length - 1];
}

// ---- Сценарий нагрузки ----
// Open model (arrival-rate): k6 подаёт запросы с заданной частотой НЕЗАВИСИМО от того,
// как быстро отвечает сервер. Только так p99 честный: при closed model (N юзеров + sleep)
// медленный сервер сам себе снижает нагрузку и хвост задержек «прячется» (coordinated omission).
function scenario() {
  const base = { timeUnit: '1s', preAllocatedVUs: 200, maxVUs: 5000 };
  switch (MODE) {
    case 'smoke':
      return { ...base, executor: 'constant-arrival-rate', rate: 1, duration: '30s', preAllocatedVUs: 2, maxVUs: 10 };
    case 'load':
      return { ...base, executor: 'constant-arrival-rate', rate: RATE, duration: DURATION };
    case 'stress':
      return { ...base, executor: 'ramping-arrival-rate', startRate: 10, stages: [{ target: MAX_RATE, duration: DURATION }] };
    default:
      throw new Error(`unknown MODE=${MODE}`);
  }
}

// Пороги на каждую ручку — заодно заставляют k6 считать метрики в разрезе тега name.
const thresholds = {
  // в stress-режиме останавливаемся, когда ошибок стало >5% — дальше смысла нет
  http_req_failed: [{ threshold: MODE === 'stress' ? 'rate<0.05' : 'rate<0.01', abortOnFail: MODE === 'stress', delayAbortEval: '30s' }],
  http_req_duration: [`p(95)<${SLO_P95}`, `p(99)<${SLO_P99}`],
};
for (const [, e] of active) {
  thresholds[`http_req_duration{name:${e.tag}}`] = [`p(95)<${SLO_P95}`, `p(99)<${SLO_P99}`];
  thresholds[`http_req_failed{name:${e.tag}}`] = ['rate<0.01'];
  thresholds[`http_reqs{name:${e.tag}}`] = ['count>=0'];
}

export const options = {
  scenarios: { rest: scenario() },
  thresholds,
  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
  discardResponseBodies: true,
};

export default function () {
  // Запросы равномерно распределяются по всем seeded-пользователям.
  const u = users[exec.scenario.iterationInTest % users.length];
  const [key, e] = pickEndpoint();
  const expected = e.expect || 200;
  const res = e.run(u, {
    headers: { Authorization: `Bearer ${u.token}`, 'Content-Type': 'application/json' },
    tags: { name: e.tag },
    responseCallback: http.expectedStatuses(expected),
  });
  check(res, { [`${key} -> ${expected}`]: (r) => r.status === expected });
}

// ---- Итоговая таблица: RPS / p50 / p95 / p99 / ошибки по каждой ручке ----
export function handleSummary(data) {
  const durSec = data.state.testRunDurationMs / 1000;
  const m = data.metrics;
  const fmt = (v) => (v === undefined ? '-' : v.toFixed(1));
  const rows = [];
  const line = (label, suffix) => {
    const d = m[`http_req_duration${suffix}`];
    const f = m[`http_req_failed${suffix}`];
    const c = m[`http_reqs${suffix}`];
    if (!d || !c) return;
    rows.push(
      [
        label.padEnd(34),
        fmt(c.values.count / durSec).padStart(8),
        fmt(d.values.med).padStart(8),
        fmt(d.values['p(95)']).padStart(8),
        fmt(d.values['p(99)']).padStart(8),
        fmt(d.values.max).padStart(9),
        ((f ? f.values.rate * 100 : 0).toFixed(2) + '%').padStart(8),
      ].join(' '),
    );
  };
  for (const [, e] of active) line(e.tag, `{name:${e.tag}}`);
  line('TOTAL', '');

  const header = ['endpoint'.padEnd(34), 'rps'.padStart(8), 'p50 ms'.padStart(8), 'p95 ms'.padStart(8), 'p99 ms'.padStart(8), 'max ms'.padStart(9), 'errors'.padStart(8)].join(' ');
  const failed = Object.entries(m)
    .filter(([, v]) => v.thresholds && Object.values(v.thresholds).some((t) => !t.ok))
    .map(([k]) => `  ✗ ${k}`);
  const dropped = m.dropped_iterations ? m.dropped_iterations.values.count : 0;
  const params = MODE === 'load' ? `RATE=${RATE}` : MODE === 'stress' ? `MAX_RATE=${MAX_RATE}` : '';

  const text =
    `\nMODE=${MODE} ${params} duration=${durSec.toFixed(0)}s${ONLY ? ` ONLY=${ONLY}` : ''}\n` +
    `dropped_iterations: ${dropped}${dropped ? '  <- k6 не смог подать часть запросов: сервер не тянет этот RPS (или мало maxVUs)' : ''}\n\n` +
    `${header}\n${'-'.repeat(header.length)}\n${rows.join('\n')}\n\n` +
    (failed.length
      ? `SLO нарушены:\n${failed.join('\n')}\n`
      : `Все SLO выполнены (p95<${SLO_P95}ms, p99<${SLO_P99}ms, errors<1%)\n`);

  const stamp = new Date().toISOString().replace(/[:.]/g, '-');
  return {
    stdout: text,
    [`loadtests/data/result-${MODE}${ONLY ? '-' + ONLY : ''}-${stamp}.json`]: JSON.stringify(data, null, 1),
  };
}
