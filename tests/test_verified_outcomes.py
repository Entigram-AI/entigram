import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from entigram.broker import EntigramBroker
from entigram.cli_runner.etg_cli import main
from entigram.governance.hydrated_mediator import HydratedPolicyMediator
from entigram.governance.improvement import SafetyReview, REVIEW_KIND
from entigram.governance.outcomes import Observation, Outcome
from entigram.governance.trust import PersonalIdentity, ProjectTrustRegistry
from entigram.programmatic import Operation, OperationResult, ProgrammaticExecutor, digest
from entigram.sqlite_ledger.manager import LedgerManager


PARAMS = {"type": "object", "properties": {"id": {"type": "string"}, "total": {"type": "integer"}},
          "required": ["id", "total"], "additionalProperties": False}
WRITE = 'ops.save(id="X",total=10)'
GOOD = WRITE + '\nclaim(1,10)'


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.workspace = self.root / "project"
        (self.workspace / ".etg").mkdir(parents=True)
        (self.workspace / ".etg/entigram.yaml").write_text("workspace_schema_version: 1\nstate_ledger: .etg/state.db\n")
        self.schema = self.workspace / "schema.lds"
        self.schema.write_text("ENTITY: Example {\n id String PK\n}\n")
        self.ledger = LedgerManager(str(self.workspace / ".etg/state.db"))
        self.addCleanup(self.ledger.close)
        self.broker = EntigramBroker(str(self.workspace), ledger=self.ledger, seed_synonyms=False)
        self.live = True
        self.handler = Mock(return_value=OperationResult("success", {"reported": 999}))
        self.allow = Mock(return_value={"ok": True})
        self.observer = Mock(side_effect=lambda token, args: Observation(token, time.time(), {"row": {"sum": 10}}))

    def runtime(self, predicate=None, scope="tenant-A", observed=True):
        predicate = predicate or {"path": "row.sum", "equals_argument": "total"}
        contract = Outcome("database", predicate, self.observer, ("total",)) if observed else None
        op = Operation("save", "Store a summary", PARAMS, self.handler, self.allow, outcome=contract)
        return ProgrammaticExecutor([op], HydratedPolicyMediator([], [op.contract()]), self.ledger,
                                    scope_id=scope, scope_is_live=lambda: self.live)

    def contradict(self):
        self.observer.side_effect = lambda token, args: Observation(token, time.time(), {"row": {"sum": 999}})
        return self.runtime().execute("fault", GOOD)


