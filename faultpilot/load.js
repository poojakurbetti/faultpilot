// Generated-load script used when you do not bring your own (load.script).
// Open model on purpose: requests arrive at a fixed rate even when the system
// slows down, as real users do. A fixed number of VUs would quietly back off
// during the fault and hide the damage.
import http from 'k6/http';
import { check } from 'k6';

const cfg = JSON.parse(open(__ENV.FP_PLAN));

export const options = {
  scenarios: {
    traffic: {
      executor: 'constant-arrival-rate',
      rate: cfg.rate,
      timeUnit: '1s',
      duration: `${cfg.duration}s`,
      preAllocatedVUs: cfg.vus,
      maxVUs: cfg.vus,
      gracefulStop: '1s',
    },
  },
};

const total = cfg.requests.reduce((n, r) => n + r.weight, 0);

function pick() {
  let n = Math.random() * total;
  for (const r of cfg.requests) {
    n -= r.weight;
    if (n < 0) return r;
  }
  return cfg.requests[cfg.requests.length - 1];
}

export default function () {
  const r = pick();
  const res = http.request(r.method, cfg.base_url + r.path, r.body, {
    headers: r.headers,
    timeout: cfg.timeout_ms,
    tags: { name: r.name },
    // Following a redirect could send load to a host nobody approved.
    redirects: r.follow_redirects ? 10 : 0,
    responseCallback: http.expectedStatuses(...r.expect_status),
  });
  if (r.expect_body) {
    check(res, { [`${r.name} body`]: (x) => !!x.body && x.body.includes(r.expect_body) });
  }
}
