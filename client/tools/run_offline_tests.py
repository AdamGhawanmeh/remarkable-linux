#!/usr/bin/env python3
"""Run the offline unittest suite (client/tests/test_*_offline.py) in parallel.

    client/.venv/bin/python -I client/tools/run_offline_tests.py -j 4
    client/.venv/bin/python -I client/tools/run_offline_tests.py -j 8 test_layers_offline test_quick_offline
    client/.venv/bin/python -I client/tools/run_offline_tests.py -k 'test_sync_*_offline.py' --verbose

Every test module runs in its own interpreter (`python -I run_offline_tests.py --worker
MODULE`), the slowest modules first (durations of earlier runs are kept in
~/.cache/rm-offline-tests/timings.json, or under $XDG_CACHE_HOME if you set it; --no-timings
turns that off). Options: -j/--jobs, -k/--pattern, --timeout (seconds per module),
--python, --verbose (print each module's own output when it finishes), positional module
names to run only those.

Isolation:
  - each worker gets its own XDG_CONFIG_HOME, XDG_CACHE_HOME, XDG_DATA_HOME,
    XDG_RUNTIME_DIR (mode 0700) and TMPDIR under one temporary directory, so the tests can
    never touch ~/.config or ~/.cache/remarkable-linux; the directory is deleted at the end,
    also after Ctrl+C, SIGTERM or SIGHUP (e.g. from an outer `timeout`): then every running
    worker's process group gets SIGTERM, SIGKILL two seconds later, and the exit status is
    130 (Ctrl+C) or 128+signal (143 for SIGTERM); a module that exceeds --timeout has its
    whole process group killed;
  - QT_QPA_PLATFORM is offscreen in every worker;
  - the Qt resource pack (client/src/assets/remarkable.rcc) is made fresh once, up front,
    in the parent, so the workers never rebuild it (and never race on it);
  - nothing is written outside the temporary directory but the timings file.

Hang diagnostics: a worker enables faulthandler (all threads) and arms
faulthandler.dump_traceback_later(max(30, timeout - 30), exit=False), the timeout being
passed in the RM_WORKER_TIMEOUT environment variable. A module that hangs therefore writes
every thread's Python stack to its stderr half a minute before the parent kills it, and for
a timed-out module the parent's report shows the last 150 lines of its output, which
include that dump.

test_auth.py and test_sync.py are manual live-cloud tools and are never run, whatever the
pattern.

Exit status: 0 if every module succeeded, 1 if any failed, errored, timed out or crashed,
2 if the run could not be set up.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "client" / "src"
TESTS = REPO / "client" / "tests"
NEVER = {"test_auth", "test_sync"}
RESULT_TAG = "@@RESULT@@"
TIMEOUT_ENV = "RM_WORKER_TIMEOUT"

# Run in the parent (python -I -c) before any worker: make remarkable.rcc fresh the way
# ui.quick.assets.register_resources does, without registering it. No Qt resource call
# needs the application, but importing ui.quick.app is done under a QGuiApplication, as
# the app and the tests do.
PREPARE = """
import sys
sys.path.insert(0, sys.argv[1])
from PySide6.QtGui import QGuiApplication
app = QGuiApplication(sys.argv[:1])
from ui.quick import assets
from ui.quick.app import OVERRIDES
stamp = assets._stamp(OVERRIDES)
stamp_file = assets.RCC_FILE.with_name(assets.RCC_FILE.name + ".stamp")
if not assets.RCC_FILE.exists() or not stamp_file.exists() or stamp_file.read_text() != stamp:
    assets.build_rcc(assets.RCC_FILE, overrides=OVERRIDES)
    stamp_file.write_text(stamp)
    print("remarkable.rcc rebuilt")
else:
    print("remarkable.rcc is fresh")
