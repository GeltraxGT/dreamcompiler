# DreamCompiler Specification

| Field | Value |
|---|---|
| Status | Research example; implemented against `CONTRACT.md` (binding) |
| Version | 1 |
| Language | Python 3, standard library only |
| Scope | Profile-guided specialisation of a restricted Python subset |

## Abstract

DreamCompiler is a small runtime that watches how a function is actually
called, then rewrites ("specialises") it for the inputs it actually sees:
folding constants, pruning branches that almost always go one way, assuming
stable argument types, and caching hot subscript lookups. Every assumption
is protected by a **guard**. When a guard fails, that call **deoptimises**
(deopts) back to the generic version; if guards keep failing, the
specialised version is discarded entirely (**rollback**) and the function
stays generic.

**Honesty statement.** This is a toy, interpreter-bound research example of
profile-guided specialisation — the idea behind real JIT compilers — not a
production JIT. It interprets a restricted subset of Python, so it will be
far slower than CPython executing the same function natively. Speedups
reported by the benchmark are *relative to DreamCompiler's own generic
interpreter*, never relative to CPython. See §10.

## 1. Terminology

- **Generic version** — the function interpreted exactly as written, with
  profiling instrumentation.
- **Specialised version** — a rewritten form of the function built from the
  observed profile, valid only while its guards hold.
- **Profile** — counters gathered while running the generic version
  (argument types/values, branch outcomes, subscript keys).
- **Guard** — a cheap check, evaluated before/at specialised execution,
  that an assumption baked into the specialised version still holds.
- **Deopt** — a guard failure: the current call is executed by the generic
  version instead, and the deopt counter increments.
- **Rollback** — after too many deopts, the specialised version is thrown
  away permanently (until `reset()`), to avoid thrashing.
- **Hot** — called at least `hot_threshold` times (default 50).

## 2. Restricted subset

A source string contains **exactly one top-level function definition** with
positional parameters only: no defaults, no `*args`/`**kwargs`, no
decorators. Annotations are not required and carry no meaning.

### 2.1 Statements

Assignment, augmented assignment (`+=`, `-=`, …), `if`/`else`, `while`,
`for` over `range(...)` or a name/literal sequence, `return`, expression
statement, `break`, `continue`, `pass`.

### 2.2 Expressions

Constants (`int`, `float`, `str`, `bool`, `None`), names, binary operators
(`+ - * / // % **`), unary operators (`- + not`), boolean operators
(`and`, `or`), comparisons (including chained, e.g. `1 < x < 10`),
conditional expressions (`a if cond else b`), calls to whitelisted builtins
only (`abs min max len range int float str bool`), subscripts, and
list/tuple/dict literals with indexing.

### 2.3 Rejected constructs

Everything else raises `ValueError` **at compile time**, including in dead
code that would never execute: imports, attribute access, classes, lambda,
comprehensions, `try`, `with`, `yield`, `global`/`nonlocal`, dunder names,
and any call to a non-whitelisted function. Validation walks the whole AST
before any execution, so a forbidden construct cannot hide behind a branch
that is never taken.

### 2.4 Semantics

Semantics must match CPython for the subset: floor-division and modulo sign
rules (`-7 // 2 == -4`, `-7 % 2 == 1`), short-circuit evaluation of
`and`/`or` and chained comparisons, and Python truthiness. Calling with
the wrong number of arguments raises `TypeError`.

### 2.5 Step limit

Each call is limited to a step budget (default 1,000,000 interpreter steps).
Exceeding it raises `RuntimeError` instead of looping forever. The limit
applies equally to generic and specialised execution.

### 2.6 Safety model

User source is never passed to `eval` or `exec`. It is parsed with the
`ast` module, validated against §2.1–2.3, and interpreted/compiled to
DreamCompiler's own instruction form. The only callable names are the
whitelisted builtins in §2.2.

## 3. Public API

```python
from dreamcompiler import DreamFunction, compile_function

fn = DreamFunction(source, name=None, hot_threshold=50, deopt_limit=8)
result = fn(*args)                    # generic until hot, then specialised
report = fn.specialise(force=False)   # dict; no-op if not hot and not force
fn.stats()        # -> dict, see below
fn.source         # -> str, the original source
fn.specialised_source  # -> str | None, ast.unparse of specialised AST
fn.reset()        # back to generic, profile cleared
compile_function(source, **kw)  # convenience alias for DreamFunction
```

`name` selects which function in the source to use (default: the
only/first definition).

`stats()` returns a dict with at least:

