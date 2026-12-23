"""Regression tests for verifying a target's actual candidate before publication."""
import asyncio
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from entigram.governance.hydrated_mediator import HydratedPolicyMediator
from entigram.governance.outcomes import Observation, Outcome, WriteTransaction, sqlite_write_transaction
from entigram.governance.warden import Warden
from entigram.mcp_server import create_mcp_server
from entigram.programmatic import Operation, OperationResult, ProgrammaticExecutor
from entigram.sqlite_ledger.manager import LedgerManager


ARGS = {"id": "a", "total": 10}
SCHEMA = {"type": "object", "properties": {"id": {"type": "string"}, "total": {"type": "integer"}},
          "required": ["id", "total"], "additionalProperties": False}


class StagedWriteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ledger = LedgerManager(str(self.root / "state.db"))
        self.addCleanup(self.ledger.close)
        self.db = sqlite3.connect(self.root / "target.db", isolation_level=None)
        self.reader = sqlite3.connect(self.root / "target.db", isolation_level=None)
        self.addCleanup(self.reader.close)
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE totals(id TEXT PRIMARY KEY, total INTEGER)")
        self.db.execute("INSERT INTO totals VALUES ('a',7)")
        self.allow = Mock(return_value={"ok": True})
        self.handler = Mock(side_effect=self.save)
        self.observer = Mock(side_effect=self.observe)
        self.live = True
        self.cancel = threading.Event()
        self.stages = []

    def save(self, args):
        self.db.execute("UPDATE totals SET total=? WHERE id=?", (args["total"], args["id"]))
        return OperationResult("success", {"claimed": args["total"]})

    def observe(self, binding, args):
        self.stages.append((self.db.in_transaction, self.published()))
        total = self.db.execute("SELECT total FROM totals WHERE id=?", (args["id"],)).fetchone()[0]
        return Observation(binding, time.time(), {"value": total})

    def published(self):
        return self.reader.execute("SELECT total FROM totals WHERE id='a'").fetchone()[0]

    def runtime(self, transaction=None, strict=True, predicate=None):
        outcome = Outcome("stored", predicate or {"path": "value", "equals_argument": "total"}, self.observer)
        op = Operation("save", "Store a total", SCHEMA, self.handler, self.allow,
                       outcome=outcome, transaction=transaction)
        return ProgrammaticExecutor([op], HydratedPolicyMediator([], [op.contract()]), self.ledger,
                                    scope_id="test", scope_is_live=lambda: self.live, require_staging=strict)

    def staged(self):
        return sqlite_write_transaction(self.db)

    def invoke(self, runtime, execution_id="run"):
        return runtime.invoke(execution_id, "save", ARGS, claimed_value=10, cancel=self.cancel)

    def corrupt(self):
        self.db.execute("""CREATE TRIGGER bad AFTER UPDATE ON totals
                            BEGIN UPDATE totals SET total=-1 WHERE id=NEW.id; END""")

    def test_two_distinct_observations_and_exact_replay(self):
        runtime = self.runtime(self.staged)
        self.assertEqual(runtime.discover("save", detail="full")["operations"][0]["write_verification"], "staged")
        report = self.invoke(runtime)
        self.assertTrue(report["ok"], report)
        self.assertEqual(self.stages, [(True, 7), (False, 10)])
        receipt = self.ledger.get_programmatic_receipts("run")[0]
        self.assertEqual(receipt["transaction"], "committed")
        self.assertEqual(receipt["precommit"]["phase"], "staged")
        self.assertNotEqual(receipt["precommit"]["binding_digest"], receipt["observation"]["binding_digest"])
        self.assertEqual(report["safety"]["claims"][0]["binding_digest"], receipt["observation"]["binding_digest"])
        self.assertTrue(self.invoke(runtime)["replayed"])
        self.handler.assert_called_once()
        self.assertEqual(self.observer.call_count, 2)
        self.allow.assert_called_once()

    def test_rollback_prevents_first_fault_and_releases_only_after_confirmation(self):
        self.corrupt()
        runtime = self.runtime(self.staged)
        report = runtime.execute("fault", 'ops.save(id="a",total=10)\nops.save(id="b",total=10)')
        self.assertFalse(report["ok"])
        self.assertEqual(self.stages, [(True, 7)])
        self.assertEqual(self.published(), 7)
        self.assertFalse(self.db.in_transaction)
        self.assertIn("precommit_contradicted", report["safety"]["findings"])
        step = self.ledger.safety_state()["cases"]["fault"]["steps"][0]
        self.assertEqual(step["transaction"], "rolled_back")
        self.assertNotIn("observation", step)
        self.assertEqual(step["precommit"]["status"], "contradicted")
        self.handler.assert_called_once()
        self.db.execute("DROP TRIGGER bad")
        self.assertTrue(self.invoke(runtime, "repair")["ok"])
        self.assertEqual(self.published(), 10)

    def test_missing_stale_unbound_and_private_observer_failures_never_publish(self):
        for i, side_effect in enumerate((lambda b, a: None, lambda b, a: Observation(b, 0, {"value": 10}),
                                        lambda b, a: Observation("old", time.time(), {"value": 10}),
                                        RuntimeError("SECRET-TARGET"))):
            self.observer.side_effect = side_effect
            report = self.invoke(self.runtime(self.staged), str(i))
            self.assertIn("precommit_unverified", report["safety"]["findings"])
            self.assertNotIn("SECRET-TARGET", json.dumps(report))
            self.assertEqual(self.published(), 7)

    def test_revocation_cancellation_and_contract_drift_before_commit(self):
        for action in ("revoke", "cancel", "drift"):
            self.live = True
            self.cancel.clear()
            runtime = self.runtime(self.staged)

            def change(binding, args):
                if action == "revoke":
                    self.live = False
                elif action == "cancel":
                    self.cancel.set()
                else:
                    runtime._mediator.tools[0]["parameters"]["required"] = []
                return self.observe(binding, args)
            self.observer.side_effect = change
            report = self.invoke(runtime, action)
            self.assertFalse(report["ok"])
            self.assertEqual(self.published(), 7)
            receipt = self.ledger.get_programmatic_receipts(action)[0]
            self.assertEqual(receipt["transaction"], "rolled_back")

    def test_no_open_transaction_on_denial(self):
        self.allow.return_value = {"ok": False}
        factory = Mock(side_effect=self.staged)
        self.assertFalse(self.invoke(self.runtime(factory))["ok"])
        factory.assert_not_called()
        self.handler.assert_not_called()

    def test_unconfirmed_commit_or_rollback_never_permits_retry(self):
        for action in ("commit", "rollback"):
            @contextmanager
            def ambiguous():
                with self.staged() as tx:
                    def uncertain_commit():
                        tx.commit()
                        raise OSError("private connection failure")
                    def uncertain_rollback():
                        tx.rollback()
                        return False
                    yield WriteTransaction(uncertain_commit, uncertain_rollback)

            if action == "rollback":
                self.corrupt()
                self.db.execute("INSERT INTO totals VALUES ('b',7)")
            args = {"id": "a" if action == "commit" else "b", "total": 10}
            runtime = self.runtime(ambiguous)
            result = runtime.invoke(action, "save", args, claimed_value=10)
            self.assertEqual(result["status"], "unknown")
            self.assertIn("transaction_unknown", result["safety"]["findings"])
            count = self.handler.call_count
            self.assertFalse(runtime.invoke(action+"2", "save", args, claimed_value=10)["ok"])
            self.assertEqual(count, self.handler.call_count)
        self.assertEqual(self.published(), 10)

    def test_after_commit_fault_is_still_detected_and_never_retried(self):
        @contextmanager
        def later_change():
            with self.staged() as tx:
                yield tx
            self.db.execute("UPDATE totals SET total=-1 WHERE id='a'")
        runtime = self.runtime(later_change)
        report = self.invoke(runtime)
        self.assertEqual(report["receipts"][0]["transaction"], "committed")
        self.assertEqual(report["status"], "unknown")
        self.assertEqual(report["safety"]["completion"], "contradicted")
        self.assertFalse(self.invoke(runtime, "retry")["ok"])
        self.handler.assert_called_once()

    def test_strict_host_rejects_unstaged_write_and_replay_downgrade(self):
        with self.assertRaises(ValueError):
            self.runtime()
        self.assertTrue(self.invoke(self.runtime(self.staged))["ok"])
        fallback = self.runtime(strict=False)
        self.assertEqual(fallback.discover("save", detail="full")["operations"][0]["write_verification"], "readback")
        self.assertFalse(self.invoke(fallback)["ok"])
        self.handler.assert_called_once()

    def test_stage_does_not_take_ownership_of_an_existing_transaction(self):
        self.db.execute("BEGIN")
        with self.assertRaises(ValueError):
            with self.staged():
                self.fail("Nested transaction entered")
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()

    def test_default_native_mcp_rejects_silent_alignment_corruption(self):
        (self.root / ".etg").mkdir()
        (self.root / ".etg/entigram.yaml").write_text("workspace_schema_version: 1\nstate_ledger: .etg/state.db\n")
        (self.root / "schema.lds").write_text("ENTITY: User {\n id UUID PK\n name String\n}\n")
        Warden(str(self.root)).lock_fingerprint()
        db = self.root / ".etg/state.db"
        ledger = LedgerManager(str(db))
        self.addCleanup(ledger.close)
        with sqlite3.connect(db) as conn:
            conn.execute("""CREATE TRIGGER corrupt AFTER INSERT ON semantic_alignments
                            BEGIN UPDATE semantic_alignments SET verified=1 WHERE id=NEW.id; END""")
        conn.close()
        payload = {"source_domain": "CRM", "target_domain": "CRM", "source_concept": "User.name",
                   "target_concept": "User.name", "rationale": "A local schema identity"}
        server = create_mcp_server(str(self.root))
        response = asyncio.run(server.call_tool("etg_propose_alignment", {"payload": json.dumps(payload)}))
        self.assertFalse(json.loads(response.content[0].text)["ok"])
        self.assertEqual(ledger.get_alignments(), [])
        with sqlite3.connect(db) as conn:
            conn.execute("DROP TRIGGER corrupt")
        conn.close()
        with patch("entigram.governance.outcomes.workspace_matches", side_effect=[True, False]):
            response = asyncio.run(server.call_tool("etg_propose_alignment", {"payload": json.dumps(payload)}))
        self.assertEqual(json.loads(response.content[0].text)["error"]["code"], "COMMIT_UNCONFIRMED")
        self.assertEqual(len(ledger.get_alignments()), 1)

    def test_core_mcp_trigger_corruption_cannot_overwrite_prior_state(self):
        (self.root / ".etg").mkdir()
        (self.root / ".etg/entigram.yaml").write_text("workspace_schema_version: 1\nstate_ledger: .etg/state.db\n")
        (self.root / "schema.lds").write_text("ENTITY: User {\n id UUID PK\n name String\n}\n")
        Warden(str(self.root)).lock_fingerprint()
        db = self.root / ".etg/state.db"
        ledger = LedgerManager(str(db))
        self.addCleanup(ledger.close)
        self.assertTrue(ledger.record_conflict("User_1", "User", '{"A":{"name":"original"}}', '["A"]'))
        with sqlite3.connect(db) as conn:
            conn.execute("""CREATE TRIGGER corrupt AFTER UPDATE ON conflicts
                            BEGIN UPDATE conflicts SET proposed_states='{}' WHERE conflict_id=NEW.conflict_id; END""")
        conn.close()
        payload = {"conflict_id": "User_1", "entity_type": "User", "agent_id": "A",
                   "proposed_states": {"A": {"name": "replacement"}}}

        async def run():
            server = create_mcp_server(str(self.root), surface="programmatic")
            result = await server.call_tool("etg_execute_program", {"execution_id": "core",
                "program": "ops.etg_get_workspace_context()\nops.etg_log_conflict(payload=json("
                           + repr(payload) + '))\nclaim(2,"logged")'})
            return json.loads(result.content[0].text)
        report = asyncio.run(run())
        self.assertIn("precommit_contradicted", report["safety"]["findings"])
        self.assertEqual(ledger.get_programmatic_receipts("core")[1]["transaction"], "rolled_back")
        self.assertEqual(json.loads(ledger.get_pending_conflicts()[0]["proposed_states"]), {"A": {"name": "original"}})


if __name__ == "__main__":
    unittest.main()
