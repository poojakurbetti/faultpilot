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
    # Add `follow_redirects: true` to a request that needs it; the target of a redirect is not checked.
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

## Combined faults

Add up to two more faults on other targets. They start together and are all undone, even if one undo fails.

```yaml
  - name: slow-payments-and-no-cache
    fault: {target: payments, type: latency, latency_ms: 300}
    also:
      - {target: redis, type: down}
```

## Evidence

Say where to look, and results show which log lines and metrics changed during the fault.

```yaml
evidence:
  app: {file: logs/app.log}
  api: {docker: shop-api}
  pods: {kubernetes: {context: staging, namespace: shop, selector: app=api}}
  lambda: {cloudwatch: /aws/lambda/orders, region: ap-south-1}
  pool: {prometheus: "http://localhost:9090", query: "sum(http_workers_busy)"}
```

Common secret formats and email addresses are masked before anything is saved. Masking is pattern matching, so it can miss
unusual formats: do not point it at logs that hold sensitive data. Evidence goes to the AI only with `ai: {send_evidence: true}`.

## Docker targets

| Fault | Parameters (default) |
|---|---|
| `stop`, `kill`, `pause` | none |
| `cpu-limit` | `percent` of one core (10) |
| `memory-limit` | `mb` (64); the app may be killed, and is then started again on undo |
| `disconnect` | none; off every Docker network |
| `packet-loss` | `percent` (20) |
| `dns-down` | none |

`packet-loss` and `dns-down` run a helper container (`nicolaka/netshoot`, change it with `tools_image`) with network admin
rights inside the target's network. Containers that share the host's or another container's network are refused. After
`memory-limit`, a container that had no limit gets one the size of the machine, because Docker cannot remove a limit.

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

A name containing `prod`, `production` or `live` always counts as production. Set `protected: true` to add protection to others.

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
headers, request bodies, addresses or cloud account details, or evidence unless `send_evidence` is true.

## Your own k6 script

The script gets `FP_BASE_URL`, `FP_RATE`, `FP_DURATION` and `FP_VUS`. It must keep running for `FP_DURATION`;
faultpilot stops it when the experiment ends. Prefer the `constant-arrival-rate` executor. faultpilot reads k6's
standard `http_req_duration`, `http_req_failed` and `checks` metrics, so you need no thresholds. `allowed_hosts` covers
`base_url` only, so other hosts in your script are up to you.
