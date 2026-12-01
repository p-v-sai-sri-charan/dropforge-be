// Load test for the public, read-heavy endpoints (k6: https://k6.io).
//
//   k6 run -e API=https://api.nexusagents.cloud scripts/loadtest.js
//
// Run it from your own machine or a spare VPS, never during a sale. The API limits each IP (RATE_LIMIT_PER_MIN,
// default 240/min), so from one machine most requests past that come back 429: that is the limiter working, and
// those are counted separately below. To measure raw capacity, set RATE_LIMIT_PER_MIN=100000 in .env for the test,
// `docker compose up -d`, run it, then put it back.
//
// Read the result: http_req_duration p(95) should stay under ~800 ms and "errors" (5xx / timeouts) near 0.
import http from "k6/http";
import { check, sleep } from "k6";
import { Counter, Rate } from "k6/metrics";

const API = __ENV.API || "http://127.0.0.1:5001";
const PINS = ["500081", "560001", "110001", "400001", "600001", "700001"];
const errors = new Rate("errors");
const limited = new Counter("rate_limited");

export const options = {
  scenarios: {
    shoppers: {
      executor: "ramping-vus",
      startVUs: 0,
      stages: [
        { duration: "1m", target: 25 },
        { duration: "3m", target: 100 }, // ~100 people browsing at once
        { duration: "1m", target: 0 },
      ],
    },
  },
  thresholds: { http_req_duration: ["p(95)<800"], errors: ["rate<0.01"] },
};

function get(path, tag) {
  const r = http.get(`${API}${path}`, { tags: { name: tag }, timeout: "15s" });
  if (r.status === 429) limited.add(1);
  errors.add(r.status === 0 || r.status >= 500);
  check(r, { [`${tag} ok`]: (x) => x.status === 200 || x.status === 429 });
  return r;
}

export default function () {
  get("/api/health", "health");
  get("/api/config", "config");
  get("/api/catalog/categories", "categories");
  const list = get("/api/catalog/products?currency=INR", "products");
  try {
    const items = list.json();
    const arr = Array.isArray(items) ? items : items.items || [];
    if (arr.length) get(`/api/catalog/products/${arr[Math.floor(Math.random() * arr.length)].id}?currency=INR`, "product");
  } catch (_) {}
  if (Math.random() < 0.2) get(`/api/shipping/pincode/${PINS[Math.floor(Math.random() * PINS.length)]}`, "pincode");
  sleep(1 + Math.random() * 3); // think time
}
