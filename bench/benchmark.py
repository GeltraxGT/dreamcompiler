#!/usr/bin/env python3
"""DreamCompiler benchmark — synthetic, seeded, honest about losing.

Compares, per workload, over the same deterministic argument sequence:

1. static generic   -- hot_threshold huge, never specialises (baseline)
2. end-to-end       -- fresh DreamFunction, default thresholds; profiling
                       and compile cost included, amortised over the calls
3. steady-state     -- warmed up untimed, then timed

Workloads include skewed inputs where specialisation should help and
uniform / phase-shift inputs where it should not. A speedup below 1.0 is
a legitimate result and is reported as-is.

Requires the real ``dreamcompiler`` core package (Slice A). If it is not
present yet (pre-integration), this fails clearly with exit code 1 rather
than inventing numbers.

Usage: python3 bench/benchmark.py [--calls N] [--repeats R] [--seed S]
                                  [--output PATH]
Writes bench/results.json (or --output) and prints a table.
"""

from __future__ import annotations

import argparse
import json
import platform
import random
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# hot_threshold=inf equivalent (contract): large enough to never trigger,
# without relying on float('inf') being accepted by the core.
NEVER_HOT = 10**18

DEFAULT_CALLS = 3000
DEFAULT_REPEATS = 3
DEFAULT_SEED = 20261212
WARMUP_CALLS = 200  # >= branch/type evidence minimums (20 obs, 95%)


# --------------------------------------------------------------------------
# Workloads. Each: name, description, expectation, source, arg generator.
# Generators take (rng, n) and return a list of argument tuples. All inputs
# are synthetic and fully determined by the seed.
# --------------------------------------------------------------------------

def _branch_skew_args(rng: random.Random, n: int):
    # tier == 1 about 98% of the time: branch-pruning territory.
    return [(rng.randint(1, 500), 1 if rng.random() < 0.98 else 2)
            for _ in range(n)]


def _type_constant_args(rng: random.Random, n: int):
    # Always int: type-specialisation + constant-folding territory.
    return [(rng.randint(1, 1000),) for _ in range(n)]


_TABLE = {"rate": 7, "fee": 3, "tax": 11, "cap": 100}


def _inline_cache_args(rng: random.Random, n: int):
    # Same table object, key "rate" about 97% of the time.
    keys = ["rate", "fee", "tax", "cap"]
    return [(_TABLE, "rate" if rng.random() < 0.97 else rng.choice(keys))
            for _ in range(n)]


def _uniform_args(rng: random.Random, n: int):
    # Branch alternates evenly and x alternates int/float: no >=95%
    # assumption exists, so specialisation should gain ~nothing and
    # end-to-end may lose to profiling overhead. That is the point.
    args = []
    for i in range(n):
        x = rng.randint(1, 500) if i % 2 == 0 else rng.uniform(1, 500)
        args.append((x, 1 if i % 2 == 0 else 2))
    return args


def _phase_shift_args(rng: random.Random, n: int):
    # First 60% skewed to tier 1 (long enough to specialise), then the
    # profile lies: tier 2 forever. Expect deopts, then rollback.
    cut = int(n * 0.6)
    return [(rng.randint(1, 500), 1 if i < cut else 2) for i in range(n)]


WORKLOADS = [
    {
        "name": "branch-skew",
        "description": "tier==1 on ~98% of calls; looped branchy arithmetic",
        "expectation": "specialisation should help (branch-pruning)",
        "source": (
            "def score(x, tier):\n"
            "    total = 0\n"
            "    for i in range(20):\n"
            "        if tier == 1:\n"
            "            total += x * 2 + i\n"
            "        else:\n"
            "            total += x - i * 3\n"
            "    return total\n"
        ),
        "args": _branch_skew_args,
    },
    {
        "name": "type-and-constant",
        "description": "int-only polynomial with foldable constant subexpressions",
        "expectation": "specialisation should help (type + constant folding)",
        "source": (
            "def poly(x):\n"
            "    total = 0\n"
            "    for i in range(20):\n"
            "        total += x * x * (1 + 2) + x * (4 + 5) + 10 * 10 + i\n"
            "    return total\n"
        ),
        "args": _type_constant_args,
    },
    {
        "name": "inline-cache",
        "description": "same dict, key 'rate' on ~97% of calls",
        "expectation": "specialisation may help (inline-cache, if applied)",
        "source": (
            "def lookup(table, key):\n"
            "    total = 0\n"
            "    for i in range(20):\n"
            "        total += table[key] + i\n"
            "    return total\n"
        ),
        "args": _inline_cache_args,
    },
    {
        "name": "uniform",
        "description": "branch and arg type alternate 50/50; nothing is predictable",
        "expectation": "specialisation should NOT help; end-to-end may lose",
        "source": (
            "def score(x, tier):\n"
            "    total = 0\n"
            "    for i in range(20):\n"
            "        if tier == 1:\n"
            "            total += x * 2 + i\n"
            "        else:\n"
            "            total += x - i * 3\n"
            "    return total\n"
        ),
        "args": _uniform_args,
    },
    {
        "name": "phase-shift",
        "description": "tier==1 for 60% of calls, then tier==2 forever",
        "expectation": "deopts then rollback; end-to-end may lose",
        "source": (
            "def score(x, tier):\n"
            "    total = 0\n"
            "    for i in range(20):\n"
            "        if tier == 1:\n"
            "            total += x * 2 + i\n"
            "        else:\n"
            "            total += x - i * 3\n"
            "    return total\n"
        ),
        "args": _phase_shift_args,
    },
]