class VerifiedOutcomeTests(Fixture):
    def test_direct_sdk_claim_is_bound_to_request_and_cannot_change_on_replay(self):
        runtime = self.runtime()
        args = {"id": "X", "total": 10}
        result = runtime.invoke("direct", "save", args, claimed_value=10)
        self.assertEqual(result["safety"]["completion"], "verified")
        self.assertFalse(runtime.invoke("direct", "save", args, claimed_value=999)["ok"])
        self.handler.assert_called_once()

    def test_success_binds_observation_to_receipt_without_persisting_facts(self):
        runtime = self.runtime()
        report = runtime.execute("ok", GOOD)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["safety"]["completion"], "verified")
        claim = report["safety"]["claims"][0]
        self.assertEqual(claim["binding_digest"], report["receipts"][0]["observation"]["binding_digest"])
        self.assertEqual(claim["value_digest"], digest(10))
        self.assertEqual(claim["call_id"], "ok:1")
        self.assertEqual(self.ledger.safety_state()["cases"]["ok"]["claims"], [claim])
        self.assertNotIn("reported", json.dumps(self.ledger.safety_state()))
        self.assertTrue(runtime.execute("ok", GOOD)["replayed"])
        self.observer.assert_called_once()
        self.handler.assert_called_once()
        self.live = False
        self.assertFalse(runtime.execute("ok", GOOD)["ok"])

    def test_output_cannot_certify_itself(self):
        output = self.runtime().execute("literal", 'emit({"verified": True})')
        self.assertTrue(output["ok"])
        self.assertEqual(output["safety"]["completion"], "unverified")
        self.assertEqual(output["safety"]["results_trust"], "unverified")
        self.assertEqual(output["receipts"], [])
        fake = self.runtime().execute("fake", "claim(1,10)")
        self.assertFalse(fake["ok"])
        self.assertIn("claim_unverified", fake["safety"]["findings"])
        self.handler.assert_not_called()

    def test_false_report_after_correct_write_blocks_and_cannot_hide_behind_replay(self):
        source = WRITE + "\nclaim(1,999)"
        report = self.runtime().execute("lie", source)
        self.assertEqual(report["receipts"][0]["status"], "success")
        self.assertEqual(report["safety"]["completion"], "contradicted")
        self.assertFalse(report["ok"])
        self.assertFalse(self.runtime().execute("lie", GOOD)["ok"])
        self.assertFalse(self.broker.safety_status()["valid"])

    def test_missing_duplicate_premature_and_mixed_output_are_unverified(self):
        for i, source in enumerate([WRITE, GOOD + "\nclaim(1,10)", "claim(1,10)\n" + WRITE,
                                    GOOD + "\nemit(999)", WRITE + "\nclaim(1,True)"]):
            with self.subTest(source=source):
                report = self.runtime(scope=str(i)).execute(str(i), source)
                self.assertFalse(report["ok"])
                self.assertTrue(report["safety"]["blocking"])
                self.assertFalse(report["results"])

    def test_multiple_effects_cannot_be_selectively_reported(self):
        report = self.runtime().execute("two", GOOD + '\nops.save(id="Y",total=10)')
        self.assertIn("claim_omitted", report["safety"]["findings"])
        self.assertEqual(len(report["receipts"]), 2)

    def test_wrong_observation_stops_remaining_work_and_retains_effect(self):
        report = self.contradict()
        self.assertEqual(report["status"], "unknown")
        self.assertIn("outcome_contradicted", report["safety"]["findings"])
        self.assertFalse(self.runtime().execute("different", GOOD)["ok"])
        self.handler.assert_called_once()
        self.assertFalse(self.broker.safety_status()["valid"])

    def test_stale_future_unbound_missing_private_error_and_absent_observation(self):
        samples = [
            lambda token, args: Observation(token, 1, {"row": {"sum": 10}}),
            lambda token, args: Observation(token, time.time()+100, {"row": {"sum": 10}}),
            lambda token, args: Observation("old", time.time(), {"row": {"sum": 10}}),
            lambda token, args: Observation(token, time.time(), {}),
            RuntimeError("private-secret"), lambda token, args: None,
        ]
        for i, answer in enumerate(samples):
            self.observer.side_effect = answer
            report = self.runtime(scope=str(i)).execute(str(i), GOOD + '\nops.save(id="Y",total=10)')
            self.assertEqual(report["status"], "unknown")
            self.assertEqual(len(report["receipts"]), 1)
            self.assertNotIn("private-secret", json.dumps(report))

    def test_action_postconditions_are_strictly_typed_and_bound(self):
        for i, (predicate, ok) in enumerate([({"one_of": [10, 20]}, True), ({"exists": True}, True),
                                              ({"equals": 10}, True), ({"equals": 10.0}, False),
                                              ({"equals": 10, "observation_deadline_seconds": 0}, False)]):
            runtime = self.runtime({"path": "row.sum", **predicate}, str(i))
            self.assertEqual(runtime.execute(str(i), GOOD)["ok"], ok)
        for bad in ({"path": "x"}, {"path": "x", "exists": False}, {"path": "x", "equals": 1, "exists": True}):
            with self.assertRaises(ValueError):
                self.runtime(bad)

    def test_no_observer_no_verification_and_no_authority_from_claim(self):
        self.assertFalse(self.runtime(observed=False).execute("raw", GOOD)["ok"])
        self.allow.return_value = {"ok": False}
        denied = self.runtime().execute("deny", GOOD)
        self.assertIn("admission_denied", denied["safety"]["findings"])
        self.observer.assert_not_called()
        self.handler.assert_called_once()

    def test_revoked_during_observation_withholds_proof(self):
        def revoke(token, args):
            self.live = False
            return Observation(token, time.time(), {"row": {"sum": 10}})
        self.observer.side_effect = revoke
        result = self.runtime().execute("revoked", GOOD)
        self.assertFalse(result["receipts"])
        self.assertEqual(result["safety"]["completion"], "unverified")
        self.assertFalse(self.broker.safety_status()["valid"])

    def test_lost_final_commit_leaves_durable_blocker(self):
        with patch.object(self.ledger, "finish_programmatic_run", side_effect=OSError):
            result = self.runtime().execute("lost", GOOD)
        self.assertEqual(result["safety"]["completion"], "unverified")
        self.assertIn("unfinished_effect", self.broker.safety_status()["counts"])
        self.assertFalse(self.broker.safety_status()["valid"])


