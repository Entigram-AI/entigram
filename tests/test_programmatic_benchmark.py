import unittest
import hashlib
import json

from scripts.benchmark_programmatic import ROOT, benchmark_case, run_once


class BenchmarkMethodTests(unittest.TestCase):
    def test_published_measurements_bind_current_sources_and_disclose_scope(self):
        report = json.loads((ROOT / "docs/benchmarks/programmatic.json").read_text())
        self.assertEqual(report["method"]["live_model_calls"], 0)
        self.assertEqual(report["method"]["tokenizer"], "cl100k_base")
        self.assertIn("not observed inference latency", report["method"]["projection"])
        for name, expected in report["source_sha256"].items():
            self.assertEqual(hashlib.sha256((ROOT / name).read_bytes()).hexdigest(), expected, name)
        for case in report["cases"]:
            native, program = case["modes"]["native"], case["modes"]["programmatic"]
            for key in ("answer", "operations", "admissions", "receipts"):
                self.assertEqual(native[key], program[key])

    def test_modes_preserve_answer_admission_and_receipt_counts(self):
        native = run_once("native", catalog_size=8, batches=3, rows=4)
        program = run_once("programmatic", catalog_size=8, batches=3, rows=4)
        for key in ("answer", "operations", "admissions", "receipts"):
            self.assertEqual(native[key], program[key])
        self.assertEqual(native["answer"], 6)
        self.assertEqual(len(native["trace"].requests), 4)
        self.assertEqual(len(program["trace"].requests), 3)
        self.assertTrue(any("note" in text for text in native["trace"].tool_results))
        self.assertFalse(any("note" in text for text in program["trace"].tool_results))

    def test_catalog_growth_does_not_expand_programmatic_front_door(self):
        small = run_once("programmatic", catalog_size=2, batches=1, rows=2)
        large = run_once("programmatic", catalog_size=100, batches=1, rows=2)
        self.assertEqual(small["trace"].definitions, large["trace"].definitions)
        self.assertEqual(len(large["trace"].definitions), 2)

    def test_latency_projections_are_labeled_and_arithmetic_is_auditable(self):
        # A byte counter tests trace plumbing, not tokenizer accuracy. Published
        # benchmark artifacts are generated separately with the real BPE tokenizer.
        report = benchmark_case(4, 2, 3, 3, lambda text: text.encode())
        for mode in report["modes"].values():
            self.assertEqual(len(mode["local_latency_ms"]["samples"]), 3)
            self.assertEqual(mode["local_latency_ms"]["p95"], max(mode["local_latency_ms"]["samples"]))
            self.assertGreater(mode["input_tokens"], 0)
            expected = mode["local_latency_ms"]["median"] + mode["model_boundaries"]*200
            self.assertAlmostEqual(mode["projected_latency_ms"]["200"], expected, places=2)


if __name__ == "__main__":
    unittest.main()
