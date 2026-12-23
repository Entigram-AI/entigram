import json
import sys
import ipaddress
import asyncio
import threading
from pathlib import Path
from typing import Optional

from entigram.mcp_service import EntigramMCPService
from entigram.usage import MCP_TOOL_DECLARATIONS


def create_mcp_server(target_dir: str = ".", host: Optional[str] = None, port: Optional[int] = None,
                      *, surface: str = "native", operation_executor=None):
    if surface not in {"native", "programmatic"}:
        raise ValueError("surface must be 'native' or 'programmatic'")
    if operation_executor is not None and surface != "programmatic":
        raise ValueError("A supplied operation executor requires the programmatic surface")
    try:
        from mcp.server import MCPServer
        from mcp.types import ToolAnnotations
    except ImportError as exc:
        raise RuntimeError(
            "The MCP SDK is required for `etg serve`. "
            "Install project dependencies, including `mcp`, and retry."
        ) from exc

    # Host and port are transport settings in MCP SDK v2.  They are retained in
    # this factory's signature for callers of previous releases and applied by
    # run_mcp_server below.
    del host, port
    mcp = MCPServer(
        "entigram",
        title="Entigram workspace governance",
        description="Schema-first semantic governance for local agent workspaces.",
        instructions=(
            "Start with etg_get_workspace_context or etg_get_capabilities. "
            "Use write tools only after reviewing the local schema and impact."
        ),
    )
    service = EntigramMCPService(target_dir)

    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        )
    )
    def etg_get_schemas() -> str:
        """Return local LDS schemas and parsed entity boundaries."""
        try:
            return service.get_schemas()
        except Exception as exc:
            return _tool_error("SCHEMA_DISCOVERY_FAILED", f"Failed to read schemas - {exc}")

    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        )
    )
    def etg_get_impact(file_path: str) -> str:
        """Read the localized context and change-impact graph for a workspace file; does not write workspace state."""
        try:
            return service.get_impact(file_path)
        except Exception as exc:
            return _tool_error("IMPACT_ANALYSIS_FAILED", f"Failed to analyze impact - {exc}")

    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        )
    )
    def etg_get_workspace_context() -> str:
        """Read workspace lifecycle, manifest, schema, delivery, security, and instruction context."""
        try:
            return service.get_workspace_context()
        except Exception as exc:
            return _tool_error("WORKSPACE_CONTEXT_DISCOVERY_FAILED", f"Failed to read workspace context - {exc}")

    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        )
    )
    def etg_get_capabilities() -> str:
        """Read the authoritative Entigram MCP capability catalog and safety boundaries."""
        try:
            return service.get_capabilities()
        except Exception as exc:
            return _tool_error("CAPABILITY_DISCOVERY_FAILED", f"Failed to read capability catalog - {exc}")

    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        )
    )
    def etg_get_assessment_capabilities() -> str:
        """Return non-executable assessment metadata and current capability advisories."""
        try:
            return service.get_assessment_capabilities()
        except Exception as exc:
            return _tool_error(
                "ASSESSMENT_CAPABILITY_DISCOVERY_FAILED",
                f"Failed to inspect assessment capabilities - {exc}",
            )

    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        )
    )
    def etg_assess(payload: str) -> str:
        """Request an assessment; installed executable adapters are disabled by default."""
        try:
            return service.assess(payload)
        except Exception as exc:
            return _tool_error("ASSESSMENT_FAILED", f"Assessment failed - {exc}")

    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        )
    )
    def etg_propose_alignment(payload: str) -> str:
        """Validate and record a proposed semantic alignment."""
        try:
            return service.propose_alignment(payload)
        except Exception as exc:
            return _tool_error("INVALID_SCHEMA_ALIGNMENT", f"Invalid Schema Alignment - {exc}")

    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        )
    )
    def etg_log_conflict(payload: str) -> str:
        """Validate and log a deterministic conflict for human review."""
        try:
            return service.log_conflict(payload)
        except Exception as exc:
            return _tool_error("INVALID_CONFLICT", f"Invalid Conflict - {exc}")

    registered_tools = {
        "etg_get_schemas",
        "etg_get_impact",
        "etg_get_workspace_context",
        "etg_get_capabilities",
        "etg_get_assessment_capabilities",
        "etg_assess",
        "etg_propose_alignment",
        "etg_log_conflict",
    }
    declared_tools = {tool["name"] for tool in MCP_TOOL_DECLARATIONS}
    if registered_tools != declared_tools:
        raise RuntimeError("MCP usage declarations do not match registered tools")

    if surface == "native":
        return mcp
    functions = {name: value for name, value in locals().copy().items() if name in registered_tools}
    return _programmatic_server(mcp, functions, target_dir, operation_executor)


