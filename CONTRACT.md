# DreamCompiler — binding contract

All slices build against this contract. Do not change public names without
coordinator approval. Python stdlib only. Never `eval`/`exec` user source:
parse with `ast`, validate against the restricted subset, interpret/compile
to our own instruction form.

## Restricted subset

One top-level function definition per source string. Positional parameters
only (no defaults, no *args/**kwargs, no decorators, no annotations
required). Statements: assignment, augmented assignment, `if`/`else`,
`while`, `for` over `range(...)` or a name/literal sequence, `return`,
expression statement, `break`, `continue`, `pass`.
Expressions: constants (int/float/str/bool/None), names, binary ops
(`+ - * / // % **`), unary (`- + not`), boolean ops, comparisons
(including chained), conditional expressions, calls to whitelisted builtins
only (`abs min max len range int float str bool`), subscripts, list/tuple/
dict literals, indexing. Everything else (imports, attributes, classes,
lambda, comprehensions, try, with, yield, globals, dunders) raises
`ValueError` at compile time — including in dead code.

A step limit (default 1_000_000 interpreter steps per call) raises
`RuntimeError` instead of looping forever.

## Public API (`dreamcompiler/__init__.py`)

```python
from dreamcompiler import DreamFunction, compile_function

fn = DreamFunction(source, name=None, hot_threshold=50, deopt_limit=8)
# name: which function in source (default: the only/first def)
result = fn(*args)                 # generic until hot, then specialised
report = fn.specialise(force=False)  # dict, see below; no-op if not hot and not force
fn.stats() -> dict with at least:
    calls, generic_calls, specialised_calls, deopts, rollbacks,
    state ("generic" | "specialised" | "rolled_back"),
    guards (list of human-readable guard strings),
    transforms (list of applied transform names)
fn.source -> str                   # original source
fn.specialised_source -> str|None  # ast.unparse of specialised AST, if any
fn.reset()                         # back to generic, profile cleared
compile_function(source, **kw) -> DreamFunction   # convenience alias
```

Wrong argument count raises `TypeError`. Semantics must match CPython for
the subset (integer division, modulo sign, short-circuit, truthiness).

## Profiler

Per call, record: argument types and (for hashable scalars) value counts per
parameter, branch taken/not-taken counts per `if`/conditional node, and
subscript key counts where the key is a scalar. Profiling overhead is part
of the honest benchmark story.

## Specialisation transforms (names are contractual)

Applied when `calls >= hot_threshold` (checked after a call) or on
`specialise(force=True)`. Each applied transform is reported by name:

- `constant-folding` — fold constant subexpressions in the AST.
- `branch-pruning` — an `if` whose condition profile is >=95% one way
  (min 20 observations) is pruned to the hot side, protected by a guard
  re-checking the original condition cheaply (or a parameter-value guard
  when the condition is a simple parameter comparison). Guard failure =
  deopt: that call runs generic, `deopts` increments.
- `type-specialisation` — parameters observed as a single type (>=95%,
  min 20 calls) get a type guard; specialised execution may use fast paths
  for that type (e.g. slot-resolved locals / int arithmetic). Guard
  failure = deopt.
- `inline-cache` — a subscript site whose key is >=95% one scalar value
  caches the looked-up value behind a guard on container identity/version
  or key equality; guard failure = deopt or cache miss handling that stays
  correct. If this cannot be made correct simply, report it as not applied
  rather than faking it.

Correctness invariant: for any arguments, specialised result == generic
result, or the call deopts and runs generic. Equivalence tests must cover
guard-failure inputs, not just hot-path inputs.

## Deopt and rollback

Guard failure on a specialised call: run that call generic, count a deopt.
After `deopt_limit` deopts, roll back: state becomes `rolled_back`,
specialised code discarded, `rollbacks` increments, and the function stays
generic until `reset()` (no re-specialisation thrash). `specialise()` on a
rolled-back function is a no-op returning a report saying so.

`specialise()` report dict: at least
`{"applied": [...], "guards": [...], "state": ..., "reason": str}`.

## Slice ownership

- Slice A (core): `dreamcompiler/` package + `tests/test_core.py`
  (+ more test files if needed, prefixed `test_core`).
- Slice B (spec/bench/CLI): `SPEC.md`, `bench/benchmark.py`,
  `bench/results.json` (generated at integration against real core — do not
  commit fabricated numbers; a placeholder noting generation is fine),
  `bin/dream` CLI (`demo|bench`, exit 0/2/1), `tests/test_bench.py`.
- Slice C (demo): `web/` static demo (index.html + js/css, zero external
  resources), `tests/test_demo.py` (static checks).
- Integration (coordinator): README.md, benchmark run + results, screenshots/
  GIF in `docs/screenshots/`, favicon, Pages.

## Benchmark (Slice B)

Skewed workloads where specialisation should help and at least one where it
should not (uniform/random inputs, guard-hostile). Compare: static generic
(hot_threshold=inf equivalent), DreamCompiler end-to-end including profiling
+ compile cost amortised over N calls, and specialised steady-state.
Report speedup, compile cost (ms), deopt rate. Deterministic seeds,
labelled synthetic. `python3 bench/benchmark.py` writes
`bench/results.json` and prints a table.

## Demo (Slice C)

Static page, labelled simulation mirroring the real rules: a function whose
profile shifts (slider for input skew), branches prune/highlight, guards
shown, deopt flash when input breaks a guard, rollback after repeated
deopts. Loading state first, keyboard + reduced-motion support, status in
words not colour alone, zero external resources.

## Honesty

Toy subset, interpreter-bound: this is a research example of profile-guided
specialisation, not a production JIT. README/SPEC say so plainly.
