import http from 'k6/http';
import { check, sleep } from 'k6';

const BASE_URL = __ENV.API_URL || 'http://localhost:8080/api';

export const options = {
  scenarios: {
    // 1. Профиль 10 000 DAU (пиковый уровень 25 RPS, соотношение Read/Write ~ 15.5:1)
    catalog_and_items_peak: {
      executor: 'constant-arrival-rate',
      rate: 25,
      timeUnit: '1s',
      duration: '1m',
      preAllocatedVUs: 20,
      maxVUs: 60,
      exec: 'browseCatalog',
    },
    // 2. Стресс-тест конкурентных ставок (100 VU на один горячий аукцион)
    concurrent_auction_bids: {
      executor: 'constant-vus',
      vus: 100,
      duration: '30s',
      startTime: '1m5s',
      exec: 'placeConcurrentBid',
    },
  },
  thresholds: {
    'http_req_duration{scenario:catalog_and_items_peak}': ['p(95)<=150'],
    'http_req_duration{scenario:concurrent_auction_bids}': ['p(95)<=200'],
    'http_req_failed{scenario:catalog_and_items_peak}': ['rate<0.005'],
  },
};

export function browseCatalog() {
  const r = Math.random();
  let res;
  if (r < 0.55) {
    res = http.get(`${BASE_URL}/listings?limit=20`);
  } else if (r < 0.85) {
    res = http.get(`${BASE_URL}/auctions`);
  } else {
    res = http.get(`${BASE_URL}/brands`);
  }
  check(res, { 'status is 200': (r) => r.status === 200 });
}

export function placeConcurrentBid() {
  const payload = JSON.stringify({
    amount: 105 + Math.floor(Math.random() * 50) * 5,
    idempotency_key: `vu-${__VU}-iter-${__ITER}`,
  });
  const params = {
    headers: {
      'Content-Type': 'application/json',
    },
  };
  const res = http.post(`${BASE_URL}/auctions/1/bids`, payload, params);
  check(res, {
    'no 5xx errors': (r) => r.status < 500,
  });
  sleep(0.2);
}
