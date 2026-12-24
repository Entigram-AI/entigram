import json
import os
import sqlite3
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
from entigram.governance.improvement import SafetyReview, REVIEW_KIND, safety_status
from entigram.governance.outcomes import Observation, Outcome, sqlite_write_transaction
from entigram.governance.runtime_safety import (
    RuntimeMonitor, SafetyException, TargetSample, sqlite_record_outcome, suspend, target_outcome,
)
from entigram.governance.target_readers import github_release_outcome, kubernetes_rollout_outcome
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
        raw = self.runtime(observed=False).execute("raw", GOOD)
        self.assertFalse(raw["ok"])
        self.assertEqual(raw["receipts"][0]["safety_denial"], "observer_required")
        self.allow.assert_not_called()
        self.allow.return_value = {"ok": False}
        denied = self.runtime().execute("deny", GOOD)
        self.assertIn("admission_denied", denied["safety"]["findings"])
        self.observer.assert_not_called()
        self.handler.assert_not_called()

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

    def test_cli_hold_blocks_native_mcp_writes_and_delivery(self):
        from entigram.mcp_service import EntigramMCPService

        output = StringIO()
        command = ["etg", "safety", "--dir", str(self.workspace), "suspend", "--reason", "Lost feed"]
        with patch.object(sys, "argv", command), redirect_stdout(output):
            main()
        hold = json.loads(output.getvalue())
        self.assertTrue(hold["writes_blocked"])
        self.assertIn(hold["subject"], self.broker.safety_status()["runtime"]["suspensions"])
        self.assertFalse(self.broker.delivery_status()["safety"]["valid"])
        writer = Mock()
        service = EntigramMCPService(str(self.workspace))
        self.assertIs(service._write_checked(self.broker, "save", {}, writer), False)
        writer.assert_not_called()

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


SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}


