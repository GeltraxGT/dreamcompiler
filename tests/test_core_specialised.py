"""Specialised-execution equivalence and edge cases for slice A.

Forcing specialisation before any call exercises the compiled specialised
path (closure tree, slot locals) against the same reference semantics as
the generic interpreter.
"""

import unittest

from dreamcompiler import DreamFunction


def train(fn, args, times=30):
    for _ in range(times):
        fn(*args)


class ForcedSpecialisedSemanticsTests(unittest.TestCase):
    CASES = [
        ("def f(a, b):\n    return [a // b, a % b, a ** 2, a / b]\n",
         lambda a, b: [a // b, a % b, a ** 2, a / b],
         [(-7, 3), (7, -3), (5, 1)]),
        ("def f(x):\n    return x and 'yes' or 'no'\n",
         lambda x: x and "yes" or "no",
         [(1,), (0,), ("",), (None,)]),
        ("def f(x):\n    return 1 < x < 10\n",
         lambda x: 1 < x < 10,
         [(0,), (5,), (10,)]),
        ("def f(items):\n"
         "    total = 0\n"
         "    for x in items:\n"
         "        if x == 3:\n"
         "            continue\n"
         "        if x > 6:\n"
         "            break\n"
         "        total += x\n"
         "    return total\n",
         lambda items: sum(x for x in items[:items.index(7)] if x != 3)
         if 7 in items else sum(x for x in items if x != 3 and x <= 6),
         [([1, 2, 3, 4],), ([1, 7, 100],), ([],)]),
        ("def f(n):\n"
         "    total = 0\n"
         "    i = 0\n"
         "    while i < n:\n"
         "        i += 1\n"
         "        total += i\n"
         "    else:\n"
         "        total += 1000\n"
         "    return total\n",
         lambda n: sum(range(1, n + 1)) + 1000,
         [(0,), (5,)]),
        ("def f(x):\n    a, b = x, x + 1\n    return {'sum': a + b, 'pair': (a, b)}\n",
         lambda x: {"sum": x + x + 1, "pair": (x, x + 1)},
         [(3,), (-1,)]),
        ("def f(s):\n    return [s[0], s[1:3], len(s), s.upper if False else s]\n"
         .replace("s.upper if False else s", "s * 2"),
         lambda s: [s[0], s[1:3], len(s), s * 2],
         [("abcd",), ("xy",)]),
        ("def f(x):\n    return min(x, 10) + max(x, 0) + abs(x)\n",
         lambda x: min(x, 10) + max(x, 0) + abs(x),
         [(5,), (-5,), (50,)]),
    ]

    def test_forced_specialised_matches_reference(self):
        for source, reference, cases in self.CASES:
            fn = DreamFunction(source)
            report = fn.specialise(force=True)
            self.assertEqual(report["state"], "specialised")
            for args in cases:
                with self.subTest(source=source, args=args):
                    self.assertEqual(fn(*args), reference(*args))
            self.assertGreater(fn.stats()["specialised_calls"], 0)

    def test_forced_specialised_mutation_and_errors(self):
        fn = DreamFunction(
            "def f(items):\n    items[0] += 5\n    items += [9]\n    return items\n"
        )
        fn.specialise(force=True)
        data = [1]
        self.assertIs(fn(data), data)
        self.assertEqual(data, [6, 9])

        fn = DreamFunction("def f(x):\n    return 1 // x\n")
        fn.specialise(force=True)
        with self.assertRaises(ZeroDivisionError):
            fn(0)
        self.assertEqual(fn.stats()["specialised_calls"], 1)

        fn = DreamFunction("def f(x):\n    y = y + 1\n    return y\n")
        fn.specialise(force=True)
        with self.assertRaises(UnboundLocalError):
            fn(1)

    def test_specialised_step_limit(self):
        fn = DreamFunction(
            "def f(n):\n    total = 0\n    for i in range(n):\n        total += i\n    return total\n",
            step_limit=1000,
        )
        fn.specialise(force=True)
        self.assertEqual(fn(10), 45)
        with self.assertRaises(RuntimeError):
            fn(10 ** 9)
        fn = DreamFunction(
            "def f(x):\n    while True:\n        pass\n", step_limit=1000
        )
        fn.specialise(force=True)
        with self.assertRaises(RuntimeError):
            fn(1)

    def test_specialised_source_reparses(self):
        fn = DreamFunction(
            "def f(x):\n"
            "    if x > 10:\n"
            "        return x * (2 + 3)\n"
            "    return x + 1\n",
            hot_threshold=20,
        )
        train(fn, (20,), times=25)
        clone = DreamFunction(fn.specialised_source)
        self.assertEqual(clone(20), 100)


class GuardEdgeCaseTests(unittest.TestCase):
    def test_branch_pruning_inside_loop(self):
        fn = DreamFunction(
            "def f(x):\n"
            "    total = 0\n"
            "    for i in range(10):\n"
            "        if x > 0:\n"
            "            total += 1\n"
            "        else:\n"
            "            total -= 1\n"
            "    return total\n",
            hot_threshold=20,
        )
        train(fn, (5,), times=25)
        self.assertIn("branch-pruning", fn.stats()["transforms"])
        self.assertEqual(fn(5), 10)
        self.assertEqual(fn(-5), -10)
        self.assertEqual(fn.stats()["deopts"], 1)

    def test_reassigned_parameter_uses_site_guard(self):
        fn = DreamFunction(
            "def f(x):\n"
            "    x = x + 1\n"
            "    if x > 10:\n"
            "        return x * 2\n"
            "    return x\n",
            hot_threshold=20,
        )
        train(fn, (20,), times=25)
        self.assertIn("branch-pruning", fn.stats()["transforms"])
        self.assertEqual(fn(20), 42)
        self.assertEqual(fn(1), 2)
        self.assertEqual(fn.stats()["deopts"], 1)

    def test_param_value_guard_hot_false_side(self):
        fn = DreamFunction(
            "def f(x):\n"
            "    if x == 999:\n"
            "        return 'special'\n"
            "    return 'normal'\n",
            hot_threshold=20,
        )
        train(fn, (1,), times=25)
        self.assertIn("branch-pruning", fn.stats()["transforms"])
        self.assertEqual(fn(1), "normal")
        self.assertEqual(fn(999), "special")
        self.assertEqual(fn.stats()["deopts"], 1)

    def test_guard_failure_with_new_type_raises_like_generic(self):
        # Mixed int/float profile: no type guard, branch guard must deopt
        # (not raise) on a str, then generic raises TypeError in place.
        fn = DreamFunction(
            "def f(x):\n"
            "    if x > 0:\n"
            "        return 1\n"
            "    return 0\n",
            hot_threshold=1000,
        )
        for i in range(20):
            fn(1)
            fn(1.5)
        report = fn.specialise(force=True)
        self.assertIn("branch-pruning", report["applied"])
        self.assertNotIn("type-specialisation", report["applied"])
        with self.assertRaises(TypeError):
            fn("a")
        self.assertEqual(fn.stats()["deopts"], 1)
        self.assertEqual(fn(2.5), 1)
        self.assertEqual(fn(-1), 0)

    def test_small_hot_threshold_specialises_early(self):
        fn = DreamFunction(
            "def f(x):\n"
            "    if x > 10:\n"
            "        return x * 2\n"
            "    return x\n",
            hot_threshold=5,
        )
        train(fn, (20,), times=6)
        stats = fn.stats()
        self.assertEqual(stats["state"], "specialised")
        self.assertIn("branch-pruning", stats["transforms"])
        self.assertIn("type-specialisation", stats["transforms"])
        self.assertEqual(fn(1), 1)

    def test_shadowed_builtin_name(self):
        fn = DreamFunction("def f(len):\n    return len + 1\n")
        self.assertEqual(fn(41), 42)
        fn = DreamFunction("def f(abs):\n    return abs(-3)\n")
        self.assertEqual(fn(abs), 3)
        self.assertEqual(fn(lambda v: v * 10), -30)

    def test_oversized_operations_raise_runtime_error(self):
        fn = DreamFunction("def f(x):\n    return 2 ** x\n")
        with self.assertRaises(RuntimeError):
            fn(10 ** 9)
        fn = DreamFunction("def f(n):\n    return 'a' * n\n")
        with self.assertRaises(RuntimeError):
            fn(10 ** 9)
        self.assertEqual(fn(3), "aaa")

    def test_constant_folding_variants(self):
        fn = DreamFunction(
            "def f(x):\n"
            "    a = [10, 20, 30][1]\n"
            "    b = abs(-4) + len('abc')\n"
            "    c = True and x\n"
            "    return a + b + c\n"
        )
        fn.specialise(force=True)
        self.assertIn("constant-folding", fn.stats()["transforms"])
        self.assertEqual(fn(1), 20 + 7 + 1)
        self.assertEqual(fn(0), 20 + 7 + 0)


if __name__ == "__main__":
    unittest.main()