del app
"""


# --------------------------------------------------------------------------- worker

def worker(module: str, verbose: bool) -> int:
    sys.path.insert(0, str(TESTS))
    sys.path.insert(0, str(SRC))
    import faulthandler
    faulthandler.enable(all_threads=True)
    try:
        timeout = float(os.environ.get(TIMEOUT_ENV, "900"))
    except ValueError:
        timeout = 900.0
    faulthandler.dump_traceback_later(max(30.0, timeout - 30.0), exit=False)
    result = None
    try:
        suite = unittest.defaultTestLoader.loadTestsFromName(module)
        runner = unittest.TextTestRunner(stream=sys.stderr, verbosity=2 if verbose else 1)
        result = runner.run(suite)
    except BaseException:  # noqa: BLE001 - an import that dies must still give a result
        import traceback
        payload = {"testsRun": 0, "failures": [], "errors": [[module, traceback.format_exc()]],
                   "skipped": 0, "expectedFailures": 0, "unexpectedSuccesses": 0}
        ok = False
    else:
        payload = {
            "testsRun": result.testsRun,
            "failures": [[test.id(), text] for test, text in result.failures],
            "errors": [[test.id(), text] for test, text in result.errors],
            "skipped": len(result.skipped),
            "expectedFailures": len(result.expectedFailures),
            "unexpectedSuccesses": len(result.unexpectedSuccesses),
        }
        ok = result.wasSuccessful()
    sys.stderr.flush()
    sys.stdout.write("\n" + RESULT_TAG + " " + json.dumps(payload) + "\n")
    sys.stdout.flush()
    return 0 if ok else 1


# --------------------------------------------------------------------------- parent

def discover(pattern: str, names: list[str]) -> list[str]:
    if names:
        found = []
        for name in names:
            name = name[:-3] if name.endswith(".py") else name
            if name in NEVER:
                raise SystemExit(f"{name} is a manual live-cloud tool and is never run")
            if not (TESTS / f"{name}.py").is_file():
                raise SystemExit(f"no such test module: {name}")
            if name not in found:
                found.append(name)
        return found
    return sorted(p.stem for p in TESTS.glob(pattern) if p.is_file() and p.stem not in NEVER)


def timings_file() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "rm-offline-tests" / "timings.json"


def load_timings(path: Path) -> dict[str, float]:
    try:
        data = json.loads(path.read_text())
        return {k: float(v) for k, v in data.items()}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def save_timings(path: Path, timings: dict[str, float]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(timings, indent=1, sort_keys=True))
        os.replace(tmp, path)
    except OSError as e:
        print(f"(could not write {path}: {e})", file=sys.stderr)


def order(modules: list[str], timings: dict[str, float]) -> list[str]:
    known = sorted((m for m in modules if m in timings), key=lambda m: -timings[m])
    unknown = sorted((m for m in modules if m not in timings),
                     key=lambda m: -(TESTS / f"{m}.py").stat().st_size)
    return unknown + known


def tail(text: str, lines: int = 60) -> str:
    return "\n".join(text.splitlines()[-lines:])


class Runner:
    def __init__(self, python: str, root: Path, timeout: float, verbose: bool) -> None:
        self.python, self.root, self.timeout, self.verbose = python, root, timeout, verbose
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.procs: set[subprocess.Popen] = set()

    def env(self, module: str) -> dict[str, str]:
        base = self.root / module
        env = dict(os.environ)
        env["QT_QPA_PLATFORM"] = "offscreen"
        env[TIMEOUT_ENV] = f"{self.timeout:g}"
        for var, sub in (("XDG_CONFIG_HOME", "config"), ("XDG_CACHE_HOME", "cache"),
                         ("XDG_DATA_HOME", "data"), ("XDG_RUNTIME_DIR", "run"), ("TMPDIR", "tmp")):
            path = base / sub
            path.mkdir(parents=True, exist_ok=True)
            env[var] = str(path)
        (base / "run").chmod(0o700)
        return env

    def kill_all(self, grace: float = 2.0) -> None:
        """SIGTERM every running worker's process group, SIGKILL what is left after `grace`."""
        with self.lock:
            procs = list(self.procs)
        for proc in procs:
            kill(proc, signal.SIGTERM)
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline and any(p.poll() is None for p in procs):
            time.sleep(0.05)
        for proc in procs:      # also the group's other members, when the leader is already gone
            kill(proc)

    def run(self, module: str) -> dict:
        started = time.monotonic()
        info: dict = {"module": module, "duration": 0.0, "result": None, "note": "", "out": "", "err": ""}
        if self.stop.is_set():
            info["note"] = "skipped"
            return info
        cmd = [self.python, "-I", str(Path(__file__).resolve()), "--worker", module]
        if self.verbose:
            cmd.append("--verbose")
        timed_out = False
        proc = subprocess.Popen(cmd, env=self.env(module), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        with self.lock:
            self.procs.add(proc)
            if self.stop.is_set():      # started while the run was being torn down
                kill(proc)
        try:
            try:
                out, err = proc.communicate(timeout=self.timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                kill(proc)
                out, err = proc.communicate()
        finally:
            with self.lock:
                self.procs.discard(proc)
        info["duration"] = time.monotonic() - started
        info["out"], info["err"] = out.decode(errors="replace"), err.decode(errors="replace")
        if timed_out:
            info["note"] = f"timed out after {self.timeout:g}s"
            info["result"] = synthetic(module, f"{info['note']}\n" + tail(info["err"] + info["out"], 150))
            return info
        for line in reversed(info["out"].splitlines()):
            if line.startswith(RESULT_TAG + " "):
                try:
                    info["result"] = json.loads(line[len(RESULT_TAG) + 1:])
                except ValueError:
                    pass
                break
        if info["result"] is None:
            info["note"] = f"no result (exit status {proc.returncode})"
            info["result"] = synthetic(module, f"{info['note']}; last lines of stderr:\n" + tail(info["err"]))
        return info


def kill(proc: subprocess.Popen, sig: int = signal.SIGKILL) -> None:
    """Signal the worker's whole process group (it is its own session leader)."""
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        try:
            proc.send_signal(sig)
        except OSError:
            pass


class Terminated(KeyboardInterrupt):
    """Raised in the main thread by SIGTERM/SIGHUP so the Ctrl+C cleanup path runs."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


def _terminate(signum, _frame) -> None:
    for sig in (signal.SIGTERM, signal.SIGHUP):     # a second signal must not break the cleanup
        signal.signal(sig, signal.SIG_IGN)
    raise Terminated(signum)


def synthetic(module: str, text: str) -> dict:
    return {"testsRun": 0, "failures": [], "errors": [[module, text]], "skipped": 0,
            "expectedFailures": 0, "unexpectedSuccesses": 0}


def prepare_resources(python: str) -> int:
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    try:
        done = subprocess.run([python, "-I", "-c", PREPARE, str(SRC)], env=env, capture_output=True,
                              text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"cannot prepare the Qt resources: {e}", file=sys.stderr)
        return 2
    if done.returncode != 0:
        print("cannot prepare the Qt resources:\n" + done.stdout + done.stderr, file=sys.stderr)
        return 2
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Run the offline unittest suite in parallel.")
    ap.add_argument("modules", nargs="*", help="test module names to run (default: all matching -k)")
    ap.add_argument("-j", "--jobs", type=int, default=4)
    ap.add_argument("-k", "--pattern", default="test_*_offline.py")
    ap.add_argument("--timeout", type=float, default=900, help="seconds per module")
    ap.add_argument("--python", default=str(REPO / "client" / ".venv" / "bin" / "python"))
    ap.add_argument("--verbose", action="store_true", help="show each module's own output")
    ap.add_argument("--no-timings", action="store_true", help="do not read or write the timings file")
    ap.add_argument("--worker", metavar="MODULE", help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.worker:
        return worker(args.worker, args.verbose)
    if args.jobs < 1:
        ap.error("--jobs must be at least 1")
    try:
        modules = discover(args.pattern, args.modules)
    except SystemExit as e:
        print(e, file=sys.stderr)
        return 2
    if not modules:
        print("no test modules found", file=sys.stderr)
        return 2
    if not Path(args.python).exists():
        print(f"python not found: {args.python}", file=sys.stderr)
        return 2

    tfile = timings_file()          # from the real environment, before any override
    timings = {} if args.no_timings else load_timings(tfile)

    code = prepare_resources(args.python)
    if code:
        return code

    queue = order(modules, timings)
    total = len(queue)
    root = Path(tempfile.mkdtemp(prefix="rm-offline-"))
    runner = Runner(args.python, root, args.timeout, args.verbose)
    results: list[dict] = []
    started = time.monotonic()
    interrupted = False
    exit_code = 130
    signal.signal(signal.SIGTERM, _terminate)
    signal.signal(signal.SIGHUP, _terminate)
    executor = ThreadPoolExecutor(max_workers=args.jobs)
    try:
        futures = [executor.submit(runner.run, m) for m in queue]
        for done, future in enumerate(as_completed(futures), 1):
            info = future.result()
            results.append(info)
            res = info["result"] or synthetic(info["module"], "skipped")
            bad = bool(res["failures"] or res["errors"])
            status = "ok" if not bad else f"FAIL ({len(res['failures'])} failures, {len(res['errors'])} errors)"
            if info["note"]:
                status += f" [{info['note']}]"
            print(f"[{done}/{total}] {info['module']}  {info['duration']:.1f}s  {status}", flush=True)
            if args.verbose and info["err"]:
                print(info["err"].rstrip(), flush=True)
    except KeyboardInterrupt as e:
        interrupted = True
        if isinstance(e, Terminated):
            exit_code = 128 + e.signum
        runner.stop.set()
        print("\ninterrupted; stopping the running modules", file=sys.stderr)
    finally:
        runner.stop.set()
        runner.kill_all()
        # The workers are dead, so their threads end by themselves; do not block on them.
        executor.shutdown(wait=False, cancel_futures=True)
        shutil.rmtree(root, ignore_errors=True)
    if interrupted:
        return exit_code
    wall = time.monotonic() - started

    if not args.no_timings:
        merged = dict(timings)
        merged.update({r["module"]: r["duration"] for r in results if not r["note"].startswith("timed out")})
        save_timings(tfile, merged)

    results.sort(key=lambda r: -r["duration"])
    print("\nPer-module time (slowest first)")
    for r in results:
        res = r["result"]
        print(f"  {r['duration']:8.1f}s  {res['testsRun']:5d} tests  {r['module']}")

    keys = ("testsRun", "skipped", "expectedFailures", "unexpectedSuccesses")
    totals = {k: sum(r["result"][k] for r in results) for k in keys}
    failures = sum(len(r["result"]["failures"]) for r in results)
    errors = sum(len(r["result"]["errors"]) for r in results)
    spent = sum(r["duration"] for r in results)
    failed_modules = [r for r in results if r["result"]["failures"] or r["result"]["errors"]]
    print(f"\nmodules {len(results)} ({len(failed_modules)} failed), tests run {totals['testsRun']}, "
          f"failures {failures}, errors {errors}, skipped {totals['skipped']}, "
          f"expected failures {totals['expectedFailures']}, "
          f"unexpected successes {totals['unexpectedSuccesses']}")
    print(f"wall time {wall:.1f}s, sum of module times {spent:.1f}s "
          f"(speedup {spent / wall if wall else 0:.1f}x, {args.jobs} jobs)")

    for r in sorted(failed_modules, key=lambda r: r["module"]):
        print(f"\n{'=' * 70}\n{r['module']}")
        for kind in ("failures", "errors"):
            for test_id, text in r["result"][kind]:
                print(f"\n{kind[:-1].upper()}: {test_id}\n{text.rstrip()}")
    print("\nOK" if not failed_modules else "\nFAILED")
    return 1 if failed_modules else 0


if __name__ == "__main__":
    sys.exit(main())