def generate_args(workload: dict, seed: int, n: int):
    """Deterministic argument sequence for one workload."""
    rng = random.Random(f"{seed}:{workload['name']}")
    return workload["args"](rng, n)


def speedup(baseline_ms: float, candidate_ms: float) -> float:
    """>1 means candidate is faster than baseline; <1 means it lost."""
    if candidate_ms <= 0:
        raise ValueError("candidate_ms must be positive")
    return baseline_ms / candidate_ms


def _load_core():
    """Import the real core, or raise a clear, actionable error."""
    try:
        from dreamcompiler import DreamFunction
    except ImportError as exc:
        raise RuntimeError(
            "dreamcompiler core package not found. The benchmark measures "
            "the real core (Slice A) and refuses to fabricate numbers; "
            "run it after integration merges the core into this repo. "
            f"(import error: {exc})"
        ) from exc
    return DreamFunction


def _timed_run(fn, args):
    start = time.perf_counter()
    results = [fn(*a) for a in args]
    return (time.perf_counter() - start) * 1000.0, results


def _measure_compile_ms(DreamFunction, workload, warmup_args) -> float:
    """Time specialise(force=True) after profiling with auto-specialisation
    suppressed, so this is the rewrite cost, not a no-op."""
    fn = DreamFunction(workload["source"], hot_threshold=NEVER_HOT)
    for a in warmup_args:
        fn(*a)
    start = time.perf_counter()
    fn.specialise(force=True)
    return (time.perf_counter() - start) * 1000.0