def _programmatic_server(native, functions, target_dir, supplied_executor=None):
    from mcp.server import MCPServer
    from mcp.types import ToolAnnotations
    from entigram.programmatic import Operation, OperationResult, ProgrammaticExecutor
    from entigram.governance.hydrated_mediator import HydratedPolicyMediator
    from entigram.mcp_service import internal_program_operation
    from entigram.usage import payload_character_count, record_workspace_usage
    from entigram.workspace_lifecycle import is_workspace_paused, paused_error

    server = MCPServer("entigram", title="Entigram governed programmatic operations",
        instructions="Discover operation contracts with etg_search_operations, then use etg_execute_program. "
        "Programs use ops.NAME(named=value), for/if, JSON values and emit(value); no imports or arbitrary Python. "
        "Use json(value) to encode native string-payload arguments. Every operation is independently admitted. "
        "Inspect the workspace using etg_get_workspace_context before Core writes. "
        "Use claim(step, value) after each observed write, numbering operations from 1. "
        "Only safety.completion=verified supports those claims. emit values are unverified. "
        "Execution IDs recover exact historical receipts; uncertainty never grants a retry.")
    root = Path(target_dir).expanduser().resolve()
    runtime = supplied_executor
    init_lock = asyncio.Lock()

    async def executor():
        nonlocal runtime
        async with init_lock:
            if runtime is None:
                from entigram.broker import EntigramBroker
                from entigram.governance.warden import Warden
                from entigram.governance.outcomes import workspace_outcome
                broker = EntigramBroker(str(root))
                tools = await native.list_tools()
                operations = []
                for tool in tools:
                    read_only = tool.annotations.read_only_hint is True
                    def authorize(arguments, read_only=read_only):
                        if is_workspace_paused(root):
                            return {"ok": False}
                        return {"ok": read_only or Warden(str(root)).verify_integrity(emit_human=False)}
                    def invoke(arguments, name=tool.name):
                        with internal_program_operation(broker):
                            data = json.loads(functions[name](**arguments))
                        return OperationResult("success" if data.get("ok") is True else "error", data)
                    outcome = None if read_only else workspace_outcome(tool.name, broker.ledger)
                    operations.append(Operation(tool.name, tool.description or "", tool.input_schema,
                                                invoke, authorize, read_only=read_only, outcome=outcome,
                                                transaction=None if read_only else broker.ledger.workspace_transaction))
                mediator = HydratedPolicyMediator([], [op.contract() for op in operations])
                fingerprint = Warden(str(root)).generate_fingerprint()
                runtime = ProgrammaticExecutor(operations, mediator, broker.ledger,
                    require_staging=True,
                    scope_id=json.dumps({"workspace": str(root), "contract": fingerprint}, sort_keys=True),
                    scope_is_live=lambda: not is_workspace_paused(root)
                        and Warden(str(root)).generate_fingerprint() == fingerprint)
            return runtime

    def wire_usage(name, arguments, response):
        record_workspace_usage(root, operation=name, surface="mcp",
                               lifecycle_state="paused" if is_workspace_paused(root) else "active",
                               input_characters=payload_character_count(arguments),
                               output_characters=payload_character_count(response))
        return response

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
    async def etg_search_operations(query: str = "", detail: str = "summary", limit: int = 5, offset: int = 0) -> str:
        """Find registered operations on demand; request full detail only for selected schemas. Discovery is not authority."""
        arguments = {"query": query, "detail": detail, "limit": limit, "offset": offset}
        if is_workspace_paused(root):
            return wire_usage("etg_search_operations", arguments, json.dumps(paused_error(), sort_keys=True))
        try:
            data = (await executor()).discover(query, detail=detail, limit=limit, offset=offset)
            response = json.dumps(data, sort_keys=True)
        except Exception as exc:
            response = _tool_error(getattr(exc, "code", "DISCOVERY_UNAVAILABLE"), "Operation discovery could not be confirmed")
        return wire_usage("etg_search_operations", arguments, response)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False))
    async def etg_execute_program(execution_id: str, program: str) -> str:
        """Run bounded code over ops.NAME(named=value), for/if and JSON values; emit only selected results.

        No imports, filesystem, network, arbitrary functions or eval. Use json(value) for string-payload operations.
        Use claim(step, value) for observed outcomes. emit() is unverified, even when ok is true.
        Every operation needs fresh admission and a durable receipt. Exact IDs recover historical results;
        unknown attempts are never retried. Registered host callbacks retain credentials and I/O deadlines.
        """
        arguments = {"execution_id": execution_id, "program": program}
        if is_workspace_paused(root):
            return wire_usage("etg_execute_program", arguments, json.dumps(paused_error(), sort_keys=True))
        cancel = threading.Event()
        try:
            engine = await executor()
            data = await asyncio.to_thread(engine.execute, execution_id, program, cancel=cancel)
            if isinstance(data.get("error"), str):
                code = data["error"]
                data["error"] = {"code": code, "message": "Program execution was not confirmed",
                                 "details": code}
            response = json.dumps(data, sort_keys=True)
        except asyncio.CancelledError:
            cancel.set()
            raise
        except Exception:
            response = _tool_error("PROGRAM_EXECUTION_UNAVAILABLE", "Execution could not be confirmed; inspect receipts before retrying")
        return wire_usage("etg_execute_program", arguments, response)

    return server


