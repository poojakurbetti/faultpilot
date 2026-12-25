from __future__ import annotations

import argparse
import signal
import sys
import threading
import webbrowser
from pathlib import Path

import yaml

from . import __version__, demo, report, scaffold
from .config import Config, ConfigError
from .engine import Engine, describe, describe_all, load_history
from .faults import Injector
from .planner import add_explanation, autopilot, coverage, make_planner, tolerance, unattended


def say(*a):
    print(*a, flush=True)


def show(e, n=None):
    say(f"  {f'{n}. ' if n else ''}{e['name']}: {describe_all(e)} for {e['phases']['fault']:g}s at {e['rate']} req/s")
    if e["hypothesis"]:
        say(f"     {e['hypothesis']}")


def show_result(r):
    say(f"\n[{r['verdict']}] {r['experiment']['name']}: {r['headline']}")
    for x in r["reasons"]:
        if x != r["headline"]:
            say(f"  - {x}")
    hit = [n for n, v in (r.get("endpoints") or {}).items() if v["affected"]]
    if hit:
        say(f"  - Endpoints outside limits: {', '.join(hit)}")
    if r.get("recovery_s") is not None:
        say(f"  - Recovered in {r['recovery_s']}s")
    for name, e in (r.get("evidence") or {}).items():
        for x in e.get("changes", [])[:3]:
            say(f"  - {name}: {x['text']}")
    if r.get("explanation") or r.get("advice"):
        say(f"  {r.get('explanation') or r['advice']}")


def progress():
    last = [None]

    def update(live):
        if live["phase"] != last[0]:
            last[0] = live["phase"]
            if live["phase"] != "done":
                say(f"  ... {live['phase']}")
    return update


def ask(cfg, yes):
    def approve(es):
        if yes:
            ok = unattended(cfg, es)
            for e in es:
                if e not in ok:
                    say(f"  skipping {e['name']}: its target needs a person to approve it")
            return ok
        if not sys.stdin.isatty():
            raise RuntimeError("approval needed: run in a terminal, or pass --yes")
        got = input("Run these? [y]es to all, numbers like 1,3, or [n]o: ").strip().lower()
        if got in ("y", "yes"):
            return es
        return [es[int(x) - 1] for x in got.replace(" ", "").split(",") if x.isdigit() and 0 < int(x) <= len(es)]
    return approve


def finish(engine, results, path):
    if not results:
        say("Nothing was run.")
        return 0
    out = Path(path) if path else engine.workdir / "report.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report.render(results))
    say("\nSummary")
    for r in results:
        say(f"  {r['verdict']:<13}{r['experiment']['name']}")
    for t, v in tolerance(results).items():
        if v["held"] or v["broke"]:
            say(f"  {t}: extra latency "
                + " and ".join(x for x in (f"held at {v['held']:g} ms" if v["held"] else "",
                                          f"broke at {v['broke']:g} ms" if v["broke"] else "") if x))
    say(f"  Report: {out}")
    verdicts = {r["verdict"] for r in results}
    return 2 if verdicts & {"ERROR", "INCONCLUSIVE"} else 1 if verdicts & {"BROKE", "ABORTED"} else 0


def cmd_auto(engine, args):
    planner = make_planner(engine.cfg, not args.no_ai)
    say(f"Planner: {planner.name}")

    def event(kind, data):
        if kind == "plan":
            if data["note"]:
                say(f"\n{data['note']}")
            for x in data["rejected"]:
                say(f"  rejected by the validator: {x}")
            if data["experiments"]:
                say("\nNext:")
                for i, e in enumerate(data["experiments"], 1):
                    show(e, i)
        elif kind == "start":
            say(f"\nRunning {data['name']}")
        elif kind == "result":
            show_result(data)
        elif kind == "halt":
            say("\nStopping here: the last experiment did not finish normally.")
    return finish(engine, autopilot(engine, planner, args.budget, ask(engine.cfg, args.yes), event), args.report)


