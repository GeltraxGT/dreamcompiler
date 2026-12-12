"""Core tests for DreamCompiler slice A.

Equivalence is checked against plain Python reference functions defined
here (never by evaluating the source strings), across hot-path inputs and
guard-failure inputs alike.
"""

import math
import unittest

from dreamcompiler import DreamFunction, compile_function


def train(fn, args, times=30):
    for _ in range(times):
        fn(*args)


class SemanticsTests(unittest.TestCase):
    def assert_matches(self, source, reference, cases, **kwargs):
        fn = DreamFunction(source, **kwargs)
        for args in cases:
            with self.subTest(args=args):
                try:
                    expected = reference(*args)
                except Exception as exc:  # noqa: BLE001 - comparing types
                    with self.assertRaises(type(exc)):
                        fn(*args)
                else:
                    self.assertEqual(fn(*args), expected)
        return fn

    def test_arithmetic(self):
        self.assert_matches(
            "def f(a, b):\n    return a + b * 2 - a / b\n",
            lambda a, b: a + b * 2 - a / b,
            [(3, 2), (-5, 4), (0, 1), (7, -3)],
        )
        # Floor division / modulo sign follow CPython.
        self.assert_matches(
            "def f(a, b):\n    return [a // b, a % b, a ** b]\n",
            lambda a, b: [a // b, a % b, a ** b],
            [(-7, 3), (7, -3), (-7, -3), (2, 10), (5, 0)],
        )

    def test_strings_and_truthiness(self):
        self.assert_matches(
            "def f(s, n):\n    return s * n + str(len(s))\n",
            lambda s, n: s * n + str(len(s)),
            [("ab", 3), ("", 5), ("x", 0)],
        )
        self.assert_matches(
            "def f(x):\n    return x and 'yes' or 'no'\n",
            lambda x: x and "yes" or "no",
            [(1,), (0,), ("",), ("hi",), (None,), ([],), ([1],)],
        )

    def test_boolean_short_circuit_values(self):
        self.assert_matches(
            "def f(a, b):\n    return a or b\n",
            lambda a, b: a or b,
            [(0, "fallback"), ("first", "second"), (None, 0)],
        )
        # Short-circuit must not evaluate the dangerous side.
        fn = DreamFunction("def f(x):\n    return x != 0 and 10 // x > 1\n")
        self.assertFalse(fn(0))
        self.assertTrue(fn(2))

    def test_comparisons_chained_and_membership(self):
        self.assert_matches(
            "def f(x):\n    return 1 < x < 10\n",
            lambda x: 1 < x < 10,
            [(0,), (1,), (5,), (10,), (11,)],
        )
        self.assert_matches(
            "def f(x, items):\n    return x in items and x is not None\n",
            lambda x, items: x in items and x is not None,
            [(2, [1, 2, 3]), (9, [1, 2]), (None, [None])],
        )

    def test_conditional_expression(self):
        self.assert_matches(
            "def f(x):\n    return 'big' if x > 100 else 'small'\n",
            lambda x: "big" if x > 100 else "small",
            [(101,), (100,), (-1,)],
        )

    def test_builtins(self):
        self.assert_matches(
            "def f(x):\n    return [abs(x), int(x), float(x), str(x), bool(x)]\n",
            lambda x: [abs(x), int(x), float(x), str(x), bool(x)],
            [(-3,), (2.7,), (0,)],
        )
        self.assert_matches(
            "def f(a, b, c):\n    return min(a, b, c) + max(a, b, c)\n",
            lambda a, b, c: min(a, b, c) + max(a, b, c),
            [(1, 9, 4), (-1, -9, -4)],
        )
        fn = DreamFunction("def f(n):\n    return len(range(n))\n")
        self.assertEqual(fn(5), 5)

    def test_subscripts_and_literals(self):
        self.assert_matches(
            "def f(items, i):\n    return items[i]\n",
            lambda items, i: items[i],
            [([10, 20, 30], 1), ([10, 20], -1), ("abc", 2), ((1, 2), 0)],
        )
        self.assert_matches(
            "def f(s):\n    return s[1:3]\n",
            lambda s: s[1:3],
            [("abcd",), ("x",)],
        )
        fn = DreamFunction(
            "def f(x):\n    d = {'a': x, 'b': x + 1}\n    return d['b'] + [x, x * 2][1]\n"
        )
        self.assertEqual(fn(10), 31)

    def test_assignment_forms(self):
        fn = DreamFunction(
            "def f(x):\n    a = b = x + 1\n    c, d = a, b * 2\n    return [a, b, c, d]\n"
        )
        self.assertEqual(fn(1), [2, 2, 2, 4])
        fn = DreamFunction(
            "def f(items):\n    items[0] = items[0] + 5\n    items[1] += 1\n    return items\n"
        )
        data = [1, 2]
        self.assertEqual(fn(data), [6, 3])
        self.assertEqual(data, [6, 3])  # mutation visible to caller
        fn = DreamFunction("def f(x):\n    x += 3\n    x *= 2\n    return x\n")
        self.assertEqual(fn(4), 14)
        # Augmented assignment on a list extends in place, like CPython.
        fn = DreamFunction("def f(items):\n    items += [9]\n    return items\n")
        data = [1]
        result = fn(data)
        self.assertIs(result, data)
        self.assertEqual(data, [1, 9])

    def test_control_flow(self):
        fn = DreamFunction(
            "def f(n):\n"
            "    total = 0\n"
            "    i = 0\n"
            "    while i < n:\n"
            "        i += 1\n"
            "        if i == 3:\n"
            "            continue\n"
            "        if i > 6:\n"
            "            break\n"
            "        total += i\n"
            "    return total\n"
        )
        self.assertEqual(fn(100), 1 + 2 + 4 + 5 + 6)
        fn = DreamFunction(
            "def f(items):\n"
            "    total = 0\n"
            "    for x in items:\n"
            "        total += x\n"
            "    for y in [100, 200]:\n"
            "        total += y\n"
            "    for i in range(3):\n"
            "        total += i\n"
            "    return total\n"
        )
        self.assertEqual(fn([1, 2, 3]), 1 + 2 + 3 + 300 + 3)
        fn = DreamFunction(
            "def f(x):\n"
            "    if x < 0:\n"
            "        return 'neg'\n"
            "    elif x == 0:\n"
            "        return 'zero'\n"
            "    else:\n"
            "        return 'pos'\n"
        )
        self.assertEqual([fn(-1), fn(0), fn(1)], ["neg", "zero", "pos"])

    def test_fallthrough_and_bare_return(self):
        fn = DreamFunction("def f(x):\n    if x:\n        return 1\n")
        self.assertEqual(fn(True), 1)
        self.assertIsNone(fn(False))
        fn = DreamFunction("def f(x):\n    return\n")
        self.assertIsNone(fn(1))

    def test_runtime_errors_match_cpython(self):
        cases = [
            ("def f(x):\n    return 1 // x\n", (0,), ZeroDivisionError),
            ("def f(items):\n    return items[5]\n", ([1],), IndexError),
            ("def f(d):\n    return d['missing']\n", ({},), KeyError),
            ("def f(x):\n    return x + 1\n", ("a",), TypeError),
            ("def f(x):\n    return y\n", (1,), NameError),
            ("def f(x):\n    y = y + 1\n    return y\n", (1,), UnboundLocalError),
            ("def f(x):\n    a, b = [1]\n    return a\n", (1,), ValueError),
            ("def f(x):\n    a, b = [1, 2, 3]\n    return a\n", (1,), ValueError),
        ]
        for source, args, error in cases:
            with self.subTest(source=source):
                with self.assertRaises(error):
                    DreamFunction(source)(*args)

    def test_wrong_argument_count(self):
        fn = DreamFunction("def f(a, b):\n    return a + b\n", hot_threshold=20)
        with self.assertRaises(TypeError):
            fn(1)
        with self.assertRaises(TypeError):
            fn(1, 2, 3)
        self.assertEqual(fn.stats()["calls"], 0)  # rejected before counting
        train(fn, (1, 2), times=30)
        self.assertEqual(fn.stats()["state"], "specialised")
        with self.assertRaises(TypeError):
            fn(1)

    def test_step_limit(self):
        fn = DreamFunction(
            "def f(x):\n    while True:\n        pass\n", step_limit=1000
        )
        with self.assertRaises(RuntimeError):
            fn(1)
        fn = DreamFunction(
            "def f(n):\n    total = 0\n    for i in range(n):\n        total += i\n    return total\n",
            step_limit=1000,
        )
        with self.assertRaises(RuntimeError):
            fn(10 ** 9)


class RejectionTests(unittest.TestCase):
    REJECTED = [
        "import os\ndef f(x):\n    return x\n",
        "def f(x):\n    import os\n    return x\n",
        "def f(x):\n    return x.real\n",
        "def f(x):\n    return lambda y: y\n",
        "def f(x):\n    return [y for y in x]\n",
        "def f(x):\n    return {y for y in x}\n",
        "class C:\n    pass\ndef f(x):\n    return x\n",
        "def f(x):\n    try:\n        return x\n    except Exception:\n        return 0\n",
        "def f(x):\n    with x:\n        pass\n    return x\n",
        "def f(x):\n    yield x\n",
        "def f(x):\n    global y\n    return x\n",
        "def f(x):\n    return __name__\n",
        "def f(__x):\n    return 1\n",
        "@decorator\ndef f(x):\n    return x\n",
        "def f(x=1):\n    return x\n",
        "def f(*args):\n    return 1\n",
        "def f(**kwargs):\n    return 1\n",
        "def f(x, *, y):\n    return x\n",
        "def f(x):\n    return print(x)\n",
        "def f(x):\n    return x.append(1)\n",
        "def f(x):\n    return {1, 2}\n",
        "def f(x):\n    return [*x]\n",
        "def f(x):\n    return {**x}\n",
        "def f(x):\n    return x | 1\n",
        "def f(x):\n    return x << 1\n",
        "def f(x):\n    return ~x\n",
        "def f(x):\n    return x @ x\n",
        "def f(x):\n    return b'bytes'\n",
        "def f(x):\n    return 1j\n",
        "def f(x):\n    def g(y):\n        return y\n    return x\n",
        "x = 1\ndef f(x):\n    return x\n",
        "x = 1\n",
        "",
        "def f(x):\n    break\n",
        "def f(x):\n    continue\n",
        "def f(items):\n    for x in items[0]:\n        pass\n    return 1\n",
        "def f(n):\n    for x in len(n):\n        pass\n    return 1\n",
        "def f(x):\n    return min(x, key=abs)\n",
        "def f(x):\n    y: int = x\n    return y\n",
        "def f(x):\n    del x\n    return 1\n",
        "def f(x):\n    assert x\n    return x\n",
        "def f(x):\n    raise ValueError()\n",
        "def f(a, a):\n    return a\n",
        "def f(x):\n    return f(x)\n",  # recursion: not a whitelisted builtin
        "def f(x):\n    return f'{x}'\n",
        "def f(x) return x\n",  # syntax error -> ValueError
        # Dead code is still validated.
        "def f(x):\n    if False:\n        import os\n    return x\n",
        "def f(x):\n    if False:\n        return x.real\n    return x\n",
        "def f(x):\n    if False:\n        return lambda y: y\n    return x\n",
    ]

    def test_rejected_sources_raise_value_error(self):
        for source in self.REJECTED:
            with self.subTest(source=source):
                with self.assertRaises(ValueError):
                    DreamFunction(source)

    def test_name_selection(self):
        source = "def a(x):\n    return x + 1\n\ndef b(x):\n    return x + 2\n"
        self.assertEqual(DreamFunction(source)(10), 11)
        self.assertEqual(DreamFunction(source, name="b")(10), 12)
        with self.assertRaises(ValueError):
            DreamFunction(source, name="missing")

    def test_compile_function_alias_and_source(self):
        source = "def f(x):\n    return x * 2\n"
        fn = compile_function(source, hot_threshold=5)
        self.assertIsInstance(fn, DreamFunction)
        self.assertEqual(fn.source, source)
        self.assertIsNone(fn.specialised_source)
        self.assertEqual(fn(21), 42)


class ProfilerTests(unittest.TestCase):
    def test_profile_records_types_values_branches_subscripts(self):
        fn = DreamFunction(
            "def f(x, table):\n"
            "    if x > 0:\n"
            "        return table['rate'] + x\n"
            "    else:\n"
            "        return table['rate'] - x\n",
            hot_threshold=math.inf,
        )
        fn(1, {"rate": 10})
        fn(1, {"rate": 10})
        fn(-1, {"rate": 10})
        profile = fn.stats()["profile"]
        self.assertEqual(profile["parameters"]["x"]["types"], {"int": 3})
        self.assertEqual(profile["parameters"]["x"]["values"]["int:1"], 2)
        self.assertEqual(profile["parameters"]["table"]["types"], {"dict": 3})
        branches = list(profile["branches"].values())
        self.assertEqual(len(branches), 1)
        self.assertEqual((branches[0]["taken"], branches[0]["not_taken"]), (2, 1))
        subscripts = list(profile["subscripts"].values())
        self.assertEqual(sum(s["total"] for s in subscripts), 3)
        self.assertTrue(all(s["keys"] == {"str:'rate'": s["total"]}
                            for s in subscripts))

    def test_stats_shape(self):
        fn = DreamFunction("def f(x):\n    return x\n")
        stats = fn.stats()
        for key in ("calls", "generic_calls", "specialised_calls", "deopts",
                    "rollbacks", "state", "guards", "transforms"):
            self.assertIn(key, stats)
        self.assertEqual(stats["state"], "generic")


class SpecialisationTests(unittest.TestCase):
    def test_not_hot_is_noop_and_force_specialises(self):
        fn = DreamFunction("def f(x):\n    return x + (1 + 2)\n", hot_threshold=50)
        fn(1)
        report = fn.specialise()
        self.assertEqual(report["applied"], [])
        self.assertEqual(report["state"], "generic")
        self.assertIn("not hot", report["reason"])
        report = fn.specialise(force=True)
        self.assertEqual(report["state"], "specialised")
        self.assertIn("constant-folding", report["applied"])
        self.assertIn("x + 3", fn.specialised_source)
        # Second non-forced call is a no-op report.
        report = fn.specialise()
        self.assertIn("already specialised", report["reason"])
        self.assertEqual(fn(10), 13)

    def test_auto_specialise_at_hot_threshold(self):
        fn = DreamFunction("def f(x):\n    return x * 2\n", hot_threshold=10)
        train(fn, (3,), times=9)
        self.assertEqual(fn.stats()["state"], "generic")
        fn(3)
        stats = fn.stats()
        self.assertEqual(stats["state"], "specialised")
        self.assertEqual(stats["generic_calls"], 10)
        fn(3)
        self.assertEqual(fn.stats()["specialised_calls"], 1)

    def test_infinite_hot_threshold_never_auto_specialises(self):
        fn = DreamFunction("def f(x):\n    return x * 2\n", hot_threshold=math.inf)
        train(fn, (3,), times=60)
        self.assertEqual(fn.stats()["state"], "generic")
        fn.specialise(force=True)
        self.assertEqual(fn.stats()["state"], "specialised")

    def test_constant_folding_preserves_runtime_errors(self):
        fn = DreamFunction(
            "def f(x):\n    if x:\n        return 1 // 0\n    return 2 + 3\n",
            hot_threshold=20,
        )
        train(fn, (0,), times=30)
        self.assertEqual(fn.stats()["state"], "specialised")
        self.assertIn("return 5", fn.specialised_source)
        with self.assertRaises(ZeroDivisionError):
            fn(1)

    def test_branch_pruning_entry_guard_and_deopt(self):
        source = (
            "def price(qty):\n"
            "    if qty > 10:\n"
            "        return qty * 5 - 5\n"
            "    else:\n"
            "        return qty * 5 + 1\n"
        )
        fn = DreamFunction(source, hot_threshold=20)
        train(fn, (20,), times=25)
        stats = fn.stats()
        self.assertIn("branch-pruning", stats["transforms"])
        self.assertTrue(any("qty > 10" in g for g in stats["guards"]))
        self.assertNotIn("else", fn.specialised_source)
        self.assertEqual(fn(20), 95)
        deopts_before = fn.stats()["deopts"]
        # Guard-failure input: deopts and still returns the generic result.
        self.assertEqual(fn(2), 11)
        self.assertEqual(fn.stats()["deopts"], deopts_before + 1)
        self.assertEqual(fn.stats()["state"], "specialised")

    def test_branch_pruning_site_guard_and_deopt(self):
        source = (
            "def f(x):\n"
            "    y = x * 2\n"
            "    if y > 10:\n"
            "        return y + 1\n"
            "    else:\n"
            "        return y - 1\n"
        )
        fn = DreamFunction(source, hot_threshold=20)
        train(fn, (100,), times=25)
        self.assertIn("branch-pruning", fn.stats()["transforms"])
        self.assertTrue(any("site" in g for g in fn.stats()["guards"]))
        self.assertEqual(fn(100), 201)
        self.assertEqual(fn(1), 1)  # site guard fails -> generic
        self.assertEqual(fn.stats()["deopts"], 1)

    def test_branch_pruning_dominance_threshold(self):
        source = (
            "def f(x):\n"
            "    if x > 0:\n"
            "        return 1\n"
            "    return 0\n"
        )
        # 18/20 = 90% one way: not pruned even when forced.
        fn = DreamFunction(source, hot_threshold=math.inf)
        train(fn, (1,), times=18)
        train(fn, (-1,), times=2)
        report = fn.specialise(force=True)
        self.assertNotIn("branch-pruning", report["applied"])
        # 19/20 = 95% one way: pruned.
        fn = DreamFunction(source, hot_threshold=math.inf)
        train(fn, (1,), times=19)
        train(fn, (-1,), times=1)
        report = fn.specialise(force=True)
        self.assertIn("branch-pruning", report["applied"])
        self.assertEqual(fn(-5), 0)

    def test_conditional_expression_pruning(self):
        fn = DreamFunction(
            "def f(x):\n    return 'big' if x > 100 else 'small'\n",
            hot_threshold=20,
        )
        train(fn, (200,), times=25)
        self.assertIn("branch-pruning", fn.stats()["transforms"])
        self.assertEqual(fn(200), "big")
        self.assertEqual(fn(1), "small")
        self.assertEqual(fn.stats()["deopts"], 1)

    def test_type_specialisation_guard_failure(self):
        fn = DreamFunction("def f(x):\n    return x * 2 + 1\n", hot_threshold=20)
        train(fn, (10,), times=25)
        stats = fn.stats()
        self.assertIn("type-specialisation", stats["transforms"])
        self.assertTrue(any("type(x) is int" in g for g in stats["guards"]))
        self.assertEqual(fn(10), 21)
        # Float breaks the type guard, deopts, computes generically.
        self.assertEqual(fn(1.5), 4.0)
        # bool is not int for the guard, even though bool subclasses int.
        self.assertEqual(fn(True), 3)
        # str breaks the guard and raises exactly like generic.
        with self.assertRaises(TypeError):
            fn("a")
        self.assertEqual(fn.stats()["deopts"], 3)

    def test_mixed_types_get_no_type_guard(self):
        fn = DreamFunction("def f(x):\n    return x + x\n", hot_threshold=math.inf)
        for i in range(20):
            fn(1)
            fn(1.5)
        report = fn.specialise(force=True)
        self.assertNotIn("type-specialisation", report["applied"])
        self.assertEqual(fn(2), 4)
        self.assertEqual(fn(2.5), 5.0)

    def test_inline_cache_dict_lookup(self):
        source = (
            "def total(table):\n"
            "    result = 0\n"
            "    for i in range(10):\n"
            "        result += table['rate']\n"
            "    return result\n"
        )
        fn = DreamFunction(source, hot_threshold=20)
        train(fn, ({"rate": 3},), times=25)
        stats = fn.stats()
        self.assertIn("inline-cache", stats["transforms"])
        self.assertTrue(any("inline cache" in g for g in stats["guards"]))
        self.assertEqual(fn({"rate": 3}), 30)
        # Different container / mutated container: per-call cache cannot
        # go stale.
        table = {"rate": 3}
        self.assertEqual(fn(table), 30)
        table["rate"] = 10
        self.assertEqual(fn(table), 100)
        with self.assertRaises(KeyError):
            fn({"other": 1})

    def test_inline_cache_miss_on_other_key(self):
        source = (
            "def f(table, key):\n"
            "    total = 0\n"
            "    for i in range(5):\n"
            "        total += table[key]\n"
            "    return total\n"
        )
        fn = DreamFunction(source, hot_threshold=math.inf)
        train(fn, ({"rate": 2, "tax": 7}, "rate"), times=30)
        report = fn.specialise(force=True)
        self.assertIn("inline-cache", report["applied"])
        self.assertEqual(fn({"rate": 2, "tax": 7}, "rate"), 10)
        # Cache miss handling stays correct without a deopt.
        deopts = fn.stats()["deopts"]
        self.assertEqual(fn({"rate": 2, "tax": 7}, "tax"), 35)
        self.assertEqual(fn.stats()["deopts"], deopts)

    def test_inline_cache_not_applied_when_function_mutates(self):
        source = (
            "def f(table):\n"
            "    table['rate'] = table['rate'] + 1\n"
            "    return table['rate']\n"
        )
        fn = DreamFunction(source, hot_threshold=20)
        table = {"rate": 0}
        for _ in range(25):
            fn(table)
        self.assertNotIn("inline-cache", fn.stats()["transforms"])
        self.assertEqual(fn(table), 26)
        self.assertEqual(table["rate"], 26)

    def test_equivalence_after_specialisation_grid(self):
        source = (
            "def classify(x, table):\n"
            "    base = x * (1 + 2)\n"
            "    if x > 10:\n"
            "        return base + table['bonus']\n"
            "    else:\n"
            "        return base - table['bonus']\n"
        )

        def reference(x, table):
            base = x * 3
            return base + table["bonus"] if x > 10 else base - table["bonus"]

        fn = DreamFunction(source, hot_threshold=20)
        train(fn, (20, {"bonus": 5}), times=25)
        self.assertEqual(fn.stats()["state"], "specialised")
        cases = [
            (20, {"bonus": 5}), (11, {"bonus": 1}), (10, {"bonus": 1}),
            (0, {"bonus": 3}), (-4, {"bonus": 2}), (100, {"bonus": 0}),
            (2.5, {"bonus": 1}), (20, {"bonus": 100}),
        ]
        for args in cases:
            with self.subTest(args=args):
                self.assertEqual(fn(*args), reference(*args))


class DeoptRollbackTests(unittest.TestCase):
    SOURCE = (
        "def f(x):\n"
        "    if x > 10:\n"
        "        return x * 2\n"
        "    return x + 1\n"
    )

    def test_rollback_after_deopt_limit(self):
        fn = DreamFunction(self.SOURCE, hot_threshold=20, deopt_limit=3)
        train(fn, (20,), times=25)
        self.assertEqual(fn.stats()["state"], "specialised")
        for _ in range(3):
            self.assertEqual(fn(1), 2)  # guard failure each time
        stats = fn.stats()
        self.assertEqual(stats["state"], "rolled_back")
        self.assertEqual(stats["deopts"], 3)
        self.assertEqual(stats["rollbacks"], 1)
        self.assertEqual(stats["guards"], [])
        self.assertEqual(stats["transforms"], [])
        self.assertIsNone(fn.specialised_source)
        # Stays generic, correct for hot and cold inputs, no thrash.
        self.assertEqual(fn(20), 40)
        self.assertEqual(fn(1), 2)
        self.assertEqual(fn.stats()["state"], "rolled_back")
        report = fn.specialise(force=True)
        self.assertEqual(report["applied"], [])
        self.assertEqual(report["state"], "rolled_back")
        self.assertIn("rolled back", report["reason"])

    def test_reset_after_rollback(self):
        fn = DreamFunction(self.SOURCE, hot_threshold=20, deopt_limit=2)
        train(fn, (20,), times=25)
        fn(1)
        fn(1)
        self.assertEqual(fn.stats()["state"], "rolled_back")
        fn.reset()
        stats = fn.stats()
        self.assertEqual(stats["state"], "generic")
        self.assertEqual(stats["calls"], 0)
        self.assertEqual(stats["deopts"], 0)
        self.assertEqual(stats["rollbacks"], 0)
        self.assertEqual(stats["profile"]["parameters"]["x"]["types"], {})
        train(fn, (20,), times=25)
        self.assertEqual(fn.stats()["state"], "specialised")
        self.assertEqual(fn(20), 40)
        self.assertEqual(fn(1), 2)

    def test_deopts_below_limit_keep_specialisation(self):
        fn = DreamFunction(self.SOURCE, hot_threshold=20, deopt_limit=8)
        train(fn, (20,), times=25)
        for _ in range(7):
            self.assertEqual(fn(1), 2)
        self.assertEqual(fn.stats()["state"], "specialised")
        self.assertEqual(fn(20), 40)
        self.assertGreater(fn.stats()["specialised_calls"], 0)


if __name__ == "__main__":
    unittest.main()
