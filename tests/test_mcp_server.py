import asyncio
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from entigram.mcp_server import create_mcp_server, run_mcp_server
from entigram.usage import MCP_TOOL_DECLARATIONS


SCHEMA = """
ENTITY: User {
  id UUID PK
  name String
}
"""


class TestMCPServerContract(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        # Exercise MCP contracts against real workspace files and ledgers;
        # installing editor lifecycle adapters belongs to the injector suites.
        metadata = Path(self.test_dir, ".etg")
        metadata.mkdir()
        (metadata / "entigram.yaml").write_text(json.dumps({
            "workspace_schema_version": 1, "schema_paths": ["schema.lds"],
            "state_ledger": ".etg/state.db", "packages": {"Entigram Schemas": "0.0.1"},
        }))
        Path(self.test_dir, "schema.lds").write_text(SCHEMA)
        self.server = create_mcp_server(self.test_dir)

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def test_every_declared_tool_has_a_complete_contract(self):
        tools = {
            tool.name: tool
            for tool in asyncio.run(self.server.list_tools())
        }
        declarations = {tool["name"]: tool for tool in MCP_TOOL_DECLARATIONS}

        self.assertEqual(set(tools), set(declarations))
        for name, declaration in declarations.items():
            tool = tools[name]
            self.assertEqual(tool.input_schema["type"], "object")
            self.assertEqual(
                tool.annotations.model_dump(by_alias=True, exclude={"title"}),
                declaration["annotations"],
            )

    def test_every_declared_tool_dispatches_through_the_mcp_server(self):
        requests = {
            "etg_get_schemas": {},
            "etg_get_impact": {"file_path": "schema.lds"},
            "etg_get_workspace_context": {},
            "etg_get_capabilities": {},
            "etg_get_assessment_capabilities": {},
            "etg_assess": {
                "payload": json.dumps(
                    {
                        "adapter": "unavailable",
                        "subject_type": "sha256",
                        "subject": "abc123",
                    }
                )
            },
            "etg_propose_alignment": {
                "payload": json.dumps(
                    {
                        "source_domain": "CRM",
                        "target_domain": "CRM",
                        "source_concept": "User.name",
                        "target_concept": "User.name",
                        "rationale": "The canonical local user name.",
                    }
                )
            },
            "etg_log_conflict": {
                "payload": json.dumps(
                    {
                        "conflict_id": "UserName_001",
                        "entity_type": "User",
                        "agent_id": "Codex",
                        "proposed_states": {"Codex": {"name": "Ada"}},
                    }
                )
            },
        }

        for name, arguments in requests.items():
            with self.subTest(tool=name):
                result = asyncio.run(self.server.call_tool(name, arguments))
                self.assertFalse(result.is_error)
                self.assertEqual(len(result.content), 1)
                payload = json.loads(result.content[0].text)
                self.assertIn("ok", payload)

    def test_streamable_http_requires_explicit_remote_acknowledgement(self):
        with self.assertRaisesRegex(ValueError, "explicit acknowledgement"):
            run_mcp_server(
                self.test_dir,
                transport="streamable-http",
                host="0.0.0.0",
            )

    def test_programmatic_surface_discovers_exact_native_contract_and_filters_results(self):
        async def scenario():
            server = create_mcp_server(self.test_dir, surface="programmatic")
            self.assertEqual({tool.name for tool in await server.list_tools()}, {"etg_search_operations", "etg_execute_program"})
            search = await server.call_tool("etg_search_operations", {"query": "etg_get_schemas", "detail": "full", "limit": 1})
            discovery = json.loads(search.content[0].text)
            self.assertTrue(discovery["ok"], discovery)
            native = {tool.name: tool for tool in await self.server.list_tools()}
            self.assertEqual(discovery["operations"][0]["parameters"], native["etg_get_schemas"].input_schema)
            run = await server.call_tool("etg_execute_program", {"execution_id": "schema-count", "program": 'data = ops.etg_get_schemas()\nemit(len(data["schemas"]))'})
            report = json.loads(run.content[0].text)
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["results"], [1])
            self.assertEqual(report["receipts"][0]["status"], "success")
            self.assertNotIn("raw", report["results"])
            replay = await server.call_tool("etg_execute_program", {"execution_id": "schema-count", "program": 'data = ops.etg_get_schemas()\nemit(len(data["schemas"]))'})
            self.assertTrue(json.loads(replay.content[0].text)["replayed"])
        asyncio.run(scenario())

    def test_programmatic_operations_keep_closed_world_write_checks(self):
        from entigram.governance.warden import Warden
        from entigram.sqlite_ledger.manager import LedgerManager
        Warden(self.test_dir).lock_fingerprint()
        payload = {"source_domain": "CRM", "target_domain": "CRM", "source_concept": "User.name",
                   "target_concept": "User.name", "rationale": "A local schema identity"}
        async def scenario():
            server = create_mcp_server(self.test_dir, surface="programmatic")
            write = 'result = ops.etg_propose_alignment(payload=json(' + repr(payload) + '))'
            skipped = await server.call_tool("etg_execute_program", {"execution_id": "skip", "program": write})
            denial = json.loads(skipped.content[0].text)
            self.assertFalse(denial["ok"])
            self.assertTrue(denial["receipts"][0]["inspection_required"])
            source = 'ops.etg_get_workspace_context()\n' + write + '\nclaim(2,result["status"])'
            run = await server.call_tool("etg_execute_program", {"execution_id": "propose", "program": source})
            report = json.loads(run.content[0].text)
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["safety"]["completion"], "verified")
            self.assertEqual(report["receipts"][1]["observation"]["observer"], "core.ledger")
            conflict = {"conflict_id": "UserName_001", "entity_type": "User", "agent_id": "Codex",
                        "proposed_states": {"Codex": {"name": "Ada"}}}
            source = 'ops.etg_log_conflict(payload=json(' + repr(conflict) + '))\nclaim(1,"logged")'
            logged = await server.call_tool("etg_execute_program", {"execution_id": "log", "program": source})
            self.assertEqual(json.loads(logged.content[0].text)["safety"]["completion"], "verified")
            with patch.object(LedgerManager, "get_pending_conflicts", return_value=[]):
                lost = await server.call_tool("etg_execute_program", {
                    "execution_id": "no-readback", "program": source.replace("_001", "_002")})
            self.assertEqual(json.loads(lost.content[0].text)["safety"]["completion"], "contradicted")
            invalid = dict(payload, source_concept="Invented.name")
            failed = await server.call_tool("etg_execute_program", {"execution_id": "invalid", "program": 'ops.etg_propose_alignment(payload=json(' + repr(invalid) + '))\nemit("must not run")'})
            report = json.loads(failed.content[0].text)
            self.assertFalse(report["ok"])
            self.assertEqual(report["results"], [])
            ledger = LedgerManager(str(Path(self.test_dir, ".etg", "state.db")))
            try:
                self.assertEqual(len(ledger.get_alignments(trusted_only=False)), 1)
            finally:
                ledger.close()
        asyncio.run(scenario())

    def test_programmatic_usage_counts_wire_not_internal_payloads(self):
        async def scenario():
            with patch("entigram.usage.record_workspace_usage") as wire, patch("entigram.mcp_service.record_workspace_usage") as inner:
                server = create_mcp_server(self.test_dir, surface="programmatic")
                result = await server.call_tool("etg_execute_program", {"execution_id": "wire", "program": 'data = ops.etg_get_schemas()\nemit(1)'})
                self.assertTrue(json.loads(result.content[0].text)["ok"])
                inner.assert_not_called()
                wire.assert_called_once()
                self.assertEqual(wire.call_args.kwargs["operation"], "etg_execute_program")
                self.assertEqual(wire.call_args.kwargs["surface"], "mcp")
        asyncio.run(scenario())

    def test_programmatic_replay_is_denied_after_workspace_contract_changes(self):
        async def scenario():
            server = create_mcp_server(self.test_dir, surface="programmatic")
            args = {"execution_id": "contract-scope", "program": "emit(ops.etg_get_schemas())"}
            first = await server.call_tool("etg_execute_program", args)
            self.assertTrue(json.loads(first.content[0].text)["ok"])
            schema = Path(self.test_dir, "schema.lds")
            schema.write_text(schema.read_text() + "\nENTITY: Changed {\n  id String PK\n}\n")
            replay = await server.call_tool("etg_execute_program", args)
            report = json.loads(replay.content[0].text)
            self.assertEqual(report["error"]["code"], "AUTHORIZATION_SCOPE_INACTIVE")
            self.assertEqual(report["results"], [])
        asyncio.run(scenario())

    def test_programmatic_errors_are_machine_readable(self):
        async def scenario():
            server = create_mcp_server(self.test_dir, surface="programmatic")
            result = await server.call_tool("etg_search_operations", {"limit": 999})
            error = json.loads(result.content[0].text)
            self.assertFalse(error["ok"])
            self.assertEqual(error["error"]["code"], "INVALID_DISCOVERY_REQUEST")
            result = await server.call_tool("etg_execute_program", {"execution_id": "bad-code", "program": "import os"})
            error = json.loads(result.content[0].text)
            self.assertEqual(error["error"]["code"], "UNSUPPORTED_PROGRAM_SYNTAX")
        asyncio.run(scenario())

    def test_programmatic_pause_keeps_native_denial_and_usage_state(self):
        async def scenario():
            with patch("entigram.workspace_lifecycle.is_workspace_paused", return_value=True), \
                    patch("entigram.usage.record_workspace_usage") as usage:
                server = create_mcp_server(self.test_dir, surface="programmatic")
                for name, arguments in (("etg_search_operations", {}),
                                         ("etg_execute_program", {"execution_id": "paused", "program": "emit(1)"})):
                    result = await server.call_tool(name, arguments)
                    self.assertEqual(json.loads(result.content[0].text)["error"]["code"], "WORKSPACE_PAUSED")
                self.assertEqual(usage.call_count, 2)
                self.assertTrue(all(call.kwargs["lifecycle_state"] == "paused" for call in usage.call_args_list))
        asyncio.run(scenario())

    def test_streamable_http_uses_stateless_mcp_endpoint(self):
        class FakeServer:
            def __init__(self):
                self.kwargs = None

            def run(self, **kwargs):
                self.kwargs = kwargs

        fake = FakeServer()
        with patch("entigram.mcp_server.create_mcp_server", return_value=fake):
            run_mcp_server(
                self.test_dir,
                transport="streamable-http",
                host="0.0.0.0",
                port=8443,
                streamable_http_path="/governance/mcp",
                allow_remote_streamable_http=True,
            )

        self.assertEqual(
            fake.kwargs,
            {
                "transport": "streamable-http",
                "host": "0.0.0.0",
                "port": 8443,
                "streamable_http_path": "/governance/mcp",
                "stateless_http": True,
                "json_response": True,
            },
        )