def cmd_run(engine, args):
    exps = engine.cfg.experiments
    if args.plan:
        data = yaml.safe_load(Path(args.plan).read_text()) or {}
        exps = [engine.cfg.check_experiment(e) for e in data.get("experiments") or []]
    if args.only:
        missing = set(args.only) - {e["name"] for e in exps}
        if missing:
            raise ConfigError(f"no such experiment: {', '.join(sorted(missing))}")
        exps = [e for e in exps if e["name"] in args.only]
    if not exps:
        raise ConfigError("no experiments to run; add some to the config, or use `faultpilot plan` or `faultpilot auto`")
    if engine.cfg.protected:
        if not sys.stdin.isatty():
            raise RuntimeError("a protected environment needs a person at the terminal")
        for e in exps:
            show(e)
        if input(f"This is {engine.cfg.env}. Type its name to go ahead: ").strip() != engine.cfg.env:
            say("Nothing was run.")
            return 0
    if args.repeat < 1 or (engine.cfg.protected and args.repeat > 1):
        raise ConfigError("--repeat must be at least 1, and is not available in a protected environment")
    planner = None if args.no_ai else make_planner(engine.cfg)
    results = []
    for e in [e for e in exps for _ in range(args.repeat)]:
        say("\nRunning")
        show(e)
        r = engine.run(e)
        if planner:
            add_explanation(engine, planner, r)
        show_result(r)
        results.append(r)
        if (engine.stop_event.is_set() or engine.injector.journal.exists()
                or (engine.cfg.protected or args.repeat > 1) and r["verdict"] not in ("HELD", "BROKE")):
            break
    return finish(engine, results, args.report)


def cmd_ui(engine, args):
    from .server import LOCAL, Console, make_server
    server = make_server(Console(engine, not args.no_ai), args.host, args.port, args.allow_host)
    url = f"http://localhost:{args.port}"
    say(f"faultpilot console: {url}  (Ctrl-C to stop)")
    if args.host not in LOCAL:
        say("Warning: listening beyond this machine. Anyone who can open the console can run experiments.")
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    finally:
        server.server_close()
        engine.stop()
        with engine.lock:  # let a running experiment undo its fault
            pass
    return 0


def parser():
    p = argparse.ArgumentParser(prog="faultpilot", description="Self-service chaos testing on top of k6.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-c", "--config", default="faultpilot.yaml")
    common.add_argument("-e", "--env", help="environment from the config file, e.g. aws-staging")
    engine = argparse.ArgumentParser(add_help=False)
    engine.add_argument("--k6", help="path to the k6 binary")
    engine.add_argument("--fresh", action="store_true", help="ignore earlier results, e.g. after fixing something")
    engine.add_argument("--no-ai", action="store_true", help="use the built-in rules only")
    batch = argparse.ArgumentParser(add_help=False)
    batch.add_argument("--report", help="where to write the HTML report")
    auto = argparse.ArgumentParser(add_help=False)
    auto.add_argument("--budget", type=int, default=6, help="most experiments to run (default 6)")
    auto.add_argument("--yes", action="store_true", help="skip approval for proxy and docker targets")
    ui = argparse.ArgumentParser(add_help=False)
    ui.add_argument("--host", default="127.0.0.1")
    ui.add_argument("--port", type=int, default=7600)
    ui.add_argument("--allow-host", action="append", default=[], help="extra hostname the console may be opened under")
    ui.add_argument("--no-browser", action="store_true")

    sub.add_parser("ui", parents=[common, engine, ui], help="open the self-service console")
    sub.add_parser("auto", parents=[common, engine, batch, auto], help="plan, run and learn in a loop")
    r = sub.add_parser("run", parents=[common, engine, batch], help="run experiments from the config or a plan")
    r.add_argument("only", nargs="*", metavar="name")
    r.add_argument("--repeat", type=int, default=1, help="run each experiment this many times")
    r.add_argument("--plan", help="run experiments from this file instead")
    r = sub.add_parser("plan", parents=[common, engine], help="write suggested experiments to a file for review")
    r.add_argument("--count", type=int, default=5)
    r.add_argument("-o", "--output", default="plan.yaml")
    sub.add_parser("check", parents=[common], help="validate the config and every environment in it")
    sub.add_parser("preflight", parents=[common], help="check that each target is reachable, without injecting anything")
    sub.add_parser("score", parents=[common], help="show which faults have been tested, and what held")
    sub.add_parser("heal", parents=[common], help="undo a fault left behind by a crash")
    r = sub.add_parser("init", help="write a starter config")
    r.add_argument("--url", default="http://localhost:8080")
    r.add_argument("--openapi", help="OpenAPI file or URL to take GET endpoints from")
    r.add_argument("--compose", help="docker-compose.yml to take targets from")
    r.add_argument("-c", "--config", default="faultpilot.yaml")
    r = sub.add_parser("demo", parents=[engine, batch, auto, ui], help="try it on a bundled sample shop")
    r.add_argument("--headless", action="store_true", help="run autopilot in the terminal instead of the console")
    return p