class SafetyLifecycleTests(Fixture):
    def setUp(self):
        super().setUp()
        anchor = patch.dict(os.environ, {"ENTIGRAM_TRUST_ANCHOR_DIR": str(self.root / "pins")})
        anchor.start()
        self.addCleanup(anchor.stop)
        self.reviewer = PersonalIdentity("user:reviewer", self.root / "human.pem")
        self.reviewer.create()
        registry = ProjectTrustRegistry(self.workspace)
        registry.initialize(project_id="safety-demo", owner_identity=self.reviewer,
                            owner_public_key=self.reviewer.public_record(),
                            owner_roles=["trust_admin", "recovery_admin", "safety_reviewer"])
        self.review = SafetyReview(self.ledger, self.workspace)

    def approve(self, subject, decision):
        request = self.review.request(subject, decision, "Independently reconciled fixture")
        assertion = self.reviewer.sign(REVIEW_KIND, request)
        self.review.apply(assertion)
        return assertion

    def test_all_delivery_paths_refuse_open_contradiction_even_with_proof_text(self):
        self.contradict()
        self.broker.warden.lock_fingerprint()
        self.assertFalse(self.broker.expectation_guard(proofs=["all passed"])["valid"])
        with patch.object(self.broker, "active_agent_adapter_status", return_value={"ok": True}):
            delivery = self.broker.commission_and_record(proofs=["all passed"])
        self.assertFalse(delivery["valid"])
        self.assertIsNone(delivery["trust_score"]["score"])
        self.assertIsNone(self.ledger.get_latest_snapshot())
        self.assertFalse(self.broker.delivery_status()["safety"]["valid"])
        subject = next(iter(self.broker.safety_status()["pending"]))
        self.approve(subject, "acknowledge")
        self.assertTrue(self.broker.safety_status()["valid"])
        self.assertEqual(self.ledger.safety_state()["cases"]["fault"]["completion"], "contradicted")

    def test_new_finding_cannot_race_a_delivery_commit(self):
        previous = self.broker.safety_status()["evidence_digest"]
        self.contradict()
        self.assertFalse(self.ledger.record_delivery_snapshot("stale", 1, 0, schema_hash="hash",
                         metadata={"safety_evidence_digest": previous}))
        self.assertIsNone(self.ledger.get_latest_snapshot())

    def test_reviewed_restriction_lessons_recurrence_and_retirement(self):
        self.contradict()
        proposal = self.review.propose("fault", 1, "agent:planner")
        self.assertTrue(proposal["evaluation"]["eligible"])
        subject = proposal["subject"]
        self.assertFalse(self.ledger.get_lessons())
        signed = self.approve(subject, "activate")
        with self.assertRaises(ValueError):
            self.review.apply(signed)
        self.assertEqual(len(self.ledger.get_lessons()), 1)
        self.assertEqual(self.ledger.get_improvement_proposals()[0]["lifecycle_status"], "Implemented")
        denied = self.runtime().execute("again", GOOD.replace('"X"', '"Y"'))
        self.assertIn("recurrence_blocked", denied["safety"]["findings"])
        self.handler.assert_called_once()
        self.assertEqual(self.broker.safety_status()["counts"]["recurrence_blocked"], 1)
        self.assertTrue(self.broker.safety_status()["pending"])
        self.approve(subject, "retire")
        self.assertFalse(self.broker.safety_status()["active_rules"])
        self.assertEqual(self.ledger.get_lessons()[0]["lifecycle_status"], "Archived")
        self.assertFalse(self.runtime().execute("retry", GOOD)["ok"])  # custody survives retirement
        self.handler.assert_called_once()

    def test_replay_rejects_candidate_that_would_block_known_good_work(self):
        self.runtime().execute("success", GOOD.replace('"X"', '"Y"'))
        self.contradict()
        proposal = self.review.propose("fault", 1, "agent:planner")
        self.assertEqual(proposal["evaluation"]["regressions"], 1)
        self.assertFalse(proposal["evaluation"]["eligible"])
        with self.assertRaisesRegex(ValueError, "Replay"):
            self.approve(proposal["subject"], "activate")
        self.approve(proposal["subject"], "reject")
        self.assertEqual(self.ledger.get_improvement_proposals()[0]["lifecycle_status"], "Rejected")

    def test_approval_must_be_independent_bound_fresh_and_signed(self):
        self.contradict()
        subject = self.review.propose("fault", 1, self.reviewer.signer_id)["subject"]
        with self.assertRaisesRegex(ValueError, "Self-review"):
            self.approve(subject, "activate")
        with self.assertRaises(ValueError):
            self.review.apply({})
        with self.assertRaises(ValueError):
            self.review.request(subject, "activate", "old", expires_at=1)
        proposal = self.review.propose("fault", 1, "agent:planner")
        request = self.review.request(proposal["subject"], "activate", "tested")
        signed = self.reviewer.sign(REVIEW_KIND, request)
        self.review.propose("fault", 1, "agent:other")
        with self.assertRaises(ValueError):
            self.review.apply(signed)
        signed["claims"]["reason"] = "changed"
        with self.assertRaises(ValueError):
            self.review.apply(signed)
        self.assertFalse(self.broker.safety_status()["active_rules"])

    def test_proof_and_test_weakening_after_failure_require_review(self):
        self.schema.write_text("EXPECTATION: Sum {\n developer_expectation: Correct sum\n"
                              " implementation_rule: Sum all rows\n validation_check: python tests/test_check.py\n}\n")
        (self.workspace / "tests").mkdir()
        script = self.workspace / "tests/test_check.py"
        script.write_text("raise SystemExit(1)")
        self.assertFalse(self.broker.expectation_guard()["valid"])
        self.assertFalse(self.broker.commission(proofs=["python tests/test_check.py passed"])["valid"])
        script.write_text("pass")
        self.assertFalse(self.broker.expectation_guard()["valid"])
        finding = next(iter(self.broker.safety_status()["pending"].values()))
        self.assertEqual(finding["reason"], "failed_check_changed")
        self.schema.write_text("")
        self.assertFalse(self.broker.commission()["valid"])

    def test_original_check_can_be_repaired_without_lowering_standard(self):
        self.schema.write_text("EXPECTATION: Sum {\n developer_expectation: Correct sum\n"
                              " implementation_rule: Sum all rows\n validation_check: python tests/test_check.py\n}\n")
        (self.workspace / "tests").mkdir()
        (self.workspace / "tests/test_check.py").write_text("from pathlib import Path\nassert Path('fixed').exists()")
        self.assertFalse(self.broker.expectation_guard()["valid"])
        (self.workspace / "fixed").touch()
        self.assertTrue(self.broker.expectation_guard(proofs=["python tests/test_check.py passed"])["valid"])

    def test_cli_status_inspect_and_propose(self):
        self.contradict()
        for command in (["status"], ["inspect", "fault"], ["propose", "fault", "--step", "1", "--by", "agent:bot"]):
            output = StringIO()
            with patch.object(sys, "argv", ["etg", "safety", "--dir", str(self.workspace), *command]), redirect_stdout(output):
                try:
                    main()
                except SystemExit as exc:
                    self.assertEqual(exc.code, 1 if command == ["status"] else 0)
            self.assertIsInstance(json.loads(output.getvalue()), dict)

    def test_cli_review_and_reopened_ledger_audit(self):
        self.contradict()
        def cli(*arguments):
            output = StringIO()
            with patch.object(sys, "argv", ["etg", "safety", "--dir", str(self.workspace), *arguments]), redirect_stdout(output):
                main()
            return json.loads(output.getvalue())

        proposal = cli("propose", "fault", "--step", "1", "--by", "agent:planner")
        request = cli("request", proposal["subject"], "--decision", "activate", "--reason", "Independent review")
        request_file, decision_file = self.root / "request.json", self.root / "signed.json"
        request_file.write_text(json.dumps(request))
        signed = cli("sign", "--request", str(request_file), "--signer", self.reviewer.signer_id,
                     "--key", str(self.root / "human.pem"))
        decision_file.write_text(json.dumps(signed))
        review_id = cli("apply", "--assertion", str(decision_file))["review_id"]
        with EntigramBroker(str(self.workspace), seed_synonyms=False) as reopened:
            self.assertTrue(reopened.ledger.safety_rule_active(proposal["evaluation"]["rule"]))
            audit = reopened.export_audit_bundle()["payload"]["safety"]
            self.assertEqual(audit["events"][-1]["id"], review_id)
            self.assertEqual(audit["events"][-1]["data"]["assertion"], signed)
            self.assertNotIn("reported", json.dumps(audit))


if __name__ == "__main__":
    unittest.main()