| Key | Meaning |
|---|---|
| `calls` | total calls |
| `generic_calls` | calls executed by the generic version |
| `specialised_calls` | calls executed by the specialised version |
| `deopts` | guard failures that fell back to generic |
| `rollbacks` | times the specialised version was discarded |
| `state` | `"generic"`, `"specialised"`, or `"rolled_back"` |
| `guards` | list of human-readable guard strings |
| `transforms` | list of applied transform names (§5) |

`specialise()` returns a report dict with at least
`{"applied": [...], "guards": [...], "state": ..., "reason": str}`.
On a rolled-back function it is a no-op whose report says so.

## 4. Profiler

While running generic (and, for accounting, on every call), the profiler
records per call:

- **Argument types** per parameter, and value counts for hashable scalar
  arguments;
- **Branch outcomes** — taken/not-taken counts per `if` and conditional
  expression node;
- **Subscript keys** — counts where the key is a scalar.

Profiling overhead is real work on every generic call and is part of the
honest benchmark story (§9): end-to-end timing includes it, amortised over
the measured calls.

## 5. Specialisation transforms

Specialisation is attempted when `calls >= hot_threshold` (checked after a
call) or on `specialise(force=True)`. Transform names are contractual; each
applied transform is reported by name in `stats()["transforms"]` and in the
`specialise()` report. A transform whose evidence threshold is not met is
simply not applied — it is never reported as applied without being applied.

### 5.1 `constant-folding`

Constant subexpressions in the AST are folded at specialisation time
(e.g. `x * (2 + 3) + 10 * 10` becomes `x * 5 + 100`). Folding must preserve
CPython semantics, including for `/`, `//`, and `%` with negative operands,
and must not fold an expression whose evaluation would raise (e.g. `1 // 0`
stays unfolded so the error surfaces at call time, as in CPython).

### 5.2 `branch-pruning`

An `if` whose condition profile is **≥95% one way** over **at least 20
observations** is pruned to the hot side. The pruned branch is protected by
a guard that re-checks the original condition cheaply — or, when the
condition is a simple parameter comparison, a parameter-value guard.
Guard failure is a deopt (§6): that call runs generic.

### 5.3 `type-specialisation`

A parameter observed as a single type in **≥95% of at least 20 calls** gets
a type guard. Specialised execution may use fast paths for that type (for
example slot-resolved locals or integer arithmetic). Guard failure is a
deopt. Note that `bool` is a subclass of `int` in Python; treating them as
the same observed type would be a correctness bug, so they must be
distinguished.

### 5.4 `inline-cache`

A subscript site whose key is **≥95% one scalar value** may cache the
looked-up value behind a guard on container identity/version or key
equality. Guard failure deopts, or is handled as a cache miss that stays
correct. If this cannot be made correct simply, the transform is reported
as **not applied** rather than faked.

### 5.5 Correctness invariant

> For any arguments, the specialised result equals the generic result, or
> the call deopts and runs generic.

This invariant covers guard-failure inputs, not just hot-path inputs.
Equivalence tests must exercise inputs that break each guard.

## 6. Guards, deopt, and rollback

State machine:

```
            calls >= hot_threshold
  generic ─────────────────────────▶ specialised
     ▲                                    │
     │                                    │ guard failure (per call):
     │                                    │   run generic, deopts += 1
     │                                    ▼
     │                              deopts >= deopt_limit
     │                                    │
     └──────────── reset() ────── rolled_back
```

- **Guard failure** on a specialised call: that call runs generic (so its
  result is always correct), `deopts` increments, and the function remains
  specialised for the next call.
- **Rollback**: after `deopt_limit` deopts (default 8), the state becomes
  `rolled_back`, the specialised code is discarded, `rollbacks`
  increments, and the function stays generic until `reset()`. There is no
  re-specialisation thrash: `specialise()` on a rolled-back function is a
  no-op returning a report saying so, even with `force=True` semantics as
  specified by the contract (reset is the only way back).
- **`reset()`** returns the function to `generic`, clears the profile, and
  allows the whole cycle to start again.

Rollback exists because a profile can lie: a function whose inputs shift
phase (e.g. `tier == 1` for the first thousand calls, then `tier == 2`
forever) would otherwise deopt on every call, paying guard + generic cost
forever. Rolling back bounds that loss.

## 7. Worked example

```python
from dreamcompiler import DreamFunction

fn = DreamFunction("""
def price(qty, tier):
    if tier == 1:
        return qty * (80 + 10)
    return qty * 120
""")

for q in range(120):
    fn(q, 1)          # profile: tier is always 1, both args int

fn.stats()
# state: "specialised"; transforms may include "constant-folding",
# "branch-pruning", "type-specialisation"; guards describe the
# tier/type assumptions in words.

fn(3, 2)              # guard fails -> deopt, generic result 360
# Repeat guard failures deopt_limit times -> state "rolled_back".
```

