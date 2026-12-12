"""Slice B tests: benchmark structure, CLI exit codes, placeholder honesty.

These tests never fabricate core results. Where the real ``dreamcompiler``
core is absent (pre-integration), they assert the benchmark/CLI fail
clearly with exit code 1; where it is present, they run a tiny real
benchmark and check its structure and correctness flag.
"""

import importlib.util
import json
import subprocess
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BENCH_PATH = REPO_ROOT / "bench" / "benchmark.py"
RESULTS_PATH = REPO_ROOT / "bench" / "results.json"
DREAM = REPO_ROOT / "bin" / "dream"
SPEC_PATH = REPO_ROOT / "SPEC.md"

sys.path.insert(0, str(REPO_ROOT))
CORE_PRESENT = importlib.util.find_spec("dreamcompiler") is not None


def load_benchmark():
    spec = importlib.util.spec_from_file_location("dream_benchmark",
                                                  BENCH_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_cli(*args):
    return subprocess.run(
        [sys.executable, str(DREAM), *args],
        capture_output=True, text=True, timeout=120)


class TestWorkloadDefinitions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bench = load_benchmark()

    def test_expected_workloads_exist(self):
        names = [w["name"] for w in self.bench.WORKLOADS]
        for expected in ("branch-skew", "type-and-constant", "inline-cache",
                         "uniform", "phase-shift"):
            self.assertIn(expected, names)

    def test_every_workload_has_source_and_expectation(self):
        for w in self.bench.WORKLOADS:
            self.assertIn("def ", w["source"], w["name"])
            self.assertTrue(w["expectation"], w["name"])
            self.assertTrue(w["description"], w["name"])

    def test_at_least_one_workload_should_not_help(self):
        expectations = " ".join(w["expectation"] for w in self.bench.WORKLOADS)
        self.assertIn("should NOT help", expectations)

    def test_arg_generation_is_deterministic(self):
        for w in self.bench.WORKLOADS:
            a = self.bench.generate_args(w, seed=42, n=200)
            b = self.bench.generate_args(w, seed=42, n=200)
            # Dict args compare by value; identity is per-module table.
            self.assertEqual(a, b, w["name"])
            self.assertEqual(len(a), 200)

    def test_branch_skew_is_actually_skewed(self):
        w = next(w for w in self.bench.WORKLOADS
                 if w["name"] == "branch-skew")
        args = self.bench.generate_args(w, seed=1, n=2000)
        hot = sum(1 for _, tier in args if tier == 1)
        self.assertGreaterEqual(hot / len(args), 0.95)

    def test_uniform_is_actually_uniform(self):
        w = next(w for w in self.bench.WORKLOADS if w["name"] == "uniform")
        args = self.bench.generate_args(w, seed=1, n=2000)
        tier1 = sum(1 for _, tier in args if tier == 1)
        self.assertAlmostEqual(tier1 / len(args), 0.5, delta=0.02)
        types = {type(x) for x, _ in args}
        self.assertEqual(types, {int, float})

    def test_phase_shift_actually_shifts(self):
        w = next(w for w in self.bench.WORKLOADS
                 if w["name"] == "phase-shift")
        args = self.bench.generate_args(w, seed=1, n=1000)
        self.assertTrue(all(tier == 1 for _, tier in args[:600]))
        self.assertTrue(all(tier == 2 for _, tier in args[600:]))

    def test_speedup_math(self):
        self.assertEqual(self.bench.speedup(100.0, 50.0), 2.0)
        self.assertLess(self.bench.speedup(100.0, 200.0), 1.0)  # a loss
        with self.assertRaises(ValueError):
            self.bench.speedup(100.0, 0.0)


class TestPlaceholderResults(unittest.TestCase):
    def test_results_json_is_valid(self):
        data = json.loads(RESULTS_PATH.read_text(encoding="utf-8"))
        self.assertIn(data["status"], ("placeholder", "measured"))

    def test_placeholder_contains_no_fabricated_numbers(self):
        data = json.loads(RESULTS_PATH.read_text(encoding="utf-8"))
        if data["status"] == "placeholder":
            self.assertEqual(data["workloads"], [])
            self.assertIn("integration", data["note"])


class TestSpec(unittest.TestCase):
    def test_spec_covers_contract_topics(self):
        text = " ".join(
            SPEC_PATH.read_text(encoding="utf-8").lower().split())
        for topic in ("constant-folding", "branch-pruning",
                      "type-specialisation", "inline-cache", "deopt",
                      "rollback", "guard", "interpreter-bound",
                      "not a production jit", "synthetic"):
            self.assertIn(topic, text)


class TestCliUsage(unittest.TestCase):
    def test_no_args_is_usage_error(self):
        self.assertEqual(run_cli().returncode, 2)

    def test_unknown_command_is_usage_error(self):
        self.assertEqual(run_cli("frobnicate").returncode, 2)

    def test_help_is_success(self):
        proc = run_cli("--help")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("demo", proc.stdout)
        self.assertIn("bench", proc.stdout)

    def test_demo_rejects_extra_args(self):
        self.assertEqual(run_cli("demo", "extra").returncode, 2)

    def test_dream_is_executable(self):
        self.assertTrue(DREAM.stat().st_mode & 0o111,
                        "bin/dream must have the executable bit")


class TestCoreDependentBehaviour(unittest.TestCase):
    def test_bench_and_demo_behaviour_matches_core_presence(self):
        if not CORE_PRESENT:
            for args in (("demo",), ("bench", "--calls", "10")):
                proc = run_cli(*args)
                self.assertEqual(proc.returncode, 1, args)
                self.assertIn("core", proc.stderr.lower(), args)
            # A failed benchmark must not overwrite the placeholder.
            data = json.loads(RESULTS_PATH.read_text(encoding="utf-8"))
            self.assertEqual(data["status"], "placeholder")
        else:
            proc = run_cli("demo")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("state=", proc.stdout)

    @unittest.skipUnless(CORE_PRESENT, "core not merged yet (pre-integration)")
    def test_tiny_real_benchmark_structure(self):
        bench = load_benchmark()
        results = bench.run_benchmark(calls=300, repeats=1, seed=7)
        self.assertEqual(results["status"], "measured")
        self.assertTrue(results["synthetic"])
        self.assertEqual(len(results["workloads"]), len(bench.WORKLOADS))
        for w in results["workloads"]:
            self.assertTrue(w["correctness_verified"], w["name"])
            self.assertGreater(w["generic_ms"], 0, w["name"])
            self.assertGreater(w["speedup_end_to_end"], 0, w["name"])
            self.assertGreaterEqual(w["compile_ms"], 0, w["name"])
            self.assertGreaterEqual(w["deopt_rate"], 0, w["name"])
            self.assertIn(w["steady_state_state"],
                          ("generic", "specialised", "rolled_back"))
        table = bench.format_table(results)
        self.assertIn("uniform", table)


if __name__ == "__main__":
    unittest.main()
