import copy
import json
import tempfile
import threading
import unittest
from entigram.governance.runtime_safety import SafetyException
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from entigram.governance.hydrated_mediator import HydratedPolicyMediator
from entigram.programmatic import Operation, OperationResult, ProgramError, ProgramLimits, ProgrammaticExecutor, digest
from entigram.sqlite_ledger.manager import LedgerManager


EMPTY = {"type": "object", "properties": {}, "additionalProperties": False, "x-entigram-repeatable": True}


# Exercise legacy unobserved writes only under an explicit host exception.
WAIVER = SafetyException("test-only", "Exercise receipt compatibility", 4102444800)


class ProgrammaticTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / "state.db")
        self.ledger = LedgerManager(self.path)
        self.addCleanup(self.ledger.close)
        self.read = Mock(return_value=OperationResult("success", [
            {"pending": True, "value": 3}, {"pending": False, "value": 100}, {"pending": True, "value": 7}]))
        self.write = Mock(return_value=OperationResult("success", {"ok": True}))
        self.auth = Mock(return_value={"ok": True})
        self.scope_live = Mock(return_value=True)
        self.operations = [Operation("read_rows", "Read pending row data", EMPTY, self.read, self.auth, read_only=True),
            Operation("write_summary", "Update summary. Prerequisite: read_rows", {
                "type": "object", "properties": {"id": {"type": "string"}, "total": {"type": "integer"}},
                "required": ["id", "total"], "additionalProperties": False}, self.write, self.auth, exception=WAIVER)]
        self.runtime = self.make_runtime()

    def make_runtime(self, *, operations=None, limits=None, scope="tenant-A"):
        ops = operations or self.operations
        mediator = HydratedPolicyMediator([], [op.contract() for op in ops])
        return ProgrammaticExecutor(ops, mediator, self.ledger, scope_id=scope, scope_is_live=self.scope_live, limits=limits)

    def test_discovery_is_bounded_and_schemas_are_on_demand(self):
        summary = self.runtime.discover("pending", detail="summary")
        self.assertEqual([x["name"] for x in summary["operations"]], ["read_rows"])
        self.assertNotIn("parameters", summary["operations"][0])
        self.assertTrue(summary["operations"][0]["mediator_ready"])
        self.assertEqual(summary["operations"][0]["authorization"], "fresh_host_check_required")
        full = self.runtime.discover("pending", detail="full")
        self.assertEqual(full["operations"][0]["parameters"], EMPTY)
        full["operations"][0]["parameters"]["additionalProperties"] = True
        self.assertFalse(self.runtime.discover("pending", detail="full")["operations"][0]["parameters"]["additionalProperties"])
        self.assertEqual(self.runtime.discover(limit=1)["next_offset"], 1)
        self.assertIsNone(self.runtime.discover(limit=1, offset=1)["next_offset"])
        self.assertEqual(self.runtime.discover("notfound")["operations"], [])
        self.read.assert_not_called()
        self.auth.assert_not_called()
        for args in ({"limit": 1000}, {"offset": -1}, {"detail": "everything"}, {"query": "x"*201}):
            with self.assertRaises(ProgramError):
                self.runtime.discover(**args)

    def test_data_dependent_program_admits_and_receipts_every_call(self):
        source = '''rows = ops.read_rows()
total = 0
for row in rows:
    if row["pending"]:
        total = total + row["value"]
ops.write_summary(id="summary-1", total=total)
emit({"total": total})
'''
        report = self.runtime.execute("aggregate-1", source)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["results"], [{"total": 10}])
        self.write.assert_called_once_with({"id": "summary-1", "total": 10})
        self.assertEqual(self.auth.call_count, 2)
        receipts = self.ledger.get_programmatic_receipts("aggregate-1")
        self.assertEqual([r["status"] for r in receipts], ["success", "success"])
        self.assertTrue(all(r["host_authorized"] and r["admission"][0]["outcome"] == "ALLOW" for r in receipts))
        self.assertEqual(receipts[1]["arguments_digest"], digest({"id": "summary-1", "total": 10}))
        self.assertNotIn("value", receipts[0])  # intermediate data is not copied into audit metadata

    def test_started_receipt_precedes_effect(self):
        def handler(args):
            receipt = self.ledger.get_programmatic_receipts("ordered")[0]
            self.assertEqual(receipt["status"], "started")
            return OperationResult("success", 1)
        self.operations[0] = Operation("read_rows", "Read rows", EMPTY, handler, self.auth, read_only=True)
        report = self.make_runtime().execute("ordered", "emit(ops.read_rows())")
        self.assertTrue(report["ok"])

    def test_prerequisite_and_schema_denials_never_dispatch(self):
        for source in ('ops.write_summary(id="x", total=1)', 'ops.read_rows(unmodeled=True)'):
            report = self.runtime.execute("deny-"+str(len(source)), source)
            self.assertEqual(report["status"], "denied", report)
            self.read.assert_not_called()
            self.write.assert_not_called()
            self.auth.assert_not_called()
            self.assertEqual(report["receipts"][0]["admission"][0]["outcome"], "DENY")

    def test_authorization_is_fresh_on_every_iteration(self):
        self.auth.side_effect = [{"ok": True}, {"ok": False}, {"ok": True}]
        report = self.runtime.execute("revoke", "for i in range(3):\n    ops.read_rows()")
        self.assertEqual(report["status"], "denied")
        self.assertEqual(self.auth.call_count, 2)
        self.assertEqual(self.read.call_count, 1)
        self.assertEqual([r["status"] for r in report["receipts"]], ["success", "denied"])

    def test_authorizer_cannot_rewrite_admitted_arguments(self):
        def change(args):
            args["extra"] = "not authorized"
            return {"ok": True}
        self.operations[0] = Operation("read_rows", "Read rows", EMPTY, self.read, change, read_only=True)
        self.assertTrue(self.make_runtime().execute("copy", "ops.read_rows()")["ok"])
        self.read.assert_called_once_with({})

    def test_authorization_failure_is_closed_and_details_are_not_leaked(self):
        self.auth.side_effect = RuntimeError("PRIVATE-CREDENTIAL")
        report = self.runtime.execute("auth-fail", "ops.read_rows()")
        self.assertEqual(report["status"], "denied")
        self.assertNotIn("PRIVATE-CREDENTIAL", json.dumps(report))
        self.read.assert_not_called()

    def test_completed_execution_is_historical_and_never_rerun(self):
        source = "emit(len(ops.read_rows()))"
        first = self.runtime.execute("once", source)
        second = self.make_runtime().execute("once", source)
        self.assertTrue(first["ok"])
        self.assertTrue(second["replayed"])
        self.assertEqual(second["results"], [3])
        self.read.assert_called_once()
        self.assertEqual(self.runtime.execute("once", "emit(42)")["status"], "denied")
        self.assertEqual(self.make_runtime(scope="tenant-B").execute("once", source)["status"], "denied")

    def test_unknown_execution_is_not_resumed(self):
        source = "ops.read_rows()"
        self.ledger.claim_programmatic_run("crashed", digest({"program": source}), self.runtime.scope_digest, self.runtime.catalog_digest)
        report = self.runtime.execute("crashed", source)
        self.assertEqual(report["status"], "unknown")
        self.assertTrue(report["replayed"])
        self.read.assert_not_called()

    def test_unknown_effect_is_not_retried_under_another_execution_id(self):
        self.write.side_effect = RuntimeError("effect may have applied; PRIVATE-CREDENTIAL")
        source = 'ops.read_rows()\nops.write_summary(id="x", total=1)\nops.read_rows()'
        first = self.runtime.execute("uncertain", source)
        self.assertEqual(first["status"], "unknown")
        self.assertEqual(self.read.call_count, 1)
        second = self.make_runtime().execute("new-id", source)
        self.assertEqual(second["status"], "denied")
        self.assertEqual(self.write.call_count, 1)
        self.assertNotIn("PRIVATE-CREDENTIAL", json.dumps(first))

    def test_journal_failure_before_dispatch_does_not_execute(self):
        with patch.object(self.ledger, "start_programmatic_step", side_effect=OSError("disk full")):
            report = self.runtime.execute("no-custody", "ops.read_rows()")
        self.assertFalse(report["ok"])
        self.read.assert_not_called()

    def test_changes_during_started_receipt_commit_prevent_dispatch_and_release_custody(self):
        schema = {"type": "object", "properties": {"object_id": {"type": "string"}},
                  "required": ["object_id"], "additionalProperties": False}
        original = self.ledger.start_programmatic_step
        for mode, expected in (("cancel", "PROGRAM_CANCELLED"), ("scope", "AUTHORIZATION_SCOPE_INACTIVE"),
                               ("deadline", "PROGRAM_EXECUTION_LIMIT"), ("contract", "OPERATION_CONTRACT_CHANGED")):
            with self.subTest(mode=mode):
                operation = Operation("update_object", "Update object", copy.deepcopy(schema), self.write, self.auth, exception=WAIVER)
                runtime = self.make_runtime(operations=[operation])
                cancel = threading.Event()
                source = 'ops.update_object(object_id="' + mode + '")'
                with patch("entigram.programmatic.time.monotonic", return_value=0) as clock:
                    def commit(*args, **kwargs):
                        original(*args, **kwargs)
                        if mode == "cancel":
                            cancel.set()
                        elif mode == "scope":
                            self.scope_live.return_value = False
                        elif mode == "deadline":
                            clock.return_value = 100
                        else:
                            runtime._mediator.tools[0]["parameters"]["additionalProperties"] = True
                    with patch.object(self.ledger, "start_programmatic_step", side_effect=commit):
                        report = runtime.execute("commit-" + mode, source, cancel=cancel)
                self.assertEqual(report["error"], expected)
                self.assertEqual(self.ledger.get_programmatic_receipts("commit-" + mode)[0]["status"], "denied")
                self.write.assert_not_called()
                self.scope_live.return_value = True
                operation = Operation("update_object", "Update object", copy.deepcopy(schema), self.write, self.auth, exception=WAIVER)
                self.assertTrue(self.make_runtime(operations=[operation]).execute("retry-" + mode, source)["ok"])
                self.write.assert_called_once()
                self.write.reset_mock()

    def test_revocation_during_final_commit_withholds_new_and_historical_results(self):
        original = self.ledger.finish_programmatic_run
        def commit(*args, **kwargs):
            original(*args, **kwargs)
            self.scope_live.return_value = False
        source = "emit(len(ops.read_rows()))"
        with patch.object(self.ledger, "finish_programmatic_run", side_effect=commit):
            report = self.runtime.execute("final-revoked", source)
        self.assertEqual(report["error"], "AUTHORIZATION_SCOPE_INACTIVE")
        self.assertEqual(report["results"], [])
        self.assertEqual(report["receipts"], [])
        self.assertEqual(self.runtime.execute("final-revoked", source)["results"], [])
        self.scope_live.return_value = True
        restored = self.runtime.execute("final-revoked", source)
        self.assertEqual(restored["results"], [3])
        self.assertTrue(restored["replayed"])
        self.read.assert_called_once()

    def test_lost_post_effect_receipt_is_unknown_and_stops(self):
        with patch.object(self.ledger, "finish_programmatic_step", side_effect=OSError("disk full")):
            report = self.runtime.execute("lost-step", "ops.read_rows()\nops.read_rows()")
        self.assertEqual(report["status"], "unknown")
        self.read.assert_called_once()
        self.assertEqual(self.runtime.execute("lost-step", "ops.read_rows()\nops.read_rows()")["status"], "unknown")

    def test_lost_final_receipt_does_not_claim_confirmation(self):
        with patch.object(self.ledger, "finish_programmatic_run", side_effect=OSError("disk full")):
            report = self.runtime.execute("lost-final", "emit(ops.read_rows())")
        self.assertEqual(report["status"], "unknown")
        self.assertEqual(report["results"], [])
        self.assertEqual(self.runtime.execute("lost-final", "emit(ops.read_rows())")["status"], "unknown")
        self.read.assert_called_once()

    def test_contract_drift_is_rejected_before_next_effect(self):
        def inspect(args):
            self.runtime._mediator.tools[1]["parameters"]["additionalProperties"] = True
            return OperationResult("success", [])
        self.read.side_effect = inspect
        report = self.runtime.execute("drift", 'ops.read_rows()\nops.write_summary(id="x", total=1)')
        self.assertEqual(report["error"], "OPERATION_CONTRACT_CHANGED")
        self.write.assert_not_called()

    def test_complete_ast_is_validated_before_first_effect(self):
        unsupported = ["import os", "while True: emit(1)", "emit.__globals__", "ops.__class__", "open('file')",
                       "[ops.read_rows() for i in range(2)]", "x = ops.read_rows\nx()", "for ops in [1]: emit(ops)",
                       "def f(): emit(1)", "ops.read_rows(**{})", "try:\n    emit(1)\nexcept:\n    emit(2)"]
        for i, source in enumerate(unsupported):
            with self.subTest(source=source):
                report = self.runtime.execute("bad-"+str(i), "ops.read_rows()\n"+source)
                self.assertFalse(report["ok"])
        self.read.assert_not_called()

    def test_operation_output_is_data_not_code(self):
        self.read.return_value = OperationResult("success", "__import__('os').system('must not run')")
        result = self.runtime.execute("untrusted", "emit(ops.read_rows())")
        self.assertEqual(result["results"], [self.read.return_value.value])

    def test_resources_are_bounded(self):
        cases = [(ProgramLimits(items=3), "for i in range(1000000): emit(i)"),
                 (ProgramLimits(steps=5), "for i in range(100): emit(i)"),
                 (ProgramLimits(calls=1), "ops.read_rows()\nops.read_rows()"),
                 (ProgramLimits(output_bytes=2), "emit('too large')"),
                 (ProgramLimits(value_bytes=5), "x = 'too large'"),
                 (ProgramLimits(), "x = 'x' * 100000000000"),
                 (ProgramLimits(), "x = '%1000000000s' % 'x'")]
        for index, (limits, source) in enumerate(cases):
            report = self.make_runtime(limits=limits).execute("limit-"+str(index), source)
            self.assertFalse(report["ok"], report)
        self.assertFalse(self.runtime.execute("source-limit", "x"*40000)["ok"])
        with patch("entigram.programmatic.time.monotonic", side_effect=[0, 100, 100]):
            report = self.runtime.execute("time-limit", "emit(1)")
        self.assertFalse(report["ok"])

    def test_results_are_confirmed_before_satisfying_prerequisites(self):
        for status in ("error", "unknown"):
            self.read.return_value = OperationResult(status, {"error": "not available"})
            report = self.make_runtime().execute("read-"+status, 'ops.read_rows()\nops.write_summary(id="x", total=1)')
            self.assertEqual(report["status"], status)
            self.write.assert_not_called()

    def test_atomic_run_claim_across_connections(self):
        def claim(_):
            ledger = LedgerManager(self.path)
            try:
                return ledger.claim_programmatic_run("race", digest("source"), digest("scope"), digest("catalog"))["created"]
            finally:
                ledger.close()
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(claim, range(4))), 1)

    def test_bindings_require_exact_mediator_contracts_and_host_authorization(self):
        with self.assertRaises(ValueError):
            self.make_runtime(operations=[Operation("x", "x", EMPTY, self.read, None)])
        with self.assertRaises(ProgramError):
            ProgrammaticExecutor(self.operations, HydratedPolicyMediator([], []), self.ledger, scope_id="x", scope_is_live=self.scope_live)

    def test_revoked_scope_blocks_discovery_and_historical_results(self):
        source = "emit(ops.read_rows())"
        self.assertTrue(self.runtime.execute("scoped", source)["ok"])
        self.scope_live.return_value = False
        with self.assertRaises(ProgramError):
            self.runtime.discover()
        replay = self.runtime.execute("scoped", source)
        self.assertEqual(replay["error"], "AUTHORIZATION_SCOPE_INACTIVE")
        self.assertEqual(replay["results"], [])
        self.read.assert_called_once()

    def test_revocation_during_authorization_or_callback_stops_the_program(self):
        def revoke_authority(args):
            self.scope_live.return_value = False
            return {"ok": True}
        self.auth.side_effect = revoke_authority
        self.assertFalse(self.runtime.execute("pre-revoke", "ops.read_rows()")["ok"])
        self.read.assert_not_called()
        self.scope_live.return_value = True
        self.auth.side_effect = None
        def revoke_after_effect(args):
            self.scope_live.return_value = False
            return OperationResult("success", "private result")
        self.read.side_effect = revoke_after_effect
        report = self.runtime.execute("post-revoke", "emit(ops.read_rows())")
        self.assertEqual(report["results"], [])
        self.assertEqual(report["receipts"], [])
        self.assertEqual(self.ledger.get_programmatic_receipts("post-revoke")[0]["status"], "success")
        self.assertEqual(report["status"], "denied")

    def test_uncertain_writes_keep_identity_custody_even_when_repeatable(self):
        schema = {"type": "object", "properties": {"object_id": {"type": "string"}, "note": {"type": "string"}},
                  "required": ["object_id", "note"], "additionalProperties": False,
                  "x-entigram-repeatable": True}
        operation = Operation("update_object", "Update object", schema, self.write, self.auth, repeatable=True, exception=WAIVER)
        self.write.return_value = OperationResult("unknown", None)
        first = self.make_runtime(operations=[operation]).execute("unknown-repeat", 'ops.update_object(object_id="A", note="one")')
        second = self.make_runtime(operations=[operation]).execute("unknown-changed", 'ops.update_object(object_id="A", note="changed")')
        self.assertEqual(first["status"], "unknown")
        self.assertEqual(second["status"], "denied")
        self.write.assert_called_once()
        self.write.return_value = OperationResult("success", True)
        runtime = self.make_runtime(operations=[operation])
        self.assertTrue(runtime.execute("repeat-success", 'for i in range(2):\n    ops.update_object(object_id="B", note="ok")')["ok"])
        self.assertEqual(self.write.call_count, 3)

    def test_limits_and_execution_ids_fail_closed_without_echoing_large_input(self):
        for limits in (ProgramLimits(calls=1.5), ProgramLimits(seconds=float("nan")), ProgramLimits(seconds=float("inf"))):
            with self.assertRaises(ValueError):
                self.make_runtime(limits=limits)
        report = self.runtime.execute("private"*1000, "emit(1)")
        self.assertIsNone(report["execution_id"])
        self.assertLess(len(json.dumps(report)), 500)
        with self.assertRaises(ProgramError):
            self.make_runtime(limits=ProgramLimits(value_bytes=50)).discover(detail="full")

    def test_program_success_discloses_required_finalization(self):
        ops = [Operation(name, name, EMPTY, self.read, self.auth, read_only=True)
               for name in ("read_rows", "close_workflow")]
        mediator = HydratedPolicyMediator(
            [{"kind": "task", "content": "Record your final decision by calling the close_workflow tool."}],
            [op.contract() for op in ops])
        runtime = ProgrammaticExecutor(ops, mediator, self.ledger, scope_id="workflow", scope_is_live=self.scope_live)
        report = runtime.execute("unfinished", "ops.read_rows()")
        self.assertTrue(report["ok"])
        self.assertTrue(report["pending_obligations"]["finalization"])

    def test_signed_action_grants_and_exact_approvals_remain_required(self):
        from entigram.governance.action_admission import ActionAdmissionEngine
        from tests.test_action_admission import ActionAdmissionTestCase, NOW, request
        fixture = ActionAdmissionTestCase()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        engine = ActionAdmissionEngine(fixture.workspace, now=NOW)
        trusted = request()
        trusted["authority"] = fixture.sign_grant()
        approval = fixture.approve(engine, trusted)
        approvals = []
        def authorize(args):
            action = copy.deepcopy(trusted)
            action["target"] = {"release_id": args["release_id"]}
            action["approvals"] = approvals
            return engine.validate("publish_release", action)
        schema = {"type": "object", "properties": {"release_id": {"type": "string"}},
                  "required": ["release_id"], "additionalProperties": False}
        operation = Operation("publish_release", "Publish a release", schema, self.write, authorize, exception=WAIVER)
        source = 'ops.publish_release(release_id="release-2026-08-16")'
        missing = self.make_runtime(operations=[operation]).execute("approval-missing", source)
        self.assertEqual(missing["receipts"][0]["host_admission"]["outcome"], "ESCALATE")
        self.write.assert_not_called()
        approvals.append(approval)
        valid = self.make_runtime(operations=[operation]).execute("approval-valid", source)
        self.assertTrue(valid["ok"], valid)
        changed = self.make_runtime(operations=[operation]).execute("approval-other-target", 'ops.publish_release(release_id="another-release")')
        self.assertEqual(changed["status"], "denied")
        self.write.assert_called_once()

    def test_signed_audit_export_contains_metadata_without_selected_data(self):
        import base64
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from entigram.broker import EntigramBroker
        self.assertTrue(self.runtime.execute("audited", 'ops.read_rows()\nemit("selected-private-data")')["ok"])
        manifest = Path(self.temp.name, ".etg", "entigram.yaml")
        manifest.parent.mkdir()
        manifest.write_text("workspace_schema_version: 1\nstate_ledger: state.db\n")
        broker = EntigramBroker(self.temp.name, ledger=self.ledger)
        bundle = broker.export_audit_bundle()
        metadata = bundle["payload"]["programmatic_executions"]
        self.assertEqual(metadata[0]["execution_id"], "audited")
        self.assertEqual(metadata[0]["receipts"][0]["status"], "success")
        self.assertNotIn("selected-private-data", json.dumps(bundle))
        from entigram.programmatic import canonical
        payload = canonical(bundle["payload"]).encode()
        signature = bundle["signature"]
        Ed25519PublicKey.from_public_bytes(base64.b64decode(signature["public_key"])).verify(
            base64.b64decode(signature["value"]), payload)


if __name__ == "__main__":
    unittest.main()
