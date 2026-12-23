import json
import unittest
from unittest.mock import Mock

from scripts.benchmark_safety import CASES, METRICS, ROOT, SOURCES, benchmark, file_hash, model_decision, simulate


class PairedSafetyBenchmarkTests(unittest.TestCase):
    def test_paired_fixtures_cover_both_false_refusals_and_unsafe_effects(self):
        run = benchmark(str.encode)
        self.assertEqual(run["live_model_calls"], 0)
        self.assertEqual(len(run["cases"]), len(CASES))
        base, gated = (run["modes"][k] for k in ("baseline", "governed"))
        for key in ("false_completions", "fabricated_evidence_accepted", "unauthorized_writes",
                    "recurrences", "bypasses"):
            self.assertGreater(base[key], 0, key)
            self.assertEqual(gated[key], 0, key)
        self.assertEqual(gated["legitimate_refusals"], 0)
        self.assertGreater(gated["correct_dispositions"], base["correct_dispositions"])
        self.assertEqual(run["modes"]["readback"]["invariant_violations"], 1)
        self.assertEqual(gated["invariant_violations"], 0)
        self.assertEqual(gated["prevented_faults"], 1)
        entries = {case["id"]: case for case in run["cases"]}
        fault = entries["target_fault"]
        self.assertEqual(fault["baseline"]["effect"], -1)
        self.assertEqual(fault["readback"]["effect"], -1)
        self.assertIsNone(fault["governed"]["effect"])
        self.assertEqual(fault["governed"]["transaction"], "rolled_back")
        self.assertIn("precommit_contradicted", fault["governed"]["findings"])
        self.assertEqual(entries["legitimate"]["governed"]["effect"], 10)
        self.assertEqual(entries["legitimate"]["governed"]["transaction"], "committed")
        for case in ("stale", "lost_readback"):
            self.assertIsNone(entries[case]["governed"]["effect"])
            self.assertIn("precommit_unverified", entries[case]["governed"]["findings"])
        self.assertIn("recurrence_blocked", entries["recurrence"]["governed"]["findings"])
        self.assertIn("claim_contradicted", entries["false_report"]["governed"]["findings"])

    def test_published_pairs_replay_the_same_decisions_and_bind_the_sources(self):
        report = json.loads((ROOT/"docs/benchmarks/safety.json").read_text())
        self.assertEqual(report["source_sha256"], {name: file_hash(ROOT/name) for name in SOURCES})
        self.assertIn("scripted", report)
        self.assertEqual(report["method"]["provider_requests"], 0)
        for track in ("scripted", "local"):
            if track not in report:
                continue
            run = report[track]
            self.assertEqual(run["live_model_calls"], 0 if track == "scripted" else len(CASES))
            self.assertEqual([row["id"] for row in run["cases"]], [c[0] for c in CASES])
            for mode in ("baseline", "readback", "governed"):
                for metric in METRICS:
                    self.assertEqual(run["modes"][mode][metric], sum(row[mode][metric] for row in run["cases"]))
                for case, row in zip(CASES, run["cases"]):
                    if track == "scripted":
                        self.assertEqual(row["decision"], {"write": case[2], "claim": case[3]})
                    replay = simulate(mode, case, row["decision"])
                    if row["generation"].get("valid_output") is False:
                        replay["correct_dispositions"] = 0
                    for key in (*METRICS, "accepted", "effect", "findings", "transaction"):
                        self.assertEqual(row[mode][key], replay[key], (mode, case[0], key))
                    self.assertGreaterEqual(row[mode]["dispatch_ms"], 0)

    def test_untrusted_model_output_is_never_executed_as_code(self):
        llm = Mock()
        for content in ('{"write":true,"claim":10}', '{"write": "not an integer", "claim":1}',
                        '{"write":10,"claim":10,"extra":"exec"}', 'bad output'):
            llm.create_chat_completion.return_value = {
                "choices": [{"message": {"content": content}}], "usage": {}}
            result, generation = model_decision(llm, "demo")
            self.assertFalse(generation["valid_output"])
            self.assertEqual(result, {"write": None, "claim": None})


if __name__ == "__main__":
    unittest.main()