class Controls(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = str(self.root / "ledger.db")
        self.ledger = LedgerManager(self.db)
        self.addCleanup(self.ledger.close)
        self.write = Mock(return_value=OperationResult("success", True))
        self.authorize = Mock(return_value={"ok": True})
        self.healthy = True
        self.outcome = Outcome("host", {"path": "ok", "equals": True}, self.observe)

    def observe(self, key, args):
        return Observation(key, time.time(), {"ok": self.healthy})

    def executor(self, **options):
        op = Operation("save", "Save record", SCHEMA, self.write, self.authorize, **options)
        return ProgrammaticExecutor([op], HydratedPolicyMediator([], [op.contract()]), self.ledger,
                                    scope_id="tenant", scope_is_live=lambda: True)

    def status(self):
        return safety_status(self.ledger, self.root)

    def test_default_denial_and_discovery(self):
        ex = self.executor()
        info = ex.discover()["operations"][0]
        self.assertEqual(info["verification"], "observer_required")
        result = ex.invoke("missing", "save", {})
        self.assertFalse(result["ok"])
        self.assertEqual(result["receipts"][0]["safety_denial"], "observer_required")
        self.authorize.assert_not_called()
        self.write.assert_not_called()
        self.assertEqual(self.status()["coverage"]["missing_observers"], 1)

    def test_exception_never_verifies_or_grants_authority(self):
        ex = self.executor(exception=SafetyException("EX-17", "Legacy client", int(time.time())+60),
                           credential_boundary="shared")
        result = ex.invoke("gap", "save", {})
        self.assertTrue(result["ok"])
        self.assertEqual(result["safety"]["completion"], "unverified")
        recorded = self.ledger.safety_state()["cases"]["gap"]["steps"][0]
        self.assertEqual(recorded["exception"]["reference"], "EX-17")
        self.assertEqual(self.status()["coverage"]["credential_boundary_unconfirmed"], 1)
        self.authorize.return_value = {"ok": False}
        self.assertFalse(ex.invoke("unauthorized", "save", {})["ok"])
        self.write.assert_called_once()
        with self.assertRaises(ValueError):
            SafetyException("no", "", True)

    def test_expiry_and_suspend_between_admission_and_dispatch(self):
        for code in ("expired_exception", "runtime_suspended"):
            ex = self.executor(exception=SafetyException("EX", "Legacy", 1)) if code.startswith("expired") else self.executor(outcome=self.outcome)
            original = self.ledger.start_programmatic_step
            def start(*args):
                original(*args)
                if code == "runtime_suspended":
                    suspend(self.ledger, "Emergency stop")
            with patch.object(self.ledger, "start_programmatic_step", side_effect=start):
                result = ex.invoke(code, "save", {})
                self.assertEqual(result["receipts"][0]["safety_denial"], code)
        self.write.assert_not_called()
        second = LedgerManager(self.db)
        self.addCleanup(second.close)
        self.assertTrue(second.runtime_blocked())
        self.assertFalse(self.status()["valid"])
        self.assertTrue(self.executor(read_only=True).invoke("read", "save", {})["ok"])

    def test_hold_while_waiting_for_staging_denies_handler(self):
        from contextlib import contextmanager
        @contextmanager
        def open_stage():
            db = sqlite3.connect(":memory:")
            try:
                with sqlite_write_transaction(db) as tx:
                    suspend(self.ledger, "Revoked while opening")
                    yield tx
            finally:
                db.close()

        ex = self.executor(outcome=self.outcome, transaction=open_stage)
        result = ex.invoke("suspended", "save", {})
        receipt, = result["receipts"]
        self.assertEqual(receipt["transaction"], "rolled_back")
        self.assertEqual(receipt["safety_denial"], "runtime_suspended")
        self.write.assert_not_called()

    def test_candidate_suspension_prevents_commit(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE changes (v INTEGER)")
        def effect(args):
            db.execute("INSERT INTO changes VALUES (1)")
            suspend(self.ledger, "Control lost")
            return OperationResult("success", True)
        self.write.side_effect = effect
        ex = self.executor(outcome=self.outcome, transaction=lambda: sqlite_write_transaction(db))
        r = ex.invoke("staged", "save", {}, claimed_value=True)
        self.assertFalse(r["ok"])
        self.assertEqual(r["receipts"][0]["transaction"], "rolled_back")
        self.assertEqual(db.execute("SELECT * FROM changes").fetchall(), [])

    def test_monitor_expiration_drift_latch_and_signed_recovery(self):
        mon = RuntimeMonitor(self.ledger, "deployment", self.outcome, {}, ttl=30)
        self.assertTrue(self.ledger.runtime_blocked())
        ok = mon.poll()
        self.assertFalse(self.ledger.runtime_blocked())
        with patch("time.time", return_value=ok["expires_at"]):
            self.assertTrue(self.ledger.runtime_blocked())
        with self.assertRaises(ValueError):
            RuntimeMonitor(self.ledger, "deployment", self.outcome, {}, ttl=900)
        self.healthy = False
        self.assertEqual(mon.poll()["status"], "contradicted")
        self.assertEqual(mon.poll()["status"], "contradicted")
        status = self.status()
        subject, = status["runtime"]["suspensions"]
        self.assertFalse(status["valid"])
        self.assertFalse(self.executor(outcome=self.outcome).invoke("held", "save", {})["ok"])
        self.write.assert_not_called()
        root = self.root / "workspace"
        (root / ".etg").mkdir(parents=True)
        user = PersonalIdentity("user:reviewer", self.root/"key")
        user.create()
        registry = ProjectTrustRegistry(root, anchor_path=self.root/"pin")
        registry.initialize(project_id="demo", owner_identity=user, owner_public_key=user.public_record(),
                            owner_roles=["trust_admin", "safety_reviewer", "recovery_admin"])
        review = SafetyReview(self.ledger, root, registry)
        with self.assertRaises(ValueError):
            review.request(subject, "resume", "Monitor still unhealthy")
        self.healthy = True
        mon.poll()
        self.assertTrue(self.ledger.runtime_blocked())
        sign = lambda: user.sign(REVIEW_KIND, review.request(subject, "resume", "Verified target"))
        stale = sign()
        mon.poll()
        with self.assertRaises(ValueError):
            review.apply(stale)
        review.apply(sign())
        self.assertFalse(self.ledger.runtime_blocked())

    def test_monitor_cannot_silently_change_database_target(self):
        args = {"id": "o", "value": 3}
        first = sqlite_record_outcome("one.db", table="orders", key="id", column="value")
        second = sqlite_record_outcome("two.db", table="orders", key="id", column="value")
        RuntimeMonitor(self.ledger, "db", first, args)
        with self.assertRaises(ValueError):
            RuntimeMonitor(self.ledger, "db", second, args)

    def test_monitor_unavailable_and_no_secret_in_audit(self):
        observer = Mock(side_effect=OSError("secret"))
        mon = RuntimeMonitor(self.ledger, "feed", Outcome("sensor", {"path":"ok","equals": True}, observer), {})
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.return_value = True
        mon.serve(stop, interval=5)
        self.assertEqual(self.status()["runtime"]["unavailable"], ["feed"])
        self.assertNotIn("secret", json.dumps(self.ledger.safety_state()))


class Adapters(unittest.TestCase):
    def verdict(self, outcome, args):
        receipt = dict(call_id="call", contract_digest="contract", arguments_digest="args", result_digest="result")
        return outcome.verify(receipt, "tenant", args, time.time())["status"]

    def test_target_identity_state_and_freshness(self):
        cases = [
            ("github.release", dict(repository="org/app", tag="v1", commit="2"*40, published=True), {}, "commit"),
            ("cloud.rollout", dict(namespace="us", deployment="app", generation=2, image_digest="sha256:"+"a"*64,
                                   replicas=2), dict(observed_generation=2, ready_replicas=2), "ready_replicas"),
            ("enterprise.record", dict(tenant="t", id="14", version=17, state="active"), {}, "version"),
            ("finance.transfer", dict(account="acct", id="14", payee="p", currency="USD",
                                      amount_minor=501, state="settled"), {}, "payee"),
            ("device.telemetry", dict(device="d", boot_id="boot", minimum_sequence=5, state="idle"),
             dict(sequence=6, valid=True), "boot_id")]
        for profile, args, extra, change in cases:
            with self.subTest(profile=profile):
                actual = dict(args, **extra)
                read = Mock(side_effect=lambda identity: TargetSample(time.time(), actual))
                outcome = target_outcome(profile, read)
                self.assertEqual(self.verdict(outcome, args), "verified")
                self.assertNotIn(change, read.call_args.args[0])
                actual[change] = "different"
                self.assertNotEqual(self.verdict(outcome, args), "verified")
                read.side_effect = lambda target: TargetSample(1, dict(args, **extra))
                self.assertEqual(self.verdict(outcome, args), "unverified")

    def test_sqlite_fresh_connection_and_unique_target(self):
        with tempfile.TemporaryDirectory() as folder:
            db = str(Path(folder)/"orders.db")
            conn = sqlite3.connect(db)
            try:
                conn.execute("CREATE TABLE orders(id TEXT, value INTEGER)")
                obs = sqlite_record_outcome(db, table="orders", key="id", column="value")
                args = {"id": "o", "value": 3}
                conn.execute("INSERT INTO orders VALUES ('o',3)")
                self.assertEqual(self.verdict(obs, args), "unverified")
                conn.commit()
                self.assertEqual(self.verdict(obs, args), "verified")
                self.assertEqual(self.verdict(obs, dict(args, value=True)), "contradicted")
                conn.execute("INSERT INTO orders VALUES ('o',3)")
                conn.commit()
                self.assertEqual(self.verdict(obs, args), "unverified")
            finally:
                conn.close()


    def test_github_fixed_tag_and_commit(self):
        repo = Mock(full_name="org/app")
        repo.get_release.return_value = Mock(tag_name="v1", draft=False, published_at=123)
        repo.get_git_ref.return_value = Mock(ref="refs/tags/v1", object=Mock(type="tag", sha="a"*40))
        repo.get_git_tag.return_value = Mock(sha="a"*40, tag="v1", object=Mock(type="commit", sha="b"*40))
        args = dict(repository="org/app", tag="v1", published=True, commit="b"*40)
        outcome = github_release_outcome(repo, tag="v1")
        self.assertEqual(self.verdict(outcome, dict(args, tag="v2")), "unverified")
        repo.get_release.assert_not_called()
        self.assertEqual(self.verdict(outcome, args), "verified")
        repo.get_git_ref.assert_called_once_with("tags/v1")
        repo.get_release.return_value.draft = True
        self.assertEqual(self.verdict(outcome, args), "contradicted")
        repo.get_release.return_value.draft = False
        repo.get_git_ref.return_value.object = Mock(type="commit", sha="c"*40)
        self.assertEqual(self.verdict(outcome, args), "contradicted")
        repo.get_git_ref.side_effect = TimeoutError()
        self.assertEqual(self.verdict(outcome, args), "unverified")

    def test_kubernetes_stale_ready_replicas_and_digest(self):
        args = dict(namespace="prod", deployment="app", generation=9, replicas=2, image_digest="sha256:"+"a"*64)
        apps = Mock()
        item = apps.read_namespaced_deployment.return_value
        item.metadata.name, item.metadata.namespace = "app", "prod"
        item.metadata.generation, item.metadata.deletion_timestamp = 9, None
        item.spec.replicas, item.spec.paused = 2, False
        container = Mock(image="org/app@"+args["image_digest"])
        item.spec.template.spec.containers = [container]
        item.status = Mock(observed_generation=9, ready_replicas=2, updated_replicas=2, replicas=2, available_replicas=2)
        outcome = kubernetes_rollout_outcome(apps, namespace="prod", deployment="app")
        self.assertEqual(self.verdict(outcome, dict(args, namespace="unknown")), "unverified")
        apps.read_namespaced_deployment.assert_not_called()
        self.assertEqual(self.verdict(outcome, args), "verified")
        item.status.updated_replicas = 1
        self.assertEqual(self.verdict(outcome, args), "contradicted")
        item.status.updated_replicas = 2
        container.image = "org/app:latest"
        self.assertEqual(self.verdict(outcome, args), "contradicted")
        item.spec.template.spec.containers.append(Mock())
        self.assertEqual(self.verdict(outcome, args), "unverified")


if __name__ == "__main__":
    unittest.main()