def check(args):
    if args.env:
        names = [args.env]
    else:
        raw = yaml.safe_load(Path(args.config).read_text()) if Path(args.config).exists() else {}
        names = list((raw or {}).get("environments") or {}) or [None]
    bad = 0
    for n in names:
        try:
            c = Config.load_file(args.config, n)
            say(f"ok    {c.env}: {len(c.targets)} targets, {len(c.experiments)} experiments")
        except ConfigError as e:
            bad = 2
            say(f"fail  {n or args.config}")
            for x in e.errors:
                say(f"      {x}")
    return bad


def score(c):
    for r in c["rows"]:
        detail = f"at {r['rate']} req/s on {r['when']}" if r["verdict"] else ""
        say(f"  {r['verdict'] or 'not tested':<12}{r['target']}/{r['fault']}  {detail}")
    say(f"Tested {c['tested']} of {c['total']} known faults. {c['held']} of those held.")
    say("This covers only the faults, load and dates shown. It does not prove the system is reliable.")
    return 0


def preflight(cfg):
    from .faults import prepare
    import socket
    bad = 0
    for name, t in cfg.targets.items():
        try:
            if t["kind"] == "proxy":
                host, port = t["upstream"].rsplit(":", 1)
                socket.create_connection((host.strip("[]"), int(port)), 5).close()
                say(f"ok    {name}: upstream reachable")
                continue
            if t["kind"] == "command":
                say(f"skip  {name}: command targets have no dry run")
                continue
            for f, spec in cfg.faults_for(name).items():
                plan = prepare(t, {"target": name, "type": f, **{k: v[0] for k, v in spec.items()}})
                say(f"ok    {name}/{f}")
                for label in ("do", "undo"):
                    for s in plan[label]:
                        say(f"      {label:<5}{' '.join(s['argv'])}")
        except (RuntimeError, OSError, KeyError, IndexError) as e:
            bad = 2
            say(f"fail  {name}: {e}")
    return bad


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.cmd == "init":
            path = Path(args.config)
            if path.exists():
                raise ConfigError(f"{path} already exists")
            path.write_text(scaffold.build(args.url, args.openapi, args.compose))
            say(f"Wrote {path}. Edit the targets, then run `faultpilot check` and `faultpilot ui`.")
            return 0
        if args.cmd == "check":
            return check(args)
        if args.cmd == "demo":
            demo.start()
            cfg = Config.load_file(demo.CONFIG)
            workdir = Path.cwd() / ".faultpilot"
        else:
            cfg = Config.load_file(args.config, args.env)
            workdir = cfg.root / ".faultpilot"
        if args.cmd == "preflight":
            return preflight(cfg)
        if args.cmd == "heal":
            undone = Injector(cfg.targets, None, workdir).heal()
            for f in undone:
                say(f"Undone: {describe(f)}")
            if not undone:
                say("Nothing to undo.")
            return 0
        if args.cmd == "score":
            return score(coverage(cfg, load_history(cfg, workdir)))
        if args.cmd == "plan":
            planner = make_planner(cfg, not args.no_ai)
            history = [] if args.fresh else Engine(cfg, workdir, args.k6).history
            plan = planner.propose(history, args.count)
            Path(args.output).write_text(yaml.safe_dump({"experiments": plan["experiments"]}, sort_keys=False))
            say(f"Planner: {planner.name}")
            for i, e in enumerate(plan["experiments"], 1):
                show(e, i)
            say(f"Wrote {args.output}. Review it, then: faultpilot run --plan {args.output}")
            return 0
        with Engine(cfg, workdir, args.k6, progress() if args.cmd != "ui" else None,
                    remember=not args.fresh and args.cmd != "demo") as engine:
            def on_signal(*_):
                if engine.stop_event.is_set() or not engine.lock.locked():
                    raise KeyboardInterrupt
                say("\nStopping and undoing the fault...")
                engine.stop()
                if args.cmd == "ui" or (args.cmd == "demo" and not args.headless):
                    raise KeyboardInterrupt
            signal.signal(signal.SIGINT, on_signal)
            signal.signal(signal.SIGTERM, on_signal)
            if args.cmd == "ui" or (args.cmd == "demo" and not args.headless):
                return cmd_ui(engine, args)
            return cmd_auto(engine, args) if args.cmd in ("auto", "demo") else cmd_run(engine, args)
    except ConfigError as e:
        for x in e.errors:
            print(f"error: {x}", file=sys.stderr)
        return 2
    except (RuntimeError, ValueError, OSError, yaml.YAMLError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