`bin/dream demo` runs exactly this story against the real core and prints
the actual stats; it asserts nothing about which transforms fire.

## 8. CLI

```
bin/dream demo            # narrated run against the real core
bin/dream bench [args]    # forwards to bench/benchmark.py
bin/dream --help          # usage
```

Exit codes: `0` success, `2` usage error (unknown/missing command), `1`
runtime failure (including "core package not present yet", which is the
expected state before integration merges the core slice).

## 9. Benchmark methodology

`python3 bench/benchmark.py` writes `bench/results.json` and prints a
table. Workloads are **synthetic** and generated from deterministic seeds;
the results file says so and records the seed, call count, repeat count,
Python version, and platform.

### 9.1 Workloads

Skewed workloads where specialisation should help:

- **branch-skew** — one branch taken ~98% of the time;
- **type-and-constant** — integer-only arithmetic with foldable constants;
- **inline-cache** — one subscript key dominating lookups into the same
  table.

And workloads where it should not, reported with the same prominence:

- **uniform** — branch outcome and argument types alternate evenly, so no
  ≥95% assumption is available; specialisation should gain ~nothing and
  end-to-end may be slower than static generic once profiling is counted;
- **phase-shift** — inputs are skewed long enough to specialise, then shift
  so guards fail, deopts accumulate, and rollback fires.

### 9.2 What is compared

For each workload, over the same deterministic argument sequence:

1. **Static generic** — `hot_threshold` set huge, so the function never
   specialises (the contract's `hot_threshold=inf` equivalent). This is
   the baseline.
2. **End-to-end** — a fresh `DreamFunction` with default thresholds, timed
   over all calls, so profiling and compile cost are included and
   amortised over the call count.
3. **Specialised steady-state** — warmed up first (untimed), then timed
   over the same calls. If the workload never specialises (e.g. uniform),
   the steady-state number is whatever state it reached, and the reported
   `state`/`transforms` fields say so.

Each timing is the minimum over `--repeats` runs (default 3) to reduce
scheduler noise; correctness is verified by comparing every result against
the static-generic results, and any mismatch fails the benchmark.

### 9.3 Reported numbers

Per workload: generic / end-to-end / steady-state milliseconds, speedups
(generic ÷ end-to-end and generic ÷ steady-state), compile cost in
milliseconds (timing `specialise(force=True)` after profiling with
specialisation suppressed, so the measurement is the rewrite itself, not a
no-op), deopt count and deopt rate (deopts ÷ measured calls in the
end-to-end run), rollbacks, final state, applied transforms, and guards.

A speedup below 1.0 is a legitimate, reportable result — for the uniform
and phase-shift workloads it is the expected one. Numbers are generated at
integration time against the real core; this repository must never contain
hand-written benchmark results. Until then `bench/results.json` is a
placeholder that says so.

## 10. Honesty and limitations

- **Interpreter-bound.** Both generic and specialised versions run inside
  DreamCompiler's own interpreter. A 2× speedup here means "half the
  interpreter work", not "competitive with CPython", let alone with a real
  JIT that emits machine code.
- **Toy subset.** No classes, imports, attributes, closures, comprehensions,
  exceptions, or generators (§2.3). Real programs do not fit.
- **Profile quality decides everything.** Skewed, stable inputs are where
  specialisation wins; uniform or shifting inputs gain nothing and can
  lose, which is why the benchmark includes them.
- **Thresholds are heuristics.** 95% / 20 observations / `hot_threshold=50`
  / `deopt_limit=8` are round numbers chosen to make the mechanism visible,
  not tuned values.
- **Synthetic workloads.** Benchmark inputs are generated from seeds, not
  captured from a real program. They demonstrate the mechanism; they do not
  predict performance on any real workload.
- **Single-threaded, single-process.** No concurrency story; profiles are
  per-`DreamFunction` and die with the object.

## 11. Non-goals

Native code generation, CPython bytecode emission, cross-function inlining,
on-stack replacement, deopt into a partially executed frame, persistence of
profiles across processes, and any claim of production readiness.

## 12. Open questions

- Should `inline-cache` guard on container identity, a version counter, or
  key equality when the container is mutated between calls? (Correctness
  first: not applied is an acceptable answer, §5.4.)
- Is a per-transform deopt budget better than one global `deopt_limit`?
- Should re-specialisation after rollback be allowed after a long generic
  phase, or is `reset()`-only the right anti-thrash rule?
