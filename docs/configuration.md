# Configuration

Everything lives in `faultpilot.yaml`. `${NAME}` and `${NAME:-default}` read environment variables.

```yaml
name: shop
description: Checkout needs payments. Recommendations are optional.   # the AI reads this; it matters

load:
  base_url: http://localhost:8080
  rate: 20                 # requests per second, kept up even when the system slows down
  timeout: 5s
  requests:
    - {name: products, path: /products, weight: 3, expect_body: mug}
    - {name: order, method: POST, path: /orders, body: {sku: 1}, expect_status: [201]}
  # script: load.js        # or your own k6 script

slo: {max_error_rate: 0.01, p95_ms: 500, recover_within: 10s}
phases: {baseline: 10s, fault: 20s, recovery: 15s}

targets:
  payments: {kind: proxy, listen: "127.0.0.1:19081", upstream: "127.0.0.1:8081"}
  redis: {kind: proxy, protocol: tcp, listen: "127.0.0.1:16380", upstream: "127.0.0.1:6379"}
  worker: {kind: docker, compose_service: worker}
  api: {kind: kubernetes, context: staging, namespace: shop, deployment: api, selector: app=api, allow: [pod-kill]}
  queue:
    kind: command
    faults:
      stopped: {inject: [systemctl, stop, rabbitmq-server], revert: [systemctl, start, rabbitmq-server]}

experiments:
  - name: slow-payments
    hypothesis: Checkout stays usable when payments is 300 ms slower.
    fault: {target: payments, type: latency, latency_ms: 300}
    expect: {p95_ms: 800}
```

## Proxy targets

Point your app's dependency URL at `listen`. The proxy exists only while faultpilot runs, so keep `faultpilot ui` open
while your app uses it. Use `protocol: tcp` for databases, caches and TLS. If a dependency already goes over HTTPS,
the certificate still has to match the name your app connects to.

| Fault | Parameters (default) |
|---|---|
| `latency` | `latency_ms` (500), `jitter_ms` (0), `percent` (100) |
| `error` (HTTP only) | `status` (503), `percent` (100) |
| `down`, `blackhole` | none; refused, or accepted and never answered |
| `throttle` | `kbps` (64) |

## Environments

`environments.<name>` is merged over the rest of the file. Maps merge, lists are replaced, and `null` removes a key.
Pick one with `--env` or `FAULTPILOT_ENV`, or set `default_environment`.

A name containing `prod`, `production` or `live` counts as production. Set `protected: true` or `false` to override.

## Guardrails

| Key | Default |
|---|---|
| `allowed_hosts` | localhost only |
| `max_rate` | 100 per second |
| `max_fault_duration` | 120s |
| `abort_error_rate`, `abort_window` | 0.9 over 5s |
| `abort_p95_ms` | 5 times `slo.p95_ms` |
| `allow_production` | false |
| `unattended_kinds` | `[proxy, docker]` |

The guard also watches while a slow cloud fault is still being applied. When it trips, or you press stop, the command is
cancelled and the undo starts.

## Memory

Results in `.faultpilot/runs` are reloaded for the same `name` and environment, so planning continues where it left off.
After you fix something, use `--fresh` to start over, or `faultpilot run <name>` to repeat one experiment.

## AI planner

```yaml
ai:
  provider: auto        # auto, anthropic, openai-compatible or none
  model: claude-sonnet-5-6
```

`auto` uses Claude when `ANTHROPIC_API_KEY` is set, and the built-in rules otherwise. `openai-compatible` needs `model`
and `base_url`, and works with local servers such as Ollama (`http://localhost:11434/v1`). `api_key_env` names the
variable holding the key.

The model is sent: names, descriptions, endpoint paths, limits, your experiments and past results. It is not sent
headers, request bodies, addresses or cloud account details.

## Your own k6 script

The script gets `FP_BASE_URL`, `FP_RATE`, `FP_DURATION` and `FP_VUS`. It must keep running for `FP_DURATION`;
faultpilot stops it when the experiment ends. Prefer the `constant-arrival-rate` executor. faultpilot reads k6's
standard `http_req_duration`, `http_req_failed` and `checks` metrics, so you need no thresholds. `allowed_hosts` covers
`base_url` only, so other hosts in your script are up to you.
