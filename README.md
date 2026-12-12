# DreamCompiler

Code that rewrites itself: a runtime profiler watches hot paths and
specialises functions — constant folding, branch pruning, type
specialisation, inline caches — behind correctness guards, with deopt
when the profile lies and rollback when it keeps lying.

**Live demo:** https://geltraxgt.github.io/dreamcompiler/
(labelled simulation mirroring the real rules)
**Spec:** [SPEC.md](SPEC.md) · **Contract:** [CONTRACT.md](CONTRACT.md)

> Research example. Toy subset, interpreter-bound, **not a production
> JIT**. Speedups below are against DreamCompiler's own generic
> interpreter, never against CPython.

![Demo, specialised state](docs/screenshots/demo.png)
![Profile, specialise, deopt, rollback](docs/screenshots/demo.gif)

## How it works

1. **Parse, never eval.** Source is parsed with `ast` and validated
   against a restricted subset (one function; assignments, `if`/`while`/
   `for`, returns; whitelisted builtins only). Imports, attributes,
   classes, lambda, comprehensions and friends raise `ValueError` —
   including in dead code.
2. **Profile.** Generic execution is a tree-walking interpreter that
   records argument types/values, branch taken counts and subscript
   keys.
3. **Specialise when hot** (50 calls by default): fold constants, prune
   branches that go one way ≥95% of the time (≥20 observations), add
   exact-type guards for single-type parameters, cache hot subscript
   lookups. Every assumption gets a guard; transforms that cannot be
   made correct are honestly not applied.
4. **Deopt and roll back.** A guard failure runs that call generic and
   counts a deopt. After 8 deopts the specialised code is discarded
   (`rolled_back`) until `reset()` — no re-specialisation thrash.

Correctness invariant: for any arguments, the specialised result equals
the generic result, or the call deopts and runs generic. Equivalence
tests cover guard-failure inputs, not just the hot path.

## Quickstart

```python
from dreamcompiler import DreamFunction

fn = DreamFunction("""
def price(qty, tier):
    if tier == 1:
        return qty * (80 + 10)
    return qty * 120
""")
for qty in range(120):
    fn(qty, 1)            # profile is skewed; function gets hot
print(fn.stats()["state"], fn.stats()["transforms"])
# specialised ['constant-folding', 'branch-pruning', 'type-specialisation']
print(fn(5, 2))           # guard fails -> deopt -> generic -> 600
```

CLI: `./bin/dream demo` walks the whole cycle; `./bin/dream bench`
runs the benchmark (exit codes 0/2/1).

## Benchmark

Synthetic, seeded (20261212), 3,000 calls per workload, minimum of 3
repeats; end-to-end includes profiling + compile amortised. Full data in
[bench/results.json](bench/results.json); reproduce with
`python3 bench/benchmark.py`.

| workload | generic ms | end-to-end ms | steady ms | speedup e2e | compile ms | deopts | outcome |
|---|---:|---:|---:|---:|---:|---:|---|
| branch-skew (~98% one branch) | 362.6 | 336.5 | 350.5 | 1.08× | 0.91 | 8 | **rolled back** |
| type-and-constant | 681.0 | 189.8 | 184.1 | 3.59× | 0.86 | 0 | specialised |
| inline-cache (~97% one key) | 284.4 | 71.8 | 67.9 | 3.96× | 0.56 | 0 | specialised |
| uniform (50/50, unpredictable) | 362.8 | 135.3 | 131.1 | 2.68× | 0.85 | 0 | specialised |
| phase-shift (skew, then hostile) | 352.6 | 205.6 | 199.9 | 1.72× | 0.81 | 8 | **rolled back** |

Honest reading:

- **Branch-skew barely wins and then rolls back.** At 98% skew, the 2%
  cold calls break the branch guard; 8 deopts arrive within 3,000 calls
  and the specialised code is discarded. A 95% pruning threshold with a
  fixed deopt budget is fragile exactly where it looks safest.
- **Uniform was expected to lose and didn't** — because the specialised
  closure tree (slot-resolved locals, no per-node dispatch) is faster
  than the generic tree-walker even with no branch to prune. That says
  more about the generic interpreter's overhead than about prediction.
- Compile cost is sub-millisecond; profiling overhead is inside the
  end-to-end numbers. Every benchmark result is verified against the
  generic semantics or the run fails.

## Tests

```bash
python3 -m unittest discover -s tests -v   # 77 tests
```

Covers subset semantics vs Python reference functions, ~45 rejection
cases, profiler, all four transforms, forced-specialised equivalence
grid including guard-failure inputs, deopt/rollback/reset, benchmark
structure and demo static checks. CI runs Python 3.10 + 3.12.

## Honest limits

- Toy restricted subset; no classes, attributes, comprehensions,
  exceptions or closures in user code.
- Interpreter-bound: specialised code is a closure tree, not machine
  code. Absolute speed is far below CPython; only the *relative*
  specialisation effect is being studied.
- Guards are exact (bool ≠ int); branch pruning needs ≥95% dominance
  and can roll back under mild cold traffic, as measured above.
- Inline cache is per-call and identity-guarded; some subscript sites
  are honestly left uncached when mutation could make it incorrect.
- Step limit (default 1,000,000) raises `RuntimeError` instead of
  looping forever; oversized `**`/repetition are capped too.

## Future work

Adaptive deopt budgets / re-specialisation with a colder profile,
guard weakening, loop specialisation, second implementation against
SPEC.md.

MIT licensed. Part of the crazy-concepts series: spec, working
implementation, honest benchmark — including the losses.
