import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from entigram.agent_hooks import handle_agent_hook
from entigram.broker import EntigramBroker
from entigram.cli_runner.etg_cli import _format_trust_score, main
from entigram.governance.commissioner import Commissioner
from entigram.injector import inject_entigram_manifest
from entigram.model_coverage import coverage_status, record_declaration, model_context
from entigram.task_context import prepare_task
from entigram.workspace_lifecycle import establish_active_change_baseline

MODEL = """ENTITY: Rover { id UUID PK }
EXPECTATION: Stop Near Wall {
 developer_expectation: A rover stops at close contact.
 implementation_rule: Drive commands preserve the proximity stop.
 validation_check: python -c "print('checked')"
}
"""


class TestModelCoverage(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        inject_entigram_manifest(str(self.root), ["Entigram Schemas"], "Codex")
        (self.root / "schema.lds").write_text(MODEL)
        (self.root / "rover.py").write_text("limit = 10\n")
        establish_active_change_baseline(self.root, reason="fixture")
        prepare_task(self.root, task_id="rover-change", description="Change rover behavior", scope=["rover.py"])
        self.broker = EntigramBroker(str(self.root))
        self.addCleanup(self.broker.close)

    def declare(self, exception=False, files=None):
        return record_declaration(self.root, self.broker.ledger, files=files or ["rover.py"],
            reason="Preserve the modeled proximity stop" if not exception else "Exploratory tuning; proximity remains unverified",
            expectations=[] if exception else ["Stop Near Wall"], exception=exception, agent="codex")

    def write(self, text="limit = 5\n"):
        (self.root / "rover.py").write_text(text)

    def hook(self, event, tool="Write", args=None):
        return handle_agent_hook(self.root, runtime="codex", event=event,
            payload={"session_id": "coverage-test", "tool_name": tool,
                     "tool_input": args if args is not None else {"file_path": str(self.root / "rover.py")}})

    def test_direct_write_requires_coverage_and_repeated_same_file_edits_stale_it(self):
        self.hook("session-start")
        denied = self.hook("pre-tool-use")
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.declare()
        self.assertEqual(self.hook("pre-tool-use"), {})
        self.write()
        self.assertFalse(coverage_status(self.root, self.broker.ledger)["valid"])
        self.assertIn("stale", self.hook("pre-tool-use")["hookSpecificOutput"]["permissionDecisionReason"])
        self.declare()
        self.assertEqual(self.hook("pre-tool-use"), {})
        self.write("limit = 2\n")
        self.assertFalse(self.broker.commission(proofs=["print('checked')"])["valid"])

    def test_exception_is_scoped_audited_and_never_counts_as_validation_proof(self):
        self.write()
        declaration = self.declare(exception=True)["declarations"][0]
        result = coverage_status(self.root, self.broker.ledger)
        self.assertTrue(result["valid"])
        self.assertEqual(result["status"], "exception")
        rows = self.broker.ledger.get_delivery_evidence(evidence_type="model_change_declaration")
        self.assertEqual(rows[0]["id"], declaration["evidence_id"])
        self.assertFalse(rows[0]["passed"])
        self.assertFalse(self.broker.commission()["valid"])
        score = self.broker._compute_trust_score({"expectation_count": 1, "model_coverage": result}, True, "hash", None)
        self.assertIsNone(score["score"])
        self.assertIn("UNVERIFIED", _format_trust_score(score))
        (self.root / "other.py").write_text("pass\n")
        self.assertEqual(coverage_status(self.root, self.broker.ledger)["uncovered_paths"], ["other.py"])

    def test_unmodeled_guard_and_trust_are_not_success_claims(self):
        (self.root / "schema.lds").write_text("ENTITY: Rover { id UUID PK }\n")
        guard = self.broker.expectation_guard(run_validation_checks=False)
        self.assertEqual(guard["guard"]["handoff_verdict"], "UNMODELED")
        score = self.broker._compute_trust_score(guard, True, "hash", None)
        self.assertIsNone(score["score"])
        self.assertNotIn("PASSED", self.broker.format_expectation_guard(guard))

    def test_pending_source_does_not_block_model_or_documentation_repair(self):
        self.hook("session-start")
        self.write()
        self.assertFalse(coverage_status(self.root, self.broker.ledger)["valid"])
        for path in ["schema.lds", "notes.md"]:
            self.assertEqual(self.hook("pre-tool-use", args={"file_path": str(self.root / path)}), {})
        self.assertEqual(self.hook("pre-tool-use")["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_new_task_and_model_change_invalidate_old_declarations(self):
        self.write()
        self.declare()
        self.assertTrue(coverage_status(self.root, self.broker.ledger)["valid"])
        prepare_task(self.root, task_id="other-task", description="Another change", scope=["rover.py"])
        self.assertFalse(coverage_status(self.root, self.broker.ledger)["valid"])
        self.declare()
        (self.root / "schema.lds").write_text(MODEL + "\nENTITY: Sensor { id UUID PK }\n")
        self.assertFalse(coverage_status(self.root, self.broker.ledger)["valid"])

    def test_unknown_references_and_escaping_paths_are_rejected(self):
        for kwargs in [{"expectations": ["Invented"]}, {"files": ["../outside.py"]}, {"entities": ["Invented"]}]:
            parameters = dict(files=["rover.py"], reason="test", expectations=["Stop Near Wall"])
            parameters.update(kwargs)
            with self.assertRaises(ValueError):
                record_declaration(self.root, self.broker.ledger, **parameters)

    def test_apply_patch_preserves_paths_and_docs_remain_editable(self):
        self.hook("session-start")
        patch_text = "*** Begin Patch\n*** Update File: rover.py\n@@\n-limit = 10\n+limit = 5\n*** End Patch"
        denied = self.hook("pre-tool-use", "apply_patch", patch_text)
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(self.hook("pre-tool-use", args={"file_path": str(self.root / "notes.md")}), {})
        self.declare()
        self.assertEqual(self.hook("pre-tool-use", "apply_patch", patch_text), {})

    def test_opaque_shell_requires_scope_and_reconciles_out_of_scope_changes(self):
        self.hook("session-start")
        denied = self.hook("pre-tool-use", "Bash", {"cmd": "python tune.py"})
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.declare()
        self.assertEqual(self.hook("pre-tool-use", "Bash", {"cmd": "python tune.py"}), {})
        (self.root / "bridge.py").write_text("pass\n")
        self.assertIn("bridge.py", self.hook("pre-tool-use")["hookSpecificOutput"]["permissionDecisionReason"])

    def test_modeling_recovery_and_read_only_discovery_remain_available(self):
        for command in ["cat rover.py", "etg task cover --file rover.py --expectation 'Stop Near Wall' --reason preserve", "etg task exempt --file rover.py --reason prototype"]:
            self.assertEqual(self.hook("pre-tool-use", "Bash", {"cmd": command}), {})

    def test_guard_runs_affected_checks_again_and_old_pass_cannot_hide_new_failure(self):
        self.write()
        self.declare()
        self.broker.ledger.record_delivery_evidence("test_run", "check", expectation_name="Stop Near Wall", result_summary="print('checked')", passed=True)
        with patch("entigram.governance.expectation_guard.ExpectationGuard._run_validation_check", return_value={"passed": False}):
            guard = self.broker.expectation_guard()
        self.assertFalse(guard["valid"])
        self.assertEqual(guard["guard"]["handoff_verdict"], "FAILED")

    def test_multi_schema_contract_is_used_for_expectations(self):
        import yaml
        (self.root / "behavior.lds").write_text(MODEL)
        (self.root / "schema.lds").write_text("ENTITY: Device { id UUID PK }\n")
        manifest_path = self.root / ".etg" / "entigram.yaml"
        manifest = yaml.safe_load(manifest_path.read_text())
        manifest["schema_paths"] = ["schema.lds", "behavior.lds"]
        manifest_path.write_text(yaml.safe_dump(manifest))
        self.assertEqual(model_context(self.root)["expectations"], ["Stop Near Wall"])
        self.assertEqual(len(Commissioner.from_workspace(str(self.root)).expectations), 1)

    def test_cli_records_coverage_without_claiming_human_approval(self):
        import contextlib, io
        output = io.StringIO()
        with patch("sys.argv", ["etg", "task", "cover", "--dir", str(self.root), "--file", "rover.py", "--expectation", "Stop Near Wall", "--reason", "preserve", "--json"]), contextlib.redirect_stdout(output):
            main()
        self.assertTrue(json.loads(output.getvalue())["ok"])

    def test_deleted_file_requires_a_fresh_declaration(self):
        self.declare()
        (self.root / "rover.py").unlink()
        self.assertFalse(coverage_status(self.root, self.broker.ledger)["valid"])
        self.declare()
        self.assertTrue(coverage_status(self.root, self.broker.ledger)["valid"])


    def test_exception_remains_visible_after_delivery_and_a_new_task(self):
        self.write()
        self.declare(exception=True)
        guard = self.broker.expectation_guard()
        self.assertTrue(guard["valid"], guard)
        self.assertEqual(guard["guard"]["handoff_verdict"], "EXCEPTION")
        delivered = self.broker.commission_and_record()
        self.assertTrue(delivered["valid"], delivered)
        self.assertIsNone(delivered["trust_score"]["score"])
        prepare_task(self.root, task_id="next-task", description="Read the delivered project")
        status = self.broker.delivery_status()
        self.assertTrue(status["valid"], status)
        self.assertEqual(status["model_coverage"]["status"], "exception")
        self.assertEqual(status["model_coverage"]["exception_count"], 1)

    def test_recovery_words_in_another_command_do_not_bypass_coverage(self):
        from entigram.antigravity_hooks import is_lifecycle_recovery_command
        for command in ["echo etg task cover > rover.py", "python -c 'print(1)' # etg broker handoff", "etg task coverage; python mutate.py", "etg task coverage\npython mutate.py"]:
            self.assertFalse(is_lifecycle_recovery_command(command), command)
        self.assertTrue(is_lifecycle_recovery_command("etg broker handoff && etg broker status"))

    def test_all_three_host_adapters_apply_the_same_source_gate(self):
        from entigram.antigravity_hooks import handle_antigravity_hook
        # Codex and Claude share the adapter, while Antigravity invokes the
        # shared gate directly. Install declared hosts through the actual CLI API.
        from entigram.agent_hooks import install_agent_hooks
        import yaml
        path = self.root / ".etg" / "entigram.yaml"
        manifest = yaml.safe_load(path.read_text())
        manifest["agent_governance"]["active_agents"] = ["codex", "claude", "antigravity"]
        path.write_text(yaml.safe_dump(manifest))
        install_agent_hooks(self.root, engine="all")
        prepare_task(self.root, task_id="three-hosts", description="Change rover", scope=["rover.py"])
        handle_agent_hook(self.root, runtime="claude", event="session-start", payload={"session_id": "claude"})
        denied = handle_agent_hook(self.root, runtime="claude", event="pre-tool-use", payload={"session_id": "claude", "tool_name": "Edit", "tool_input": {"file_path": str(self.root / "rover.py")}})
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        handle_antigravity_hook(self.root, "pre-invocation", {"conversationId": "antigravity"})
        denied = handle_antigravity_hook(self.root, "pre-tool-use", {"conversationId": "antigravity", "toolCall": {"name": "replace_file_content", "args": {"TargetFile": str(self.root / "rover.py")}}})
        self.assertEqual(denied["decision"], "deny")


if __name__ == "__main__":
    unittest.main()