def run_workload(DreamFunction, workload: dict, seed: int, calls: int,
                 repeats: int) -> dict:
    args = generate_args(workload, seed, calls)
    # Warm up on the head of the same sequence: for phase-shift that is
    # the skewed phase, so steady-state timing includes the shift, the
    # deopts, and the rollback rather than hiding them in warmup.
    warmup_args = (args * (WARMUP_CALLS // max(1, len(args)) + 1))[:WARMUP_CALLS]

    # 1. Static generic baseline (also the correctness reference).
    generic_ms, reference = None, None
    for _ in range(repeats):
        fn = DreamFunction(workload["source"], hot_threshold=NEVER_HOT)
        ms, results = _timed_run(fn, args)
        if generic_ms is None or ms < generic_ms:
            generic_ms, reference = ms, results

    # 2. End-to-end: fresh function, defaults, profiling+compile included.
    e2e_ms, e2e_stats = None, None
    for _ in range(repeats):
        fn = DreamFunction(workload["source"])
        ms, results = _timed_run(fn, args)
        if results != reference:
            raise AssertionError(
                f"{workload['name']}: end-to-end results differ from generic")
        if e2e_ms is None or ms < e2e_ms:
            e2e_ms, e2e_stats = ms, fn.stats()

    # 3. Steady-state: warm up untimed on the same distribution, then time.
    steady_ms, steady_stats = None, None
    for _ in range(repeats):
        fn = DreamFunction(workload["source"])
        for a in warmup_args:
            fn(*a)
        fn.specialise(force=False)  # no-op if already specialised/not hot
        ms, results = _timed_run(fn, args)
        if results != reference:
            raise AssertionError(
                f"{workload['name']}: steady-state results differ from generic")
        if steady_ms is None or ms < steady_ms:
            steady_ms, steady_stats = ms, fn.stats()

    compile_ms = min(
        _measure_compile_ms(DreamFunction, workload, warmup_args)
        for _ in range(repeats))

    deopts = e2e_stats["deopts"]
    return {
        "name": workload["name"],
        "description": workload["description"],
        "expectation": workload["expectation"],
        "calls": calls,
        "generic_ms": round(generic_ms, 3),
        "end_to_end_ms": round(e2e_ms, 3),
        "steady_state_ms": round(steady_ms, 3),
        "speedup_end_to_end": round(speedup(generic_ms, e2e_ms), 3),
        "speedup_steady_state": round(speedup(generic_ms, steady_ms), 3),
        "compile_ms": round(compile_ms, 3),
        "deopts": deopts,
        "deopt_rate": round(deopts / calls, 6) if calls else 0.0,
        "rollbacks": e2e_stats["rollbacks"],
        "end_to_end_state": e2e_stats["state"],
        "steady_state_state": steady_stats["state"],
        "transforms": steady_stats["transforms"],
        "guards": steady_stats["guards"],
        "correctness_verified": True,
    }


def run_benchmark(calls: int = DEFAULT_CALLS, repeats: int = DEFAULT_REPEATS,
                  seed: int = DEFAULT_SEED) -> dict:
    DreamFunction = _load_core()
    return {
        "status": "measured",
        "synthetic": True,
        "note": ("Synthetic seeded workloads. Speedups are relative to "
                 "DreamCompiler's own generic interpreter, not CPython. "
                 "Speedup < 1.0 means specialisation lost; uniform and "
                 "phase-shift are expected to lose or break even."),
        "seed": seed,
        "calls_per_workload": calls,
        "repeats": repeats,
        "timing": "minimum of repeats; perf_counter; end-to-end includes "
                  "profiling + compile amortised over calls",
        "python": platform.python_version(),
        "platform": platform.platform(),
        "workloads": [run_workload(DreamFunction, w, seed, calls, repeats)
                      for w in WORKLOADS],
    }


def format_table(results: dict) -> str:
    header = (f"{'workload':<18} {'generic':>10} {'end2end':>10} "
              f"{'steady':>10} {'sp-e2e':>7} {'sp-steady':>9} "
              f"{'compile':>9} {'deopt%':>7}  state/transforms")
    lines = [
        "DreamCompiler benchmark (synthetic, seeded; ms; speedup vs generic)",
        header,
        "-" * len(header),
    ]
    for w in results["workloads"]:
        lines.append(
            f"{w['name']:<18} {w['generic_ms']:>10.1f} "
            f"{w['end_to_end_ms']:>10.1f} {w['steady_state_ms']:>10.1f} "
            f"{w['speedup_end_to_end']:>7.2f} "
            f"{w['speedup_steady_state']:>9.2f} "
            f"{w['compile_ms']:>9.3f} {w['deopt_rate'] * 100:>6.2f}%  "
            f"{w['steady_state_state']}/{','.join(w['transforms']) or 'none'}"
        )
    lines.append(
        "Speedup < 1.00 = specialisation lost (expected for uniform / "
        "phase-shift).")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="benchmark.py",
        description="DreamCompiler synthetic benchmark (see SPEC.md §9).")
    parser.add_argument("--calls", type=int, default=DEFAULT_CALLS,
                        help=f"calls per workload (default {DEFAULT_CALLS})")
    parser.add_argument("--repeats", type=int, default=DEFAULT_REPEATS,
                        help=f"timing repeats, min taken (default {DEFAULT_REPEATS})")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED,
                        help=f"deterministic seed (default {DEFAULT_SEED})")
    parser.add_argument("--output", type=Path,
                        default=REPO_ROOT / "bench" / "results.json",
                        help="where to write results JSON")
    args = parser.parse_args(argv)
    if args.calls <= 0 or args.repeats <= 0:
        parser.error("--calls and --repeats must be positive")  # exits 2

    try:
        results = run_benchmark(calls=args.calls, repeats=args.repeats,
                                seed=args.seed)
    except RuntimeError as exc:  # core absent: fail clearly, write nothing
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except AssertionError as exc:  # correctness invariant broken
        print(f"error: correctness check failed: {exc}", file=sys.stderr)
        return 1

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(results, indent=2) + "\n",
                           encoding="utf-8")
    print(format_table(results))
    print(f"\nWrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