def _tool_error(code: str, detail: str) -> str:
    return json.dumps(
        {
            "ok": False,
            "error": {
                "code": code,
                "message": f"Error: {detail}",
                "details": detail,
            },
        },
        sort_keys=True,
    )


def run_mcp_server(
    target_dir: str = ".",
    *,
    transport: str = "stdio",
    host: str = "127.0.0.1",
    port: int = 8080,
    streamable_http_path: str = "/mcp",
    allow_remote_streamable_http: bool = False,
    surface: str = "native",
):
    if transport not in {"stdio", "sse", "streamable-http"}:
        raise ValueError("transport must be 'stdio', 'sse', or 'streamable-http'")
    if not streamable_http_path.startswith("/"):
        raise ValueError("streamable_http_path must start with '/'")

    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host.lower() == "localhost"

    if transport == "sse":
        if not loopback:
            raise ValueError(
                "SSE transport is restricted to loopback; use streamable-http behind an authenticated gateway instead"
            )
    elif transport == "streamable-http" and not loopback and not allow_remote_streamable_http:
        raise ValueError(
            "Non-loopback streamable-http requires explicit acknowledgement. "
            "Deploy only behind an authenticated reverse proxy or agent gateway, then pass "
            "allow_remote_streamable_http=True. See docs/gemini-agent-registry.md."
        )

    try:
        server = create_mcp_server(target_dir, surface=surface)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc

    if transport == "sse":
        server.run(transport=transport, host=host, port=port)
    elif transport == "streamable-http":
        # Stateless HTTP avoids persisting protocol sessions in a horizontally
        # scaled deployment. Authentication belongs at the gateway or proxy;
        # this process deliberately does not accept unauthenticated exposure by
        # default (see the non-loopback acknowledgement above).
        server.run(
            transport=transport,
            host=host,
            port=port,
            streamable_http_path=streamable_http_path,
            stateless_http=True,
            json_response=True,
        )
    else:
        server.run(transport=transport)
