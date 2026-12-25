# faultpilot

Self-service chaos testing. **k6** measures what users feel, faultpilot breaks things and puts them back, and an
**AI planner** decides what is worth trying next. Works on a laptop, in CI, and against AWS, Azure and Google Cloud.

![Console](docs/console.png)

## Try it in a minute

You need Python 3.10+ and [k6](https://grafana.com/docs/k6/latest/set-up/install-k6/) on Linux, macOS or WSL.

```bash
git clone https://github.com/poojakurbetti/faultpilot && cd faultpilot
pip install .
faultpilot demo
```

This starts a small sample shop and opens the console. Press **Start** under Autopilot. The shop has a planted flaw:
when `payments` slows down enough, `/products` fails too, although it never calls payments. The two share a worker
pool, and it only shows under steady traffic.

## Use it on your system

```bash
faultpilot init --url http://localhost:8080 --openapi openapi.yaml --compose docker-compose.yml
faultpilot check        # is the config valid, in every environment?
faultpilot preflight    # can each target be reached? prints the exact commands, injects nothing
faultpilot ui           # console, or: faultpilot auto --budget 8
```

`--openapi` and `--compose` are optional. See [configuration](docs/configuration.md).

## How it works

```
 plan (AI or rules) -> validate -> you approve -> run -> verdict -> plan again
                       ^ code                      ^ code   ^ code
```

Each run: check the system is healthy, inject the fault, watch users, undo it, time the recovery.

| Verdict | Meaning |
|---|---|
| `HELD` | Users stayed within limits and the system recovered |
| `BROKE` | A weakness was found |
| `ABORTED` | Too many failures, so the fault was undone early (or you pressed stop) |
| `INCONCLUSIVE` | The system was unhealthy before the fault, so nothing was injected |
| `ERROR` | Something went wrong; the message says what |

**The AI proposes; it never acts.** It has no tools and no credentials. Its answer is JSON that must pass the same
validator as a hand-written experiment, it cannot write commands, and it does not decide verdicts. Without an API key
a built-in rule planner does the job, including the search for the latency at which each dependency breaks.

## What it can break

| Target `kind` | Faults |
|---|---|
| `proxy` (any HTTP or TCP dependency) | latency, HTTP errors, refused connections, hangs, low bandwidth |
| `docker` | stop, kill, pause |
| `kubernetes` (incl. EKS, AKS, GKE) | kill pods, scale a deployment |
| `aws` | EC2 stop/reboot, ECS stop task/scale, Auto Scaling group size, any AWS FIS template |
| `azure` | VM stop/restart, scale set size, any Chaos Studio experiment |
| `gcp` | VM stop/reset, managed instance group size |
| `command` | anything with an inject and a revert command that you write |

One file holds every environment: `faultpilot ui --env aws-staging`. See [clouds](docs/clouds.md) and
[examples/multi-cloud.yaml](examples/multi-cloud.yaml).

## Safety

- Load is only sent to `guardrails.allowed_hosts` (localhost by default).
- Production-looking environments are refused unless you opt in, and never run unattended.
- Cloud targets must name their account, subscription or project, which is checked or passed on every command.
- The undo is saved to disk before an infrastructure fault is applied. After a crash, run `faultpilot heal`.
- Autopilot and `--yes` skip cloud, Kubernetes and command targets unless you list them in `unattended_kinds`.

The console has no login. It listens on localhost; do not expose it.

## Why not do it all in k6?

k6 generates load; it does not break things. Its fault-injection extension, xk6-disruptor, was Kubernetes-only and
Grafana archived it in June 2026. So faultpilot uses plain, unmodified k6 for load and measurement and does the
injection itself. Bring your own k6 script with `load.script`.

If you live entirely in Kubernetes and want kernel-level faults, look at Chaos Mesh or LitmusChaos.

## CI

`faultpilot run` exits 0 when everything held, 1 when something broke, and 2 when a run was inconclusive or failed.
See [examples/github-action.yml](examples/github-action.yml).

## Status

Version 0.1. The proxy, engine and console are tested with real k6. AWS adapters are tested with the real CLI against
an emulator, and Google Cloud with the real CLI against a mock API. Azure is tested for argument correctness and
against a stand-in. **None of the cloud adapters has run against a live account yet**, so start with
[the AWS sandbox](examples/aws-sandbox) or `preflight`. Kubernetes and Docker are tested against stand-ins. Reports welcome.

## License

Apache-2.0. k6 is a separate program under AGPL-3.0; faultpilot runs it unmodified and does not include it.
