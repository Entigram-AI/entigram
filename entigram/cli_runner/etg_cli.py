import sys
import argparse
import hashlib
import os
import json
import importlib.util
import getpass
import re
import sqlite3
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from datetime import datetime
from entigram.schema_compiler import compile_schema_file
from entigram.package_builder import PackageBuilder
from entigram.cli_runner.runner import launch_agent
from entigram.utils import find_project_root


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as artifact:
        for chunk in iter(lambda: artifact.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _agent_task_hook_notice(workspace: Path, runtime: str, payload: dict) -> str:
    """Surface local inbox presence on agent startup without treating it as authority."""
    from entigram.sqlite_ledger.manager import LedgerManager

    ledger_path = workspace / ".etg" / "state.db"
    if not ledger_path.is_file():
        return ""
    session_id = (
        os.environ.get("ENTIGRAM_AGENT_SESSION_ID")
        or (os.environ.get("CODEX_THREAD_ID") if runtime == "codex" else None)
        or str(payload.get("session_id") or payload.get("sessionId") or "")
    )
    agent_id = os.environ.get("ETG_AGENT_ID") or runtime
    workspace_id = os.environ.get("ETG_WORKSPACE_ID") or workspace.name
    if not all(re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", value) for value in (session_id, agent_id, workspace_id)):
        return ""
    ledger = None
    try:
        ledger = LedgerManager(str(ledger_path))
        if not ledger.get_agent(agent_id):
            return ""
        registered = ledger.register_agent_session(session_id, agent_id, workspace_id)
        if not registered["ok"]:
            return ""
        inbox = ledger.get_agent_inbox(session_id, limit=10)
        count = len(inbox.get("tasks", []))
        if not count:
            return ""
        return (
            f"Entigram has {count} task handoff(s) offered to this workspace session. "
            f"Inspect with `etg broker task-inbox --session {session_id}` before claiming work. "
            "This notice grants no new authority."
        )
    except (OSError, ValueError, sqlite3.Error):
        return ""
    finally:
        if ledger is not None:
            ledger.close()


def _confined_workspace_path(
    workspace: Path,
    value: str,
    *,
    must_exist: bool = False,
) -> Path:
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = workspace / candidate
    candidate = candidate.resolve()
    if candidate != workspace and workspace not in candidate.parents:
        raise ValueError("path must stay within the target workspace")
    if must_exist and not candidate.is_file():
        raise ValueError("path must identify a readable workspace file")
    return candidate


def get_package_version() -> str:
    """Return the Entigram package version for CLI display and hydration."""
    project_file = Path(__file__).resolve().parents[2] / "pyproject.toml"
    if project_file.exists():
        match = re.search(r'(?m)^version = "([^"]+)"$', project_file.read_text())
        if match:
            return match.group(1)

    try:
        from importlib.metadata import version
        return version("entigram-ai")
    except Exception:
        return "unknown"


def _load_yaml_module():
    try:
        import yaml as yaml_module
        return yaml_module
    except ModuleNotFoundError as exc:
        if exc.name != "yaml":
            raise
        raise RuntimeError(
            "PyYAML is required for workspace manifest commands. "
            "Install Entigram in this Python environment or run: "
            "python3 -m pip install pyyaml"
        ) from exc


def _halt_response(warden, fallback_code, fallback_message, **context):
    event = getattr(warden, "last_halt_event", None)
    if event is not None:
        return warden.halt_event_payload(ok=False)
    return {
        "ok": False,
        "halt_event": {
            "halt_code": fallback_code,
            "message": fallback_message,
            "expected_schema": {},
            "actual_payload": context,
            "suggested_fix": "Inspect the command input and retry with a schema-valid payload.",
            "details": context,
        },
    }


def _schema_payload_halt_event(halt_code, message, payload, error=None):
    details = {"error": str(error)} if error else {}
    return {
        "halt_code": halt_code,
        "message": message,
        "expected_schema": {
            "format": "Entigram LDS",
            "required_blocks": ["ENTITY"],
            "example": "ENTITY: Name\nATTRIBUTES:\n  - .id (UUID)\n  - name (String)",
        },
        "actual_payload": {"raw_payload": payload},
        "suggested_fix": (
            "Return only valid LDS ENTITY and RELATIONSHIP blocks. "
            "Do not include prose, markdown fences, or explanatory text."
        ),
        "details": details,
    }


def _model_repair_prompt(base_prompt, halt_event, retry_number, retry_limit):
    return (
        f"{base_prompt}\n\n"
        "The previous SCHEMA PAYLOAD failed Entigram Gate validation.\n"
        f"RETRY: {retry_number}/{retry_limit}\n"
        "HALT_EVENT:\n"
        f"{json.dumps(halt_event, indent=2, sort_keys=True)}\n\n"
        "Return a corrected SCHEMA PAYLOAD only:"
    )


def _parse_score_pairs(values):
    scores = {}
    for value in values or []:
        if "=" not in value:
            raise ValueError(f"Expected TASK_TYPE=SCORE, got: {value}")
        key, raw_score = value.split("=", 1)
        key = key.strip()
        if not key:
            raise ValueError(f"Missing task type in capability score: {value}")
        scores[key] = float(raw_score)
    return scores


def _split_classes(values):
    classes = []
    for value in values or []:
        for item in value.split(","):
            item = item.strip()
            if item:
                classes.append(item)
    return classes


def _parse_json_arg(value, *, default=None):
    if value is None:
        return default
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Expected valid JSON: {exc}") from exc
    return parsed


def _read_workspace_json(workspace: Path, path_value: str) -> dict:
    path = _confined_workspace_path(workspace, path_value, must_exist=True)
    try:
        payload = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path_value} must contain a JSON object: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"{path_value} must contain a JSON object")
    return payload


def _write_workspace_json(workspace: Path, path_value: str, payload: dict) -> Path:
    path = _confined_workspace_path(workspace, path_value)
    if path == workspace:
        raise ValueError("output path must identify a file inside the target workspace")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return path


def _personal_identity(workspace: Path, signer_id: str, key_path: str | None, key_name: str = "default"):
    """Load a person-owned key and refuse to place it inside the shared checkout."""
    from entigram.governance.trust import PersonalIdentity, default_identity_path

    resolved = Path(key_path).expanduser().resolve() if key_path else default_identity_path(signer_id, key_name).resolve()
    try:
        resolved.relative_to(workspace.resolve())
    except ValueError:
        return PersonalIdentity(signer_id, resolved)
    raise ValueError("personal identity keys must be stored outside the shared workspace")


def _agent_identity(
    workspace: Path,
    agent_id: str,
    runtime: str,
    key_path: str | None,
    key_name: str = "default",
):
    """Load a protected workload key without allowing it in the checkout."""
    from entigram.governance.trust import AgentIdentity, default_agent_identity_path

    resolved = (
        Path(key_path).expanduser().resolve()
        if key_path
        else default_agent_identity_path(agent_id, key_name).resolve()
    )
    try:
        resolved.relative_to(workspace.resolve())
    except ValueError:
        return AgentIdentity(agent_id, runtime, resolved)
    raise ValueError("agent identity keys must be stored outside the shared workspace")


def _agent_instructions_text():
    return """Entigram agent instructions

1. Start every repository session with:
   hydrate

   Fallback when the etg console script is unavailable:
   etg hydrate
   python3 -m entigram.cli_runner.etg_cli hydrate

2. Read the local governance contract before edits:
   .etg/agent_policy.md
   .etg/entigram.yaml
   schema.lds

3. Prepare the task before governed writes:
   etg task prepare --id <id> --description-file <file>

4. For a concise compliance check, run:
   etg agent start

5. Before source, schema, ontology, package, or release changes, run:
   etg broker preflight --file <path>
   etg broker impact --file <path>

6. Treat schema.lds as closed-world. Do not invent entities, attributes, or alignments.

7. Use Entigram MCP/CLI paths for governed writes. Do not directly mutate .etg/state.db or .etg/entigram_state.db.

8. Before handoff after changes, run:
   etg broker handoff
   etg broker status

   If this repository provides Make, make handoff may wrap the same CLI sequence.

9. Do not hand off unless broker status reports:
   Delivery status: current
"""


def _workspace_relative_path(target_dir, changed_file):
    target_path = Path(target_dir).expanduser().resolve()
    candidate = Path(changed_file).expanduser()
    if not candidate.is_absolute():
        candidate = target_path / candidate
    try:
        return candidate.resolve().relative_to(target_path).as_posix()
    except (OSError, ValueError):
        return str(changed_file).replace("\\", "/").lstrip("./")


def _build_agent_preflight(target_dir, changed_file, impact):
    from entigram.model_coverage import behavior_path, model_context, NEXT_ACTION
    rel_path = _workspace_relative_path(target_dir, changed_file)
    modeling_required = behavior_path(rel_path)
    governed_files = {
        "schema.lds",
        "schema.ttl",
        ".etg/agent_policy.md",
        ".etg/entigram.yaml",
    }
    ledger_files = {
        ".etg/state.db",
        ".etg/entigram_state.db",
    }
    implementation_prefixes = (
        "entigram/",
        "tests/",
        "scripts/",
        "packages/",
    )
    implementation_files = {
        "Makefile",
        "pyproject.toml",
        "setup.py",
        "requirements.txt",
    }

    warnings = []
    next_steps = [
        "Run hydrate if this session has not already been hydrated.",
        "Run broker impact --file before editing risky files.",
        "Run etg broker handoff and etg broker status before handoff after changes.",
    ]

    requires_warden_lock = False
    if rel_path in ledger_files:
        risk = "critical"
        warnings.append("Direct ledger edits are outside the governed write path.")
        next_steps.insert(0, "Use broker, warden, or package CLI APIs instead of writing the ledger file.")
    elif rel_path in governed_files or rel_path.endswith(".lds") or rel_path.endswith(".ttl"):
        risk = "high"
        requires_warden_lock = rel_path in {"schema.lds", "schema.ttl"}
        warnings.append("This file participates in the closed-world governance contract.")
        if requires_warden_lock:
            next_steps.insert(0, "After governed schema or ontology changes, run etg broker handoff.")
    elif rel_path.startswith(".etg/"):
        risk = "high"
        warnings.append("This .etg file may affect workspace governance state.")
    elif modeling_required or rel_path in implementation_files or rel_path.startswith(implementation_prefixes):
        risk = "medium"
    else:
        risk = "low"

    if modeling_required:
        next_steps.insert(0, NEXT_ACTION)
        if not impact.get("expectations"):
            warnings.append("No modeled expectation references this path. Missing coverage is not evidence of no impact.")

    if impact.get("expectations"):
        warnings.append("Modeled expectations reference this change path.")
    if impact.get("entities") or impact.get("relationships"):
        warnings.append("Schema entities or relationships may be affected.")

    return {
        "file": rel_path,
        "risk": risk,
        "modeling_required": modeling_required,
        "requires_impact": risk in {"medium", "high", "critical"} or bool(impact.get("expectations")),
        "requires_handoff": risk in {"medium", "high", "critical"},
        "requires_warden_lock": requires_warden_lock,
        "impact": impact,
        "warnings": warnings,
        "next_steps": next_steps,
    }


def _format_trust_score(score):
    if score.get("score") is None:
        return "Trust score: UNVERIFIED (" + score.get("status", "unmodeled") + "); integrity is not behavioral proof."
    return f"Trust score: {score.get('score', 0):.0%} (Grade {score.get('grade', '?')})"


def _format_agent_preflight(preflight):
    impact = preflight.get("impact", {})
    lines = [
        f"Preflight: {preflight['file']}",
        f"Risk: {preflight['risk']}",
        f"Requires impact: {'yes' if preflight['requires_impact'] else 'no'}",
        f"Requires handoff: {'yes' if preflight['requires_handoff'] else 'no'}",
        f"Requires warden lock: {'yes' if preflight['requires_warden_lock'] else 'no'}",
        "",
        "Impact:",
        f"  Expectations: {', '.join(impact.get('expectations') or ['none'])}",
        f"  Entities: {', '.join(impact.get('entities') or ['none'])}",
        f"  Relationships: {', '.join(impact.get('relationships') or ['none'])}",
    ]
    if preflight.get("warnings"):
        lines.extend(["", "Warnings:"])
        lines.extend(f"  - {warning}" for warning in preflight["warnings"])
    if preflight.get("next_steps"):
        lines.extend(["", "Next steps:"])
        lines.extend(f"  - {step}" for step in preflight["next_steps"])
    return "\n".join(lines)


def _resolve_workspace_dir(raw_dir=None):
    if raw_dir:
        return Path(raw_dir).expanduser().resolve()
    root = find_project_root(os.getcwd())
    return Path(root).resolve() if root else Path.cwd().resolve()


def _agent_start_text(target_dir):
    target_path = Path(target_dir).expanduser().resolve()
    manifest_path = target_path / ".etg" / "entigram.yaml"
    policy_path = target_path / ".etg" / "agent_policy.md"
    schema_path = target_path / "schema.lds"
    from entigram.workspace_lifecycle import active_agent_adapter_status

    adapter_status = active_agent_adapter_status(target_path)
    lines = [
        f"Entigram agent start: {target_path}",
        "",
        "Required local files:",
        f"  .etg/entigram.yaml: {'found' if manifest_path.exists() else 'missing'}",
        f"  .etg/agent_policy.md: {'found' if policy_path.exists() else 'missing'}",
        f"  schema.lds: {'found' if schema_path.exists() else 'missing'}",
        "",
        "Workspace-agent enforcement:",
        f"  agents: {', '.join(adapter_status.get('active_agents') or ['unconfigured'])}",
        f"  default launch agent: {adapter_status.get('default_agent') or 'unconfigured'}",
        "  operating agent: "
        f"{adapter_status.get('operating_agent') or 'unresolved'} "
        f"({adapter_status.get('operating_agent_source') or 'unresolved'})",
        f"  status: {adapter_status.get('status', 'unknown')}",
        f"  next action: {adapter_status.get('next_action', 'inspect agent-hooks status')}",
        "",
        _agent_instructions_text().rstrip(),
        "",
        "Compact hydration vector:",
        get_hydration_vector(target_path, compact=True),
    ]
    return "\n".join(lines)


def _require_active_agent_adapter(target_dir, *, requested_engine=None):
    """Fail closed before Entigram launches or invokes a governed agent."""
    from entigram.workspace_lifecycle import (
        active_agent_adapter_status,
        normalize_agent_runtime,
    )

    status = active_agent_adapter_status(Path(target_dir), agent=requested_engine)
    requested_runtime = normalize_agent_runtime(requested_engine)
    if requested_engine and requested_runtime not in status.get("active_agents", []):
        print(
            "❌ Agent launch refused: the requested engine is not declared for "
            "this workspace. Run `etg config --add-agent "
            f"{requested_engine}` first."
        )
        raise SystemExit(1)
    if not status["ok"]:
        print("❌ Agent launch refused: workspace-agent lifecycle enforcement is required.")
        print(status["next_action"])
        raise SystemExit(1)
    return status


def get_default_engine():
    """Probes the system for available AI agents (Antigravity, Claude, or Codex)."""
    if shutil.which("agy"):
        return "Antigravity"
    if shutil.which("claude"):
        return "Claude Code"
    if shutil.which("ollama"):
        return "Ollama"
    if shutil.which("codex"):
        return "Codex"
    return "Antigravity"

def load_plugins(subparsers, plugins_dir: Path = Path(".etg/plugins")):
    """Load explicitly enabled workspace CLI plugins.

    Workspace plugins are executable Python, so callers must never invoke this
    function as part of ordinary CLI startup. The global
    ``--enable-workspace-plugins`` option is the deliberate trust boundary.
    """
    plugins_dir = plugins_dir.expanduser().resolve()
    if not plugins_dir.exists():
        return

    for plugin_file in plugins_dir.glob("*.py"):
        if plugin_file.name == "__init__.py":
            continue
            
        module_name = f"entigram_plugin_{plugin_file.stem}"
        spec = importlib.util.spec_from_file_location(module_name, plugin_file)
        if spec and spec.loader:
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            try:
                spec.loader.exec_module(module)
                if hasattr(module, 'register_command'):
                    module.register_command(subparsers)
            except Exception as e:
                print(f"Failed to load plugin {plugin_file.name}: {e}")

def _catalog_metadata_for_package(catalog_path: str, package_dir: str) -> dict:
    from entigram.package_catalog import load_package_catalog

    catalog = load_package_catalog(catalog_path)
    package_path = Path(package_dir).expanduser().resolve()
    candidates = {package_path.name}
    if package_path.parent.name:
        candidates.add(f"{package_path.parent.name}/{package_path.name}")

    for package in catalog.get("packages", []):
        if package.get("name") in candidates:
            return package

    package_parts = package_path.parts
    for package in catalog.get("packages", []):
        name_parts = tuple((package.get("name") or "").split("/"))
        if name_parts and package_parts[-len(name_parts):] == name_parts:
            return package

    raise ValueError(f"catalog entry not found for package: {package_dir}")


def _format_discovery_findings(findings) -> str:
    if not findings:
        return ""
    severity_rank = {"error": 0, "warning": 1, "info": 2}
    sorted_findings = sorted(
        findings,
        key=lambda item: (severity_rank.get(item.severity, 99), item.entity or "", item.attribute or "", item.code),
    )
    counts = {}
    for finding in sorted_findings:
        counts[finding.severity] = counts.get(finding.severity, 0) + 1
    count_text = ", ".join(f"{severity}: {count}" for severity, count in sorted(counts.items()))
    lines = [f"Discovery review findings ({count_text}):"]
    for finding in sorted_findings:
        location = finding.entity or "<source>"
        if finding.attribute:
            location = f"{location}.{finding.attribute}"
        lines.append(f" - [{finding.severity.upper()}] {finding.code} at {location}: {finding.message}")
        if finding.recommendation:
            lines.append(f"   Recommendation: {finding.recommendation}")
    return "\n".join(lines)


def _resolve_merge_paths(args):
    from entigram.sqlite_ledger.paths import resolve_ledger_path

    local_root = Path(find_project_root(os.getcwd()) or os.getcwd()).resolve()
    local_schema = local_root / "schema.lds"
    if not local_schema.exists():
        raise FileNotFoundError(f"Local schema.lds not found in {local_root}")

    remote_input = Path(args.remote_path).expanduser().resolve()
    remote_workspace = None
    if remote_input.is_dir():
        remote_workspace = remote_input
        remote_ledger = resolve_ledger_path(str(remote_workspace), create_default=False)
    else:
        remote_ledger = remote_input
        if remote_input.name in {"state.db", "entigram_state.db"} and remote_input.parent.name == ".etg":
            remote_workspace = remote_input.parent.parent

    if args.remote_schema:
        remote_schema = Path(args.remote_schema).expanduser().resolve()
    elif remote_workspace:
        candidates = [remote_workspace / "schema.lds", remote_workspace / "draft_schema.lds"]
        remote_schema = next((candidate for candidate in candidates if candidate.exists()), None)
        if remote_schema is None:
            raise FileNotFoundError(f"Remote schema.lds or draft_schema.lds not found in {remote_workspace}")
    else:
        raise ValueError("--schema is required when --from points directly to a state.db file outside a workspace")

    if not remote_ledger.exists():
        raise FileNotFoundError(f"Remote state ledger not found: {remote_ledger}")
    if not remote_schema.exists():
        raise FileNotFoundError(f"Remote schema not found: {remote_schema}")

    return local_root, local_schema, remote_workspace, remote_schema, remote_ledger


def _run_merge_command(args) -> int:
    from entigram.governance.warden import Warden
    from entigram.schema_compiler.merge_renderer import MergeRenderer
    from entigram.schema_compiler.merger import SchemaMerger
    from entigram.schema_compiler.parser import SchemaParser
    from entigram.sqlite_ledger.manager import LedgerManager
    from entigram.sqlite_ledger.paths import resolve_ledger_path

    local_root, local_schema, remote_workspace, remote_schema, remote_ledger = _resolve_merge_paths(args)

    if not Warden(str(local_root)).verify_integrity():
        return 1
    if remote_workspace and not Warden(str(remote_workspace)).verify_integrity():
        print(f"❌ Remote workspace Warden integrity check failed: {remote_workspace}")
        return 1

    print("🔀 Merging remote schema into local workspace...")
    print()
    print(f"   Source: {remote_ledger}")
    print(f"   Target: {resolve_ledger_path(str(local_root))}")
    print()

    ledger = LedgerManager(str(resolve_ledger_path(str(local_root))))
    renderer = MergeRenderer()
    try:
        merger = SchemaMerger(str(local_schema), str(remote_schema), ledger)
        diff = merger.diff()
        renderer.render_diff(diff)

        if args.dry_run:
            return 0

        result = merger.merge(strategy=args.strategy)
        output_path = local_root / ("schema.lds" if getattr(args, "apply", False) else "draft_schema.lds")
        output_path.write_text(result.merged_schema)
        SchemaParser(output_path.read_text()).parse()
        result.output_path = str(output_path)

        result.ledger_stats = merger.merge_state_db(str(remote_ledger))
        if getattr(args, "apply", False):
            Warden(str(local_root)).lock_fingerprint()
            result.warden_locked = True

        renderer.render_result(result)
        if not diff.has_conflicts:
            print(
                f"✅ Clean merge: {len(diff.added_entities)} entities added, "
                f"{result.ledger_stats.get('semantic_alignments', 0)} alignments imported"
            )
        return 0
    finally:
        ledger.close()


def _schema_entity_names(schema_content: str) -> list:
    return re.findall(r"(?m)^\s*ENTITY:\s*([A-Za-z_][A-Za-z0-9_]*)", schema_content or "")


def _first_present(*values, default=None):
    for value in values:
        if value is not None:
            return value
    return default


def _concise_hydration_payload(full_payload: dict, schema_content: str) -> dict:
    boot = full_payload["ENTIGRAM_BOOT_VECTOR"]
    status = boot.get("current_delivery_status") or {}
    snapshot = status.get("snapshot") or boot.get("latest_delivery_snapshot") or {}
    commissioner = boot.get("commissioner") or {}
    entity_names = _schema_entity_names(schema_content)
    summary = {
        "ENTIGRAM_BOOT_SUMMARY": {
            "version": boot.get("version"),
            "package_version": boot.get("package_version"),
            "workspace_schema_version": boot.get("workspace_schema_version"),
            "packages": boot.get("packages", []),
            "agent_policy_path": boot.get("agent_policy_path"),
            "agent_policy": boot.get("agent_policy", ""),
            "schema_path": "schema.lds",
            "schema_entity_count": len(entity_names),
            "schema_entities": entity_names,
            "delivery_status": status.get("status") or "unknown",
            "warden_status": status.get("warden_status") or snapshot.get("warden_status") or "unknown",
            "snapshot_id": snapshot.get("snapshot_id"),
            "expectation_count": _first_present(
                status.get("expectation_count"),
                commissioner.get("expectation_count"),
                snapshot.get("expectation_count"),
                default=0,
            ),
            "missing_proof_count": _first_present(
                status.get("missing_proof_count"),
                commissioner.get("missing_proof_count"),
                snapshot.get("missing_proof_count"),
                default=0,
            ),
            "blocked_count": status.get("blocked_count", 0),
            "modeling": boot.get("modeling", {}),
            "action_admission": boot.get("action_admission", {}),
            "project_trust": boot.get("project_trust", {}),
            "task_context": boot.get("task_context", {}),
            "task_envelopes": boot.get("task_envelopes", {}),
            "next_commands": [
                "etg broker preflight --file <path>",
                "etg broker impact --file <path>",
                "etg broker handoff",
                "etg broker status",
            ],
            "full_vector_command": "hydrate --full",
            "timestamp": boot.get("timestamp"),
        }
    }
    posture = boot.get("security_posture") or {}
    advisories = posture.get("advisories", [])
    detected_techs = posture.get("detected_technologies", [])
    recommended_packages = sorted(set(
        pkg
        for adv in advisories
        for pkg in adv.get("recommended_packages", [])
    ))
    summary["ENTIGRAM_BOOT_SUMMARY"].update(
        {
            "assessment_mode": posture.get("mode", "off"),
            "detected_technologies": detected_techs,
            "missing_security_capabilities": posture.get("missing_capabilities", []),
            "recommended_assessment_packages": recommended_packages,
            "risk_advisories": advisories,
        }
    )
    if detected_techs:
        summary["ENTIGRAM_BOOT_SUMMARY"]["next_commands"].append(
            "etg assess --adapter <name> --adapter-module <path> --allow-executable-adapter --subject-type sha256 --subject-file <path>"
        )
    if (boot.get("action_admission") or {}).get("status") == "valid":
        summary["ENTIGRAM_BOOT_SUMMARY"]["next_commands"].append(
            "etg action validate --name <action> --request <request.json> --grant <grant.json> --json"
        )
    if (boot.get("project_trust") or {}).get("status") == "valid":
        summary["ENTIGRAM_BOOT_SUMMARY"]["next_commands"].append("etg trust show --dir .")
    return summary


def _action_admission_summary(target_path: Path) -> dict:
    """Expose action-contract shape at boot without exposing credentials or evidence."""
    actions_path = target_path / "actions.yaml"
    if not actions_path.is_file():
        return {"path": "actions.yaml", "status": "not_configured", "actions": []}
    try:
        from entigram.governance.action_admission import ActionAdmissionEngine

        contracts = ActionAdmissionEngine(target_path).load_contracts()
        return {
            "path": "actions.yaml",
            "status": "valid",
            "actions": [
                {
                    "name": name,
                    "version": str(contract["version"]),
                    "assurance": contract["assurance"],
                    "authority_scopes": contract["authority"]["scopes"],
                    "approval_required": bool(contract.get("approval", {}).get("required", False)),
                }
                for name, contract in sorted(contracts.items())
            ],
        }
    except Exception as exc:
        return {"path": "actions.yaml", "status": "invalid", "actions": [], "error": str(exc)}


def _project_trust_summary(target_path: Path) -> dict:
    """Expose public collaboration roles at boot without exposing private keys."""
    trust_path = target_path / ".etg" / "trust.yaml"
    if not trust_path.is_file():
        return {"path": ".etg/trust.yaml", "status": "not_configured", "signers": [], "agents": []}
    try:
        from entigram.governance.trust import ProjectTrustRegistry

        registry = ProjectTrustRegistry(target_path)
        document = registry.load()
        return {
            "path": ".etg/trust.yaml",
            "status": "valid",
            "project_id": document["project_id"],
            "recovery_quorum": document["quorum"]["recovery"]["minimum"],
            "signers": [
                {
                    "signer_id": signer["signer_id"],
                    "roles": signer["roles"],
                    "active_key_count": sum(1 for key in signer["keys"] if key["state"] == "active"),
                }
                for signer in document["signers"]
            ],
            "agents": [
                {
                    "agent_id": agent["agent_id"],
                    "owner_id": agent["owner_id"],
                    "runtime": agent["runtime"],
                    "allowed_versions": agent["allowed_versions"],
                    "active_key_count": sum(1 for key in agent["keys"] if key["state"] == "active"),
                }
                for agent in document.get("agents", [])
            ],
        }
    except Exception as exc:
        return {"path": ".etg/trust.yaml", "status": "invalid", "signers": [], "agents": [], "error": str(exc)}


def get_hydration_vector(
    target_path: Path,
    compact: bool = False,
    full: bool = False,
    agent: str = None,
) -> str:
    """Deterministic boot sequence to align LLM state vector by flattening ledger and Schema."""
    entigram_dir = target_path / ".etg"
    manifest_path = entigram_dir / "entigram.yaml"
    from entigram.sqlite_ledger.paths import resolve_ledger_path
    ledger_path = resolve_ledger_path(str(target_path))

    if not manifest_path.exists():
        return f"❌ Error: Not an Entigram workspace (missing {manifest_path})"

    from entigram.workspace_lifecycle import (
        is_workspace_paused,
        load_manifest,
        paused_hydration_vector,
    )

    if is_workspace_paused(target_path):
        return paused_hydration_vector(compact=compact)

    manifest = load_manifest(target_path)
    agent_configuration_present = bool(
        manifest.get("cli_engine") or manifest.get("agent_governance")
    )
    if agent_configuration_present:
        from entigram.workspace_lifecycle import (
            active_agent_adapter_status,
            adapter_requirement_hydration_vector,
        )

        adapter_status = active_agent_adapter_status(target_path, agent=agent)
        if not adapter_status["ok"]:
            return adapter_requirement_hydration_vector(adapter_status, compact=compact)
    else:
        adapter_status = {
            "ok": True,
            "status": "not_configured",
            "active_agents": [],
            "agents": {},
            "next_action": "Configure a workspace agent before governed agent operations.",
        }

    # 1. Load Manifest
    try:
        yaml = _load_yaml_module()
    except RuntimeError as exc:
        return f"❌ {exc}"
    with open(manifest_path, "r") as f:
        manifest = yaml.safe_load(f) or {}

    from entigram.assessment import workspace_security_posture
    security_posture = workspace_security_posture(target_path)

    # 2. Extract state from ledger
    alignments = []
    resolutions = []
    delivery_evidence = []
    delivery_artifacts = []
    improvement_proposals = []
    latest_delivery_snapshot = None
    current_delivery_status = None
    if ledger_path.exists():
        from entigram.sqlite_ledger.manager import LedgerManager
        manager = LedgerManager(str(ledger_path))
        conn = manager._get_connection()
        try:
            # Fetch alignments
            cursor = conn.execute("SELECT source_domain, target_domain, source_concept, target_concept FROM semantic_alignments WHERE status='approved'")
            alignments = [{"src_dom": r[0], "tgt_dom": r[1], "src_con": r[2], "tgt_con": r[3]} for r in cursor.fetchall()]
            
            # Fetch recent resolutions
            cursor = conn.execute("SELECT conflict_id, entity_type, resolved_state FROM human_resolutions ORDER BY timestamp DESC LIMIT 10")
            resolutions = [{"id": r[0], "type": r[1], "state": r[2]} for r in cursor.fetchall()]

            delivery_evidence = manager.get_delivery_evidence(passed_only=True, limit=10)
            delivery_artifacts = manager.get_delivery_artifacts(limit=10)
            improvement_proposals = manager.get_improvement_proposals(limit=10)
            latest_delivery_snapshot = manager.get_latest_snapshot()
            if latest_delivery_snapshot:
                # A linked non-Git workspace is a portfolio container. Its
                # children are represented by explicit manifest proxies, and
                # a full drift scan belongs to broker status/check-in rather
                # than every interactive hydration turn. In particular, an
                # older snapshot may still carry a large pre-link artifact
                # inventory that would otherwise make the first root request
                # unusable.
                if (target_path / ".etg" / "workspace-links.yaml").is_file():
                    current_delivery_status = {
                        "status": "snapshot_pending_refresh",
                        "snapshot": latest_delivery_snapshot,
                        "verification": "deferred_for_linked_portfolio",
                        "recommendations": [
                            "Run etg broker status or the portfolio check-in to refresh delivery verification."
                        ],
                    }
                else:
                    from entigram.broker import EntigramBroker
                    current_delivery_status = EntigramBroker(
                        str(target_path),
                        ledger=manager,
                        seed_synonyms=False,
                    ).delivery_status()
        except Exception:
            pass
        finally:
            if not manager.db_path == ":memory:":
                conn.close()

    # 3. Load Schema (Schema)
    schema_path = target_path / "schema.lds"
    schema_content = ""
    if schema_path.exists():
        schema_content = schema_path.read_text()

    from entigram.model_coverage import model_context, NEXT_ACTION
    modeling = model_context(target_path)
    modeling["required_for_behavior_changes"] = True
    modeling["next_action"] = NEXT_ACTION
    agent_policy_path = entigram_dir / "agent_policy.md"
    agent_policy = ""
    if agent_policy_path.exists():
        agent_policy = agent_policy_path.read_text()

    commissioner_checklist = {"expectation_count": 0, "items": []}
    if schema_content:
        from entigram.governance.commissioner import Commissioner
        commissioner_checklist = Commissioner(schema_content).build_checklist()
    action_admission = _action_admission_summary(target_path)
    project_trust = _project_trust_summary(target_path)
    from entigram.task_context import task_context_status
    task_context = task_context_status(target_path, manifest)

    # 4. Flatten to High-Density String
    workspace_schema_version = manifest.get(
        "workspace_schema_version",
        manifest.get("entigram_version", "1"),
    )
    package_version = get_package_version()

    from entigram.governance.task_envelope import get_pending_envelopes, get_accepted_envelopes, get_error_envelopes
    task_envelopes = {
        "pending": get_pending_envelopes(target_path),
        "accepted": get_accepted_envelopes(target_path),
        "errors": get_error_envelopes(target_path),
    }

    boot_payload = {
        "ENTIGRAM_BOOT_VECTOR": {
            "version": package_version,
            "package_version": package_version,
            "workspace_schema_version": workspace_schema_version,
            "packages": list(manifest.get("packages", {}).keys()),
            "agent_policy_path": ".etg/agent_policy.md",
            "agent_policy": agent_policy,
            "modeling": modeling,
            "agent_governance": adapter_status,
            "physical_laws": schema_content,
            "commissioner": commissioner_checklist,
            "semantic_alignments": alignments,
            "settled_decisions": resolutions,
            "delivery_evidence": delivery_evidence,
            "delivery_artifacts": delivery_artifacts,
            "improvement_proposals": improvement_proposals,
            "latest_delivery_snapshot": latest_delivery_snapshot,
            "current_delivery_status": current_delivery_status,
            "security_posture": security_posture,
            "action_admission": action_admission,
            "project_trust": project_trust,
            "task_context": task_context,
            "task_envelopes": task_envelopes,
            "timestamp": datetime.now().isoformat()
        }
    }
    output_payload = boot_payload if full else _concise_hydration_payload(boot_payload, schema_content)

    output = f"--- ENTIGRAM HYDRATION SEQUENCE ---\n"
    if compact:
        output += json.dumps(output_payload, separators=(',', ':'))
    else:
        output += json.dumps(output_payload, indent=2)
    output += f"\n--- SEQUENCE COMPLETE ---"
    return output



def _paused_command_allowed(args) -> bool:
    if args.command in {
        "usage",
        "antigravity-hook",
        "agent-hook",
        "pause",
        "pause-status",
        "change-status",
        "resume",
        "eject",
        "hydrate",
        "boot",
        "antigravity-hook",
    }:
        return True
    if args.command == "agent-hooks":
        return getattr(args, "agent_hooks_command", None) == "status"
    return args.command == "config" and bool(getattr(args, "list", False))


def _emit_lifecycle_error(error, *, json_output: bool = False) -> None:
    if json_output:
        print(json.dumps(error.as_dict(), indent=2, sort_keys=True))
    else:
        print(f"Error [{error.code}]: {error}")


def _emit_lifecycle_result(result, *, json_output: bool = False) -> None:
    if json_output:
        print(json.dumps(result, indent=2, sort_keys=True))
        return
    state = result.get("state")
    if state == "paused":
        if result.get("changed"):
            print("Entigram workspace governance paused.")
            print(f"Backup: {result['backup']}")
        else:
            print("Entigram workspace governance is already paused.")
        budget = result.get("change_budget") or {}
        if budget:
            print(
                "Paused change budget: "
                f"{budget.get('changed_files', 0)}/{budget.get('max_changed_files')} changed files."
            )
        if result.get("git_pre_commit_guard"):
            print("Temporary Git pre-commit guard: installed")
        print("Allowed: etg usage, etg pause-status, etg resume, etg eject")
    elif state == "active":
        if result.get("changed"):
            print("Entigram workspace governance resumed.")
            if result.get("conflict_archive"):
                print(f"Conflicting paused content: {result['conflict_archive']}")
        else:
            print("Entigram workspace governance is already active.")
        paused_change_status = result.get("paused_change_status") or {}
        paused_budget = paused_change_status.get("budget") or {}
        if paused_budget:
            print(
                "Paused changes observed: "
                f"{paused_budget.get('changed_files', 0)}/"
                f"{paused_budget.get('max_changed_files')} files."
            )
        print("Next: hydrate")
    elif state == "ejected":
        print("Entigram detached from this workspace.")
        print(f"Archive: {result['archive']} (mode {result['archive_mode']})")
        if result.get("residual_references"):
            print("Residual Entigram references:")
            for path in result["residual_references"]:
                print(f"  - {path}")
        print("Re-enroll with: etg init")


def _emit_paused_change_status(result, *, json_output: bool = False) -> None:
    if json_output:
        print(json.dumps(result, indent=2, sort_keys=True))
        return
    budget = result["budget"]
    print("Entigram paused change status")
    print(
        "Changed files: "
        f"{budget['changed_files']}/{budget['max_changed_files']} "
        f"({budget['remaining_files']} remaining)"
    )
    if budget["exhausted"]:
        print("Check-in required: run `etg resume`, then `hydrate`, before another change.")
    else:
        print("Within paused change budget.")
    for change_type, paths in result["changes"].items():
        if paths:
            print(f"{change_type.title()}: {', '.join(paths)}")


def _emit_active_change_status(result, *, json_output: bool = False) -> None:
    if json_output:
        print(json.dumps(result, indent=2, sort_keys=True))
        return
    budget = result["budget"]
    print("Entigram active change status")
    print(
        "Changed files since check-in: "
        f"{budget['changed_files']}/{budget['max_changed_files']} "
        f"({budget['remaining_files']} remaining)"
    )
    if budget.get("warning"):
        print(
            f"⚠️  Warning: {budget['changed_files']}/{budget['max_changed_files']} files changed "
            f"({budget.get('warn_changed_files', 5)}-file warning threshold reached)."
        )
    print(result["next_action"])
    for change_type, paths in result["changes"].items():
        if paths:
            print(f"{change_type.title()}: {', '.join(paths)}")


def _main():
    if Path(sys.argv[0]).name == "hydrate":
        sys.argv.insert(1, "hydrate")

    parser = argparse.ArgumentParser(description="Entigram Headless Compiler CLI")
    parser.add_argument("--version", action="version", version=f"etg {get_package_version()}")
    parser.add_argument(
        "--enable-workspace-plugins",
        action="store_true",
        help=(
            "Explicitly execute Python plugins from .etg/plugins for this invocation; "
            "disabled by default because workspace plugins are untrusted code"
        ),
    )
    subparsers = parser.add_subparsers(dest="command", help="Commands")

    # Never execute repository-provided Python merely to construct the normal
    # parser. Plugins are available only after an explicit per-invocation opt-in.
    if "--enable-workspace-plugins" in sys.argv[1:]:
        load_plugins(subparsers)

    # init command
    init_parser = subparsers.add_parser("init", help="Initialize a workspace")
    init_parser.add_argument("--dir", help="Target directory (defaults to current directory)")
    init_parser.add_argument("--packages", default="Entigram Schemas", help="Comma separated packages")
    default_engine = get_default_engine()
    init_parser.add_argument("--engine", default=default_engine, help=f"CLI Engine (Detected: {default_engine})")
    init_parser.add_argument("--force", action="store_true", help="Force initialization even if workspace exists")

    # workspace lifecycle and usage commands
    usage_parser = subparsers.add_parser("usage", help="Estimate Entigram-owned token usage and context")
    usage_parser.add_argument("--dir", help="Target directory (defaults to current workspace)")
    usage_parser.add_argument("--total-tokens", type=int, help="Total session tokens for percentage attribution")
    usage_parser.add_argument("--json", action="store_true", dest="json_output", help="Output stable JSON")

    workspace_parser = subparsers.add_parser(
        "workspace",
        help="Discover and explicitly link governed child workspaces",
    )
    workspace_subparsers = workspace_parser.add_subparsers(dest="workspace_command", required=True)
    workspace_discover_parser = workspace_subparsers.add_parser("discover", help="List initialized child folders and link decisions")
    workspace_discover_parser.add_argument("--dir", help="Parent workspace directory (defaults to current directory)")
    workspace_discover_parser.add_argument("--json", action="store_true", dest="json_output", help="Output stable JSON")
    for decision in ("allow", "deny"):
        decision_parser = workspace_subparsers.add_parser(decision, help=f"Explicitly {decision} one child workspace link")
        decision_parser.add_argument("--dir", help="Parent workspace directory (defaults to current directory)")
        decision_parser.add_argument("--child", required=True, help="Child workspace path inside the parent")
        decision_parser.add_argument("--json", action="store_true", dest="json_output", help="Output stable JSON")

    task_parser = subparsers.add_parser(
        "task",
        help="Prepare a deterministic task context before governed agent writes",
    )
    task_subparsers = task_parser.add_subparsers(dest="task_command", required=True)
    task_prepare_parser = task_subparsers.add_parser(
        "prepare",
        help="Hydrate the workspace and record a task-scoped read-only inventory",
    )
    task_prepare_parser.add_argument("--id", required=True, dest="task_id", help="Stable task or issue identifier")
    description_group = task_prepare_parser.add_mutually_exclusive_group(required=True)
    description_group.add_argument("--description", help="Task description text")
    description_group.add_argument("--description-file", help="Read the task description from a file")
    task_prepare_parser.add_argument(
        "--scope",
        action="append",
        default=[],
        help="Optional authorized write-scope path; repeat for multiple paths",
    )
    task_prepare_parser.add_argument("--agent", help="Operating agent identity")
    task_prepare_parser.add_argument("--model", help="Model identity used for the task")
    task_prepare_parser.add_argument("--dir", help="Target workspace directory")
    task_prepare_parser.add_argument("--json", action="store_true", dest="json_output", help="Output stable JSON")
    task_context_parser = task_subparsers.add_parser(
        "context",
        aliases=["envelope"],
        help="Render deterministic task expectations for an LLM prompt",
    )
    task_context_parser.add_argument("--dir", help="Target workspace directory")
    task_context_parser.add_argument(
        "--json", action="store_true", dest="json_output", help="Output stable JSON"
    )

    for name in ("cover", "exempt", "coverage"):
        declaration_parser = task_subparsers.add_parser(name, help="Record or inspect incremental model coverage")
        declaration_parser.add_argument("--dir", help="Target workspace directory")
        declaration_parser.add_argument("--json", action="store_true", dest="json_output")
        if name != "coverage":
            declaration_parser.add_argument("--file", action="append", required=True, dest="files")
            declaration_parser.add_argument("--reason", required=True)
            declaration_parser.add_argument("--agent", help="Recording agent; does not assert human approval")
            if name == "cover":
                declaration_parser.add_argument("--expectation", action="append", required=True, dest="expectations")
                declaration_parser.add_argument("--entity", action="append", default=[], dest="entities")

    pause_parser = subparsers.add_parser("pause", help="Pause workspace governance and compact Entigram context")
    pause_parser.add_argument("--dir", help="Target directory (defaults to current workspace)")
    pause_parser.add_argument("--reason", help="Optional operator reason recorded in the local pause backup")
    pause_parser.add_argument(
        "--max-changed-files",
        type=int,
        default=5,
        help="Maximum changed files allowed while paused before a resume and hydrate check-in (default: 5)",
    )
    pause_parser.add_argument("--json", action="store_true", dest="json_output", help="Output stable JSON")

    pause_status_parser = subparsers.add_parser(
        "pause-status",
        help="Inspect paused-workspace drift against its change budget",
    )
    pause_status_parser.add_argument("--dir", help="Target directory (defaults to current workspace)")
    pause_status_parser.add_argument(
        "--enforce",
        action="store_true",
        help="Exit nonzero only when the paused change budget has been exceeded",
    )
    pause_status_parser.add_argument("--json", action="store_true", dest="json_output", help="Output stable JSON")

    change_status_parser = subparsers.add_parser(
        "change-status",
        help="Inspect changed files since the active handoff or paused baseline",
    )
    change_status_parser.add_argument("--dir", help="Target directory (defaults to current workspace)")
    change_status_parser.add_argument(
        "--enforce",
        action="store_true",
        help="Exit nonzero when another check-in is required before a write",
    )
    change_status_parser.add_argument("--json", action="store_true", dest="json_output", help="Output stable JSON")

    resume_parser = subparsers.add_parser("resume", help="Resume paused workspace governance")
    resume_parser.add_argument("--dir", help="Target directory (defaults to current workspace)")
    resume_parser.add_argument("--force", action="store_true", help="Archive conflicting paused content and restore")
    resume_parser.add_argument("--json", action="store_true", dest="json_output", help="Output stable JSON")

    eject_parser = subparsers.add_parser("eject", help="Archive and detach Entigram from a workspace")
    eject_parser.add_argument("--dir", help="Target directory (defaults to current workspace)")
    eject_parser.add_argument("--archive", help="Archive destination (must not already exist)")
    eject_parser.add_argument("--dry-run", action="store_true", help="Show the detach plan without changing files")
    eject_parser.add_argument("--yes", action="store_true", help="Confirm non-interactively")
    eject_parser.add_argument("--json", action="store_true", dest="json_output", help="Output stable JSON")

    antigravity_hook_parser = subparsers.add_parser(
        "antigravity-hook",
        help=argparse.SUPPRESS,
    )
    antigravity_hook_parser.add_argument("--dir", required=True, help=argparse.SUPPRESS)
    antigravity_hook_parser.add_argument(
        "--event",
        required=True,
        choices=["pre-invocation", "pre-tool-use", "post-tool-use", "stop"],
        help=argparse.SUPPRESS,
    )

    agent_hook_parser = subparsers.add_parser(
        "agent-hook",
        help=argparse.SUPPRESS,
    )
    agent_hook_parser.add_argument("--dir", required=True, help=argparse.SUPPRESS)
    agent_hook_parser.add_argument(
        "--runtime",
        required=True,
        choices=["codex", "claude"],
        help=argparse.SUPPRESS,
    )
    agent_hook_parser.add_argument(
        "--event",
        required=True,
        choices=["session-start", "pre-tool-use", "post-tool-use", "stop"],
        help=argparse.SUPPRESS,
    )

    agent_hooks_parser = subparsers.add_parser(
        "agent-hooks",
        help="Install or inspect Entigram lifecycle adapters for supported agents",
    )
    agent_hooks_subparsers = agent_hooks_parser.add_subparsers(
        dest="agent_hooks_command", required=True
    )
    agent_hooks_install = agent_hooks_subparsers.add_parser(
        "install", help="Install supported native adapters and the portable Git backstop"
    )
    agent_hooks_install.add_argument("--dir", help="Target directory (defaults to current workspace)")
    agent_hooks_install.add_argument(
        "--engine",
        default="all",
        choices=["all", "Antigravity", "Codex", "Claude Code", "antigravity", "codex", "claude"],
        help="Adapter to install (default: all supported adapters)",
    )
    agent_hooks_install.add_argument("--json", action="store_true", dest="json_output")
    agent_hooks_status = agent_hooks_subparsers.add_parser(
        "status", help="Show installed native adapters and the portable Git backstop"
    )
    agent_hooks_status.add_argument("--dir", help="Target directory (defaults to current workspace)")
    agent_hooks_status.add_argument("--json", action="store_true", dest="json_output")

    benchmark_parser = subparsers.add_parser(
        "benchmark",
        help="Score a governance implementation against a versioned Entigram profile",
    )
    benchmark_parser.add_argument(
        "--report",
        required=True,
        help="Path to an evidence-linked governance benchmark report",
    )
    benchmark_parser.add_argument("--json", action="store_true", dest="json_output")

    # config command
    config_parser = subparsers.add_parser("config", help="Manage workspace configuration")
    config_parser.add_argument("--dir", default=".", help="Target directory")
    config_parser.add_argument("--engine", help="Update the default CLI engine")
    agent_roster_group = config_parser.add_mutually_exclusive_group()
    agent_roster_group.add_argument(
        "--add-agent",
        help="Declare an additional workspace agent and install its adapter when supported",
    )
    agent_roster_group.add_argument(
        "--remove-agent",
        help="Remove a declared workspace agent and its active exception",
    )
    adapter_exception_group = config_parser.add_mutually_exclusive_group()
    adapter_exception_group.add_argument(
        "--adapter-exception",
        help="Record why an active agent may operate without a native lifecycle adapter",
    )
    adapter_exception_group.add_argument(
        "--clear-adapter-exception",
        action="store_true",
        help="Clear the current adapter exception while retaining its ledger history",
    )
    config_parser.add_argument(
        "--approved-by",
        help="Operator approving --adapter-exception",
    )
    config_parser.add_argument(
        "--adapter-exception-agent",
        help="Declared agent receiving or clearing the adapter exception",
    )
    config_parser.add_argument("--list", action="store_true", help="List current configuration")

    # warden command
    warden_parser = subparsers.add_parser("warden", help="Manage schema contract integrity (The Warden)")
    warden_subparsers = warden_parser.add_subparsers(dest="warden_command", help="Warden commands")
    warden_parser.add_argument("--dir", default=".", help="Target directory")
    
    warden_subparsers.add_parser("lock", help="Lock the current Schema and Ontology via cryptographic checksum")
    warden_subparsers.add_parser("unlock", help="Unlock the domain for authorized modifications")
    warden_check_parser = warden_subparsers.add_parser("check", help="Verify the current integrity state")
    warden_check_parser.add_argument("--json", action="store_true", dest="json_output", help="Print HaltEvent JSON")

    # build command
    build_parser = subparsers.add_parser("build", help="Build models from Schema")
    build_parser.add_argument("--dir", help="Target directory (defaults to current directory)")
    build_parser.add_argument("--format", choices=["sql", "ttl", "mermaid"], default="sql", help="Output format")

    # discover command
    discover_parser = subparsers.add_parser("discover", help="Discover a draft Schema from an external source")
    discover_parser.add_argument("--db", help="Path to a SQLite database file (.db or .sqlite); compatibility alias for --source sqlite --path")
    discover_parser.add_argument("--path", help="Path to the source to inspect")
    discover_parser.add_argument("--source", default="auto", help="Discovery source adapter")
    discover_parser.add_argument("--adapter-module", help="Path to a standard-package source_adapter.py module to register before discovery")
    discover_parser.add_argument("--domain", help="Domain/entity name for file-based discovery")
    discover_parser.add_argument("--out", help="Output Schema file (prints to stdout if omitted)")
    discover_parser.add_argument("--metadata", action="store_true", help="Include discovery provenance as a Schema comment")
    discover_parser.add_argument("--report-json", action="store_true", help="Print a structured discovery report instead of only LDS")

    # assessment command
    assess_parser = subparsers.add_parser(
        "assess",
        help="Run assessments, view the security catalog, or request access to assessment packages",
    )
    assess_parser.add_argument(
        "--adapter",
        help="Registered assessment adapter name (required with --adapter-module)",
    )
    assess_parser.add_argument(
        "--adapter-module",
        help="Explicit local assessment_adapter.py module; CLI only",
    )
    assess_parser.add_argument(
        "--allow-executable-adapter",
        action="store_true",
        help=(
            "Acknowledge that --adapter-module executes local Python in this process; "
            "installed package adapters remain disabled until publisher trust and isolation exist"
        ),
    )
    assess_parser.add_argument("--subject-type", help="Assessment subject type, such as sha256")
    assess_subject_group = assess_parser.add_mutually_exclusive_group()
    assess_subject_group.add_argument("--subject", help="Assessment subject reference")
    assess_subject_group.add_argument(
        "--subject-file",
        help="Workspace-local file to hash and integrity-check for a sha256 assessment",
    )
    assess_parser.add_argument(
        "--input-json",
        help="Workspace-local path to a JSON evidence object; see the package SKILL.md example",
    )
    assess_parser.add_argument("--dir", default=".", help="Target Entigram workspace")
    assess_parser.add_argument("--out", help="Write the structured assessment result to a JSON file")
    assess_parser.add_argument("--json", action="store_true", dest="json_output", help="Print structured JSON")
    assess_parser.add_argument(
        "--catalog",
        action="store_true",
        help="List available assessment packages and detected workspace technologies",
    )
    assess_parser.add_argument(
        "--request-access",
        metavar="PACKAGE",
        help="Request access to an assessment package (e.g. @entigram/api-security)",
    )

    # merge command
    merge_parser = subparsers.add_parser("merge", help="Merge a remote schema and state ledger into the local workspace")
    merge_parser.add_argument("--from", dest="remote_path", required=True,
                              help="Path to remote .etg/state.db or workspace root to merge from")
    merge_parser.add_argument("--schema", dest="remote_schema",
                              help="Path to remote schema.lds (auto-detected from workspace if --from is a directory)")
    merge_parser.add_argument("--strategy", choices=["interactive", "union", "ours", "theirs", "auto"],
                              default="interactive",
                              help="Merge strategy (default: interactive)")
    merge_parser.add_argument("--dry-run", action="store_true",
                              help="Show diff without applying changes")
    merge_parser.add_argument("--apply", action="store_true",
                              help="Write merged schema to schema.lds and relock Warden fingerprint")

    # Git-native semantic governance. This is deliberately opt-in: projects
    # retain ordinary Git behavior until `etg git install` is requested.
    git_parser = subparsers.add_parser("git", help="Git-native semantic governance for Entigram contracts")
    git_subparsers = git_parser.add_subparsers(dest="git_command", required=True)
    for name, help_text in (
        ("status", "Show semantic status of governed changes"),
        ("check", "Fail closed when governed changes need review"),
        ("rebase-check", "Confirm a recorded assessment is fresh against a Git base"),
    ):
        command_parser = git_subparsers.add_parser(name, help=help_text)
        command_parser.add_argument("--dir", help="Git workspace (defaults to current directory)")
        command_parser.add_argument("--base", required=True, help="Target branch or commit")
        command_parser.add_argument("--head", default="HEAD", help="Source branch or commit")
        command_parser.add_argument("--staged", action="store_true", help="Assess staged LDS files")
        command_parser.add_argument("--json", action="store_true", dest="json_output")
    git_check_parser = git_subparsers.choices["check"]
    git_check_parser.add_argument("--write-evidence", action="store_true", help="Write a Git-tracked assessment record")
    git_rebase_parser = git_subparsers.choices["rebase-check"]
    git_rebase_parser.add_argument("--report", required=True, help="Prior Git-tracked merge assessment JSON")

    git_resolve_parser = git_subparsers.add_parser("resolve", help="Record an explicit human semantic conflict resolution")
    git_resolve_parser.add_argument("--dir", help="Git workspace (defaults to current directory)")
    git_resolve_parser.add_argument("--report", required=True, help="Git-tracked merge assessment JSON")
    git_resolve_parser.add_argument("--conflict", required=True, help="Conflict ID from the assessment")
    git_resolve_parser.add_argument("--strategy", required=True, choices=["ours", "theirs", "union"])
    git_resolve_parser.add_argument("--rationale", required=True)
    git_resolve_parser.add_argument("--apply", action="store_true", help="Apply the explicitly chosen schema resolution")
    git_resolve_parser.add_argument("--json", action="store_true", dest="json_output")

    git_install_parser = git_subparsers.add_parser("install", help="Install opt-in Git governance integrations")
    git_install_parser.add_argument("--dir", help="Git workspace (defaults to current directory)")
    git_install_parser.add_argument("--merge-driver", action="store_true", help="Install the safe LDS merge driver")
    git_install_parser.add_argument("--ci", choices=["github"], help="Scaffold a CI integration")
    git_install_parser.add_argument("--shared", action="store_true", help="Track merge attributes in .gitattributes")
    git_install_parser.add_argument("--json", action="store_true", dest="json_output")

    git_driver_parser = git_subparsers.add_parser("merge-driver", help=argparse.SUPPRESS)
    git_driver_parser.add_argument("base")
    git_driver_parser.add_argument("ours")
    git_driver_parser.add_argument("theirs")

    git_handoff_parser = git_subparsers.add_parser("handoff", help="Record a commit-bound Git assessment before broker handoff")
    git_handoff_parser.add_argument("--dir", help="Git workspace (defaults to current directory)")
    git_handoff_parser.add_argument("--base", required=True, help="Target branch or commit")
    git_handoff_parser.add_argument("--head", default="HEAD", help="Source branch or commit")
    git_handoff_parser.add_argument("--json", action="store_true", dest="json_output")

    # package command
    pkg_parser = subparsers.add_parser("package", help="Package management")
    pkg_subparsers = pkg_parser.add_subparsers(dest="pkg_command", help="Package commands")
    
    create_pkg_parser = pkg_subparsers.add_parser("create", help="Create a new package")
    create_pkg_parser.add_argument("--name", required=True, help="Package name")
    create_pkg_parser.add_argument("--out", default="packages", help="Output directory")
    create_pkg_parser.add_argument("--skill", help="Base skill to inherit from")
    create_pkg_parser.add_argument("--depends", help="Dependency skill")

    create_from_schema_parser = pkg_subparsers.add_parser("import", help="Import an existing Schema into a package")
    create_from_schema_parser.add_argument("--schema", required=True, help="Path to Schema file")
    create_from_schema_parser.add_argument("--name", help="Package name")
    create_from_schema_parser.add_argument("--out", default=".etg/packages", help="Output directory")

    install_pkg_parser = pkg_subparsers.add_parser("install", help="Install a package from a registered remote repository")
    install_pkg_parser.add_argument("--name", required=True, help="Package name")
    install_pkg_parser.add_argument("--dir", default=".", help="Target directory")

    suggest_pkg_parser = pkg_subparsers.add_parser("suggest", help="Suggest standard packages from a package catalog")
    suggest_pkg_parser.add_argument("--query", required=True, help="Use case, source system, or adapter need")
    suggest_pkg_parser.add_argument("--catalog", default="standard_package_catalog.json", help="Path to the standard package catalog JSON")
    suggest_pkg_parser.add_argument("--limit", type=int, default=5, help="Maximum suggestions to print")
    suggest_pkg_parser.add_argument("--json", action="store_true", help="Print machine-readable suggestions")

    audit_pkg_parser = pkg_subparsers.add_parser("audit", help="Audit standard package catalog metadata")
    audit_pkg_parser.add_argument("--catalog", default="standard_package_catalog.json", help="Path to the standard package catalog JSON")
    audit_pkg_parser.add_argument("--json", action="store_true", help="Print machine-readable audit results")
    audit_pkg_parser.add_argument("--verify-signatures", action="store_true", help="Also verify package signatures for catalog entries")
    audit_pkg_parser.add_argument("--packages-root", help="Root directory containing catalog package paths; defaults to catalog parent")

    manifest_pkg_parser = pkg_subparsers.add_parser("manifest", help="Generate a deterministic package manifest")
    manifest_pkg_parser.add_argument("--package", required=True, help="Path to a package directory")
    manifest_pkg_parser.add_argument("--catalog", help="Optional catalog JSON used to embed package metadata")
    manifest_pkg_parser.add_argument("--out", help="Manifest output path; defaults to package.manifest.json")
    manifest_pkg_parser.add_argument("--json", action="store_true", help="Print manifest JSON")

    sign_pkg_parser = pkg_subparsers.add_parser("sign", help="Sign a package manifest with an Ed25519 key")
    sign_pkg_parser.add_argument("--package", required=True, help="Path to a package directory")
    sign_pkg_parser.add_argument("--catalog", help="Optional catalog JSON used to generate/update manifest before signing")
    sign_pkg_parser.add_argument("--key", help="Ed25519 private key path; auto-created at .etg/package_signing_ed25519_private.pem if omitted")
    sign_pkg_parser.add_argument("--no-manifest", action="store_true", help="Do not regenerate package.manifest.json before signing")
    sign_pkg_parser.add_argument("--json", action="store_true", help="Print machine-readable signing result")

    verify_pkg_parser = pkg_subparsers.add_parser("verify", help="Verify package manifest hashes and signature")
    verify_pkg_parser.add_argument("--package", required=True, help="Path to a package directory")
    verify_pkg_parser.add_argument("--no-signature-required", action="store_true", help="Warn instead of failing when signature is absent")
    verify_pkg_parser.add_argument("--json", action="store_true", help="Print machine-readable verification result")

    sign_catalog_parser = pkg_subparsers.add_parser("sign-catalog", help="Sign a standard package catalog")
    sign_catalog_parser.add_argument("--catalog", default="standard_package_catalog.json", help="Path to catalog JSON")
    sign_catalog_parser.add_argument("--key", help="Ed25519 private key path; auto-created at .etg/package_signing_ed25519_private.pem if omitted")
    sign_catalog_parser.add_argument("--out", help="Signature output path; defaults to <catalog>.sig")
    sign_catalog_parser.add_argument("--json", action="store_true", help="Print machine-readable signing result")

    verify_catalog_parser = pkg_subparsers.add_parser("verify-catalog", help="Verify a signed package catalog")
    verify_catalog_parser.add_argument("--catalog", default="standard_package_catalog.json", help="Path to catalog JSON")
    verify_catalog_parser.add_argument("--signature", help="Catalog signature path; defaults to <catalog>.sig")
    verify_catalog_parser.add_argument("--json", action="store_true", help="Print machine-readable verification result")

    # registry command
    registry_parser = subparsers.add_parser("registry", help="Manage package registries")
    registry_subparsers = registry_parser.add_subparsers(dest="registry_command", help="Registry commands")
    
    add_reg_parser = registry_subparsers.add_parser("add", help="Add a remote git repository as a package registry")
    add_reg_parser.add_argument("--url", required=True, help="Git URL of the registry")
    add_reg_parser.add_argument("--dir", default=".", help="Target directory")
    
    list_reg_parser = registry_subparsers.add_parser("list", help="List configured registries")
    list_reg_parser.add_argument("--dir", default=".", help="Target directory")

    # inject command
    inject_parser = subparsers.add_parser("inject", help="Inject compiled SQLite databases for active domains")
    inject_parser.add_argument("--dir", default=".", help="Target directory")
    inject_parser.add_argument("--crsqlite", action="store_true", help="Enable CR-SQLite Conflict-free Replicated Relations")

    # query command
    query_parser = subparsers.add_parser("query", help="Execute a GraphQL-LD federated query")
    query_parser.add_argument("--dir", default=".", help="Target directory")
    query_parser.add_argument("--graphql", required=True, help="GraphQL query string")

    # serve command
    serve_parser = subparsers.add_parser("serve", help="Launch the Entigram MCP server")
    serve_parser.add_argument("--tool-surface", choices=["native", "programmatic"], default="native",
                              help="Native compatibility tools or two-tool on-demand discovery and governed execution")
    serve_parser.add_argument("--dir", default=".", help="Target directory")
    serve_parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http", "graphql"],
        default="stdio",
        help="Server transport: stdio MCP (default), streamable-http MCP, loopback SSE MCP, or legacy graphql",
    )
    serve_parser.add_argument("--host", default="127.0.0.1", help="Host for HTTP transports (default: 127.0.0.1)")
    serve_parser.add_argument("--port", type=int, default=8080, help="Port for HTTP transports or legacy GraphQL (default: 8080)")
    serve_parser.add_argument(
        "--mcp-path",
        default="/mcp",
        help="Path for streamable-http MCP requests (default: /mcp)",
    )
    serve_parser.add_argument(
        "--allow-remote-streamable-http",
        action="store_true",
        help="Acknowledge non-loopback streamable-http deployment behind an authenticated gateway or reverse proxy",
    )
    serve_parser.add_argument(
        "--auth-token-env",
        default="ENTIGRAM_SERVER_TOKEN",
        help="Environment variable containing the legacy GraphQL bearer token",
    )
    serve_parser.add_argument(
        "--allow-origin",
        action="append",
        default=[],
        help="Exact browser origin allowed to call legacy GraphQL; repeat as needed",
    )
    serve_parser.add_argument(
        "--legacy-graphql",
        action="store_true",
        help="Launch the previous Federated GraphQL Hub instead of MCP",
    )

    # panel-bridge command
    panel_bridge_parser = subparsers.add_parser(
        "panel-bridge",
        help="Run a WebSocket bridge for Agent-Hosted Panel bot proxying",
    )
    panel_bridge_parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    panel_bridge_parser.add_argument("--port", type=int, default=9090, help="Bind port (default: 9090)")
    panel_bridge_parser.add_argument(
        "--proxy-url",
        default="http://127.0.0.1:11435",
        help="Cloudflare/Ollama proxy URL for LLM completions (default: http://127.0.0.1:11435)",
    )
    panel_bridge_parser.add_argument("--dir", default=".", help="Target directory for ledger")
    panel_bridge_parser.add_argument(
        "--allow-origin",
        action="append",
        default=[],
        help="Exact browser origin allowed to open the WebSocket; repeat as needed",
    )

    # cloudflare-ollama-proxy command
    cloudflare_proxy_parser = subparsers.add_parser(
        "cloudflare-ollama-proxy",
        help="Experimental: run an Ollama-compatible proxy backed by Cloudflare Workers AI",
    )
    cloudflare_proxy_parser.add_argument("--host", default="127.0.0.1", help="Bind host")
    cloudflare_proxy_parser.add_argument("--port", type=int, default=11435, help="Bind port")
    cloudflare_proxy_parser.add_argument(
        "--model",
        default=None,
        help="Workers AI model (default: @cf/zai-org/glm-5.2)",
    )
    cloudflare_proxy_parser.add_argument(
        "--model-profile",
        choices=["auto", "coding", "configured", "conversation"],
        default=None,
        help="Model selection profile when Cloudflare model discovery is enabled",
    )
    cloudflare_proxy_parser.add_argument(
        "--no-discover-models",
        action="store_true",
        help="Disable Cloudflare model discovery and use the configured model",
    )
    cloudflare_proxy_parser.add_argument(
        "--env-file",
        default=".env",
        help="Environment file to load before startup",
    )
    cloudflare_proxy_parser.add_argument(
        "--smoke-test",
        action="store_true",
        help="Call Cloudflare once and exit",
    )
    cloudflare_proxy_parser.add_argument("--timeout-seconds", type=int, default=None, help="Cloudflare request timeout")
    cloudflare_proxy_parser.add_argument("--retry-attempts", type=int, default=None, help="Cloudflare transient retry attempts")
    cloudflare_proxy_parser.add_argument("--retry-sleep-seconds", type=int, default=None, help="Default sleep between retries")
    cloudflare_proxy_parser.add_argument(
        "--no-compact-prompts",
        action="store_true",
        help="Disable oversized tool-result compaction before forwarding prompts",
    )
    cloudflare_proxy_parser.add_argument(
        "--max-tool-result-chars",
        type=int,
        default=None,
        help="Maximum characters to keep for each tool result when compaction is enabled",
    )

    cloudflare_claude_parser = subparsers.add_parser(
        "cloudflare-claude",
        help="Experimental: start a dynamic Cloudflare Ollama proxy and launch Claude Code through it",
    )
    cloudflare_claude_parser.add_argument("--host", default="127.0.0.1", help="Bind host")
    cloudflare_claude_parser.add_argument("--port", type=int, default=0, help="Bind port; 0 selects a free port")
    cloudflare_claude_parser.add_argument(
        "--model",
        default=None,
        help="Workers AI model (default: @cf/zai-org/glm-5.2)",
    )
    cloudflare_claude_parser.add_argument(
        "--model-profile",
        choices=["auto", "coding", "configured", "conversation"],
        default=None,
        help="Model selection profile when Cloudflare model discovery is enabled",
    )
    cloudflare_claude_parser.add_argument(
        "--no-discover-models",
        action="store_true",
        help="Disable Cloudflare model discovery and use the configured model",
    )
    cloudflare_claude_parser.add_argument(
        "--env-file",
        default=".env",
        help="Environment file to load before startup",
    )
    cloudflare_claude_parser.add_argument("--timeout-seconds", type=int, default=None, help="Cloudflare request timeout")
    cloudflare_claude_parser.add_argument("--retry-attempts", type=int, default=None, help="Cloudflare transient retry attempts")
    cloudflare_claude_parser.add_argument("--retry-sleep-seconds", type=int, default=None, help="Default sleep between retries")
    cloudflare_claude_parser.add_argument(
        "--no-compact-prompts",
        action="store_true",
        help="Disable oversized tool-result compaction before forwarding prompts",
    )
    cloudflare_claude_parser.add_argument(
        "--max-tool-result-chars",
        type=int,
        default=None,
        help="Maximum characters to keep for each tool result when compaction is enabled",
    )


    # agent command
    agent_launch_parser = subparsers.add_parser("agent", help="Start agent boot, show instructions, or launch your configured AI agent")
    agent_launch_parser.add_argument(
        "agent_action",
        nargs="?",
        choices=["start", "instructions"],
        help="Run portable agent boot checks or print copy-paste instructions",
    )
    agent_launch_parser.add_argument("--dir", help="Target directory")
    agent_launch_parser.add_argument("--engine", help="Override CLI Engine (Claude Code, Antigravity, Codex, Ollama)")
    agent_launch_parser.add_argument("--model", help="Specify model (e.g., qwen2.5, claude-3-opus)")
    agent_launch_parser.add_argument("--ollama-launch-option", help="Ollama launch target (e.g., claude, codex)")
    agent_launch_parser.add_argument("--headless", action="store_true", help="Run headlessly using stdin piping (Antigravity only)")

    subparsers.add_parser("agent-instructions", help="Print copy-paste instructions for agents")

    # interview command
    interview_parser = subparsers.add_parser("interview", help="Launch an autonomous agent to model your domain")
    interview_parser.add_argument("--dir", help="Target directory")
    interview_parser.add_argument("--engine", help="Override CLI Engine (Claude Code, Antigravity, Codex, Ollama)")
    interview_parser.add_argument("--model", help="Specify model")
    interview_parser.add_argument("--ollama-launch-option", help="Ollama launch target (e.g., claude, codex)")
    interview_parser.add_argument("--headless", action="store_true", help="Run headlessly using stdin piping (Antigravity only)")

    # model command (One-shot headless modeling)
    model_parser = subparsers.add_parser("model", help="One-shot autonomous domain modeling using headless agent")
    model_parser.add_argument("description", help="Natural language description of the domain to model")
    model_parser.add_argument("--dir", help="Target directory")
    model_parser.add_argument("--engine", help="Override CLI Engine")
    model_parser.add_argument("--model", help="Optional engine model override")
    model_parser.add_argument("--append", action="store_true", help="Append to draft_schema.lds instead of printing only")
    model_parser.add_argument(
        "--max-repair-attempts",
        type=int,
        default=3,
        help="Maximum Gate feedback retries after the first invalid payload",
    )
    model_parser.add_argument(
        "--no-auto-repair",
        action="store_true",
        help="Disable automatic Gate feedback retries",
    )

    # cloud command
    cloud_parser = subparsers.add_parser("cloud", help="Entigram Cloud Managed Services")
    cloud_subparsers = cloud_parser.add_subparsers(dest="cloud_command", help="Cloud commands")
    
    login_parser = cloud_subparsers.add_parser("login", help="Login to Entigram Cloud")
    login_parser.add_argument(
        "--token",
        help="Deprecated: API token (visible in process arguments); prefer ENTIGRAM_TOKEN or the secure prompt",
    )
    
    sync_cloud_parser = cloud_subparsers.add_parser("sync", help="Synchronize local ledger with Entigram Cloud")
    sync_cloud_parser.add_argument("--dir", default=".", help="Target directory")
    sync_cloud_parser.add_argument("--endpoint", default="https://api.entigram.ai/v1", help="Cloud endpoint")

    # broker command
    identity_parser = subparsers.add_parser(
        "identity",
        help="Create or export a personal signing identity stored outside the workspace",
    )
    identity_subparsers = identity_parser.add_subparsers(dest="identity_command", required=True)
    identity_create_parser = identity_subparsers.add_parser("create", help="Create a personal Ed25519 identity key")
    identity_create_parser.add_argument("--signer", required=True, help="Stable personal signer ID")
    identity_create_parser.add_argument("--key", help="Private key path outside a workspace")
    identity_create_parser.add_argument("--name", default="default", help="Local key name used only for the default path")
    identity_create_parser.add_argument("--json", action="store_true", dest="json_output")
    identity_export_parser = identity_subparsers.add_parser("export", help="Export a public identity record; never exports the private key")
    identity_export_parser.add_argument("--signer", required=True, help="Stable personal signer ID")
    identity_export_parser.add_argument("--key", help="Private key path outside a workspace")
    identity_export_parser.add_argument("--name", default="default", help="Local key name used only for the default path")
    identity_export_parser.add_argument("--out", help="Optional path for the public JSON record")
    identity_export_parser.add_argument("--json", action="store_true", dest="json_output")
    identity_agent_create_parser = identity_subparsers.add_parser(
        "create-agent",
        help="Create a host-controlled agent signing key outside the workspace",
    )
    identity_agent_create_parser.add_argument("--agent", required=True, help="Stable workload agent ID")
    identity_agent_create_parser.add_argument("--runtime", required=True, help="Agent runtime, e.g. codex or claude_code")
    identity_agent_create_parser.add_argument("--key", help="Protected agent private-key path outside a workspace")
    identity_agent_create_parser.add_argument("--name", default="default", help="Local key name used only for the default path")
    identity_agent_create_parser.add_argument("--json", action="store_true", dest="json_output")
    identity_agent_export_parser = identity_subparsers.add_parser(
        "export-agent",
        help="Export a public agent record; never exports the protected private key",
    )
    identity_agent_export_parser.add_argument("--agent", required=True, help="Stable workload agent ID")
    identity_agent_export_parser.add_argument("--runtime", required=True, help="Agent runtime, e.g. codex or claude_code")
    identity_agent_export_parser.add_argument("--key", help="Protected agent private-key path outside a workspace")
    identity_agent_export_parser.add_argument("--name", default="default", help="Local key name used only for the default path")
    identity_agent_export_parser.add_argument("--out", help="Optional path for the public JSON record")
    identity_agent_export_parser.add_argument("--json", action="store_true", dest="json_output")

    trust_parser = subparsers.add_parser(
        "trust",
        help="Manage public project trust records without sharing private keys",
    )
    trust_parser.add_argument("--dir", default=".", help="Target workspace directory")
    trust_subparsers = trust_parser.add_subparsers(dest="trust_command", required=True)
    trust_setup_parser = trust_subparsers.add_parser(
        "setup", help="Create or reuse your local identity and initialize this workspace's trust registry"
    )
    trust_setup_parser.add_argument("--owner", required=True, help="Your signer ID, for example user:dnyabuti")
    trust_setup_parser.add_argument("--project", help="Stable project ID; defaults to the workspace directory name")
    trust_setup_parser.add_argument("--identity-key", help="Optional private-key path outside the workspace")
    trust_setup_parser.add_argument("--json", action="store_true", dest="json_output")
    trust_init_parser = trust_subparsers.add_parser("init", help="Initialize a public project trust registry")
    trust_init_parser.add_argument("--project", required=True, help="Stable project ID")
    trust_init_parser.add_argument("--owner", required=True, help="Initial owner signer ID")
    trust_init_parser.add_argument("--identity-key", help="Owner private key outside the workspace")
    trust_init_parser.add_argument("--role", action="append", default=["trust_admin", "recovery_admin", "authority_issuer"], help="Initial owner role; may be repeated")
    trust_init_parser.add_argument("--recovery-quorum", type=int, default=1, help="Independent recovery_admin approvals required")
    trust_init_parser.add_argument("--json", action="store_true", dest="json_output")
    trust_show_parser = trust_subparsers.add_parser("show", help="Show public trust configuration and key state")
    trust_show_parser.add_argument("--json", action="store_true", dest="json_output")
    trust_root_parser = trust_subparsers.add_parser(
        "root",
        help="Show the signed root fingerprint for out-of-band comparison before pinning",
    )
    trust_root_parser.add_argument("--json", action="store_true", dest="json_output")
    trust_pin_root_parser = trust_subparsers.add_parser(
        "pin-root",
        help="Pin the verified signed trust root outside the workspace on this host",
    )
    trust_pin_root_parser.add_argument(
        "--root-digest",
        required=True,
        help="Root digest independently confirmed with a trusted collaborator",
    )
    trust_pin_root_parser.add_argument("--json", action="store_true", dest="json_output")
    trust_add_parser = trust_subparsers.add_parser("add-signer", help="Add a collaborator public key after a trust-admin signature")
    trust_add_parser.add_argument("--signer", required=True, help="Collaborator signer ID")
    trust_add_parser.add_argument("--public-key", required=True, help="Collaborator public identity JSON inside the workspace")
    trust_add_parser.add_argument("--role", action="append", required=True, help="Collaborator role; may be repeated")
    trust_add_parser.add_argument("--authorized-by", required=True, help="Current trust-admin signer ID")
    trust_add_parser.add_argument("--identity-key", help="Trust-admin private key outside the workspace")
    trust_add_parser.add_argument("--json", action="store_true", dest="json_output")
    trust_rotate_parser = trust_subparsers.add_parser("rotate-key", help="Replace your active key with a new public key")
    trust_rotate_parser.add_argument("--signer", required=True, help="Signer whose key is rotating")
    trust_rotate_parser.add_argument("--public-key", required=True, help="New public identity JSON inside the workspace")
    trust_rotate_parser.add_argument("--identity-key", help="Current private key outside the workspace")
    trust_rotate_parser.add_argument("--json", action="store_true", dest="json_output")
    trust_recovery_request_parser = trust_subparsers.add_parser("recovery-request", help="Create a recovery request for a lost or compromised signer key")
    trust_recovery_request_parser.add_argument("--signer", required=True, help="Signer whose key is being recovered")
    trust_recovery_request_parser.add_argument("--public-key", required=True, help="Replacement public identity JSON inside the workspace")
    trust_recovery_request_parser.add_argument("--out", required=True, help="Recovery request JSON to write inside the workspace")
    trust_recovery_request_parser.add_argument("--json", action="store_true", dest="json_output")
    trust_approve_parser = trust_subparsers.add_parser("approve-change", help="Sign a trust change using your personal identity")
    trust_approve_parser.add_argument("--change", required=True, help="Trust change JSON inside the workspace")
    trust_approve_parser.add_argument("--signer", required=True, help="Approving signer ID")
    trust_approve_parser.add_argument("--identity-key", help="Approver private key outside the workspace")
    trust_approve_parser.add_argument("--out", required=True, help="Approval JSON to write inside the workspace")
    trust_approve_parser.add_argument("--json", action="store_true", dest="json_output")
    trust_apply_parser = trust_subparsers.add_parser("apply-change", help="Apply a signed trust change after quorum verification")
    trust_apply_parser.add_argument("--change", required=True, help="Trust change JSON inside the workspace")
    trust_apply_parser.add_argument("--approval", action="append", required=True, help="Signed approval JSON inside the workspace; may be repeated")
    trust_apply_parser.add_argument("--json", action="store_true", dest="json_output")
    trust_revoke_parser = trust_subparsers.add_parser("revoke-key", help="Revoke a compromised signer key after trust-admin approval")
    trust_revoke_parser.add_argument("--signer", required=True, help="Signer whose key is being revoked")
    trust_revoke_parser.add_argument("--key-id", required=True, help="Registered public key ID to revoke")
    trust_revoke_parser.add_argument("--authorized-by", required=True, help="Current trust-admin signer ID")
    trust_revoke_parser.add_argument("--identity-key", help="Trust-admin private key outside the workspace")
    trust_revoke_parser.add_argument("--json", action="store_true", dest="json_output")
    trust_revoke_grant_parser = trust_subparsers.add_parser(
        "revoke-grant",
        help="Project-wide revoke a grant using the issuing authority signer",
    )
    trust_revoke_grant_parser.add_argument("--grant-id", required=True, help="Shared authority grant ID to revoke")
    trust_revoke_grant_parser.add_argument(
        "--grant",
        required=True,
        help="The original signed authority grant JSON inside the workspace",
    )
    trust_revoke_grant_parser.add_argument("--issuer", required=True, help="Authority issuer who signed the grant")
    trust_revoke_grant_parser.add_argument("--identity-key", help="Issuing signer private key outside the workspace")
    trust_revoke_grant_parser.add_argument("--json", action="store_true", dest="json_output")
    trust_enroll_agent_parser = trust_subparsers.add_parser(
        "enroll-agent",
        help="Enroll a human-owned agent public key, runtime, and initial allowed version",
    )
    trust_enroll_agent_parser.add_argument("--agent", required=True, help="Workload agent ID to enroll")
    trust_enroll_agent_parser.add_argument("--owner", required=True, help="Enrolled human signer who owns this workload")
    trust_enroll_agent_parser.add_argument("--runtime", required=True, help="Runtime recorded for this workload")
    trust_enroll_agent_parser.add_argument("--version", required=True, help="Initial explicitly allowed runtime version")
    trust_enroll_agent_parser.add_argument("--public-key", required=True, help="Agent public identity JSON inside the workspace")
    trust_enroll_agent_parser.add_argument("--authorized-by", required=True, help="Current trust-admin signer ID")
    trust_enroll_agent_parser.add_argument("--identity-key", help="Trust-admin private key outside the workspace")
    trust_enroll_agent_parser.add_argument("--json", action="store_true", dest="json_output")
    trust_add_agent_version_parser = trust_subparsers.add_parser(
        "add-agent-version",
        help="Allow one additional exact version for an enrolled agent runtime",
    )
    trust_add_agent_version_parser.add_argument("--agent", required=True, help="Enrolled workload agent ID")
    trust_add_agent_version_parser.add_argument("--version", required=True, help="Exact additional version to allow")
    trust_add_agent_version_parser.add_argument("--authorized-by", required=True, help="Current trust-admin signer ID")
    trust_add_agent_version_parser.add_argument("--identity-key", help="Trust-admin private key outside the workspace")
    trust_add_agent_version_parser.add_argument("--json", action="store_true", dest="json_output")
    trust_remove_agent_version_parser = trust_subparsers.add_parser(
        "remove-agent-version",
        help="Remove a retired exact version from an enrolled agent runtime",
    )
    trust_remove_agent_version_parser.add_argument("--agent", required=True, help="Enrolled workload agent ID")
    trust_remove_agent_version_parser.add_argument("--version", required=True, help="Exact version to remove")
    trust_remove_agent_version_parser.add_argument("--authorized-by", required=True, help="Current trust-admin signer ID")
    trust_remove_agent_version_parser.add_argument("--identity-key", help="Trust-admin private key outside the workspace")
    trust_remove_agent_version_parser.add_argument("--json", action="store_true", dest="json_output")
    trust_rotate_agent_parser = trust_subparsers.add_parser(
        "rotate-agent-key",
        help="Retire an enrolled agent key and enroll a replacement after trust-admin approval",
    )
    trust_rotate_agent_parser.add_argument("--agent", required=True, help="Enrolled workload agent ID")
    trust_rotate_agent_parser.add_argument("--public-key", required=True, help="Replacement agent public identity JSON inside the workspace")
    trust_rotate_agent_parser.add_argument("--authorized-by", required=True, help="Current trust-admin signer ID")
    trust_rotate_agent_parser.add_argument("--identity-key", help="Trust-admin private key outside the workspace")
    trust_rotate_agent_parser.add_argument("--json", action="store_true", dest="json_output")
    trust_revoke_agent_parser = trust_subparsers.add_parser(
        "revoke-agent-key",
        help="Revoke a compromised enrolled agent key after trust-admin approval",
    )
    trust_revoke_agent_parser.add_argument("--agent", required=True, help="Enrolled workload agent ID")
    trust_revoke_agent_parser.add_argument("--key-id", required=True, help="Registered agent public key ID to revoke")
    trust_revoke_agent_parser.add_argument("--authorized-by", required=True, help="Current trust-admin signer ID")
    trust_revoke_agent_parser.add_argument("--identity-key", help="Trust-admin private key outside the workspace")
    trust_revoke_agent_parser.add_argument("--json", action="store_true", dest="json_output")

    history_parser = subparsers.add_parser("history", help="Show a compact Entigram provenance timeline")
    history_parser.add_argument("--dir", default=".", help="Target workspace directory")
    history_parser.add_argument("--limit", type=int, default=25, help="Maximum timeline events")
    history_parser.add_argument("--kind", choices=["action", "trust", "delivery", "resolution", "improvement", "conflict"], help="Filter a timeline event kind")
    history_parser.add_argument("--json", action="store_true", dest="json_output")
    provenance_parser = subparsers.add_parser("provenance", help="Show full evidence for one Entigram history event")
    provenance_parser.add_argument("--dir", default=".", help="Target workspace directory")
    provenance_parser.add_argument("--event", required=True, help="Timeline event ID from `etg history`")
    provenance_parser.add_argument("--json", action="store_true", dest="json_output")

    action_parser = subparsers.add_parser(
        "action",
        help="Define, authorize, and validate versioned consequential action contracts",
    )
    action_parser.add_argument("--dir", default=".", help="Target workspace directory")
    action_subparsers = action_parser.add_subparsers(dest="action_command", required=True)

    action_authority_parser = action_subparsers.add_parser(
        "init-authority",
        help="Create the local Ed25519 authority root for development action grants",
    )
    action_authority_parser.add_argument("--json", action="store_true", dest="json_output")

    action_grant_parser = action_subparsers.add_parser(
        "grant",
        help="Issue a local signed, scoped authority grant",
    )
    action_grant_parser.add_argument("--principal", required=True, help="Delegating principal identifier")
    action_grant_parser.add_argument("--agent", required=True, help="Authorized agent workload identifier")
    action_grant_parser.add_argument("--scope", action="append", required=True, help="Granted scope; may be repeated")
    action_grant_parser.add_argument("--expires-at", required=True, help="RFC 3339 expiration timestamp")
    action_grant_parser.add_argument("--id", dest="grant_id", help="Optional stable grant ID")
    action_grant_parser.add_argument("--audience", help="Optional action-contract audience")
    action_grant_parser.add_argument("--issuer", help="Trusted personal signer issuing the grant")
    action_grant_parser.add_argument("--identity-key", help="Personal issuer key outside the workspace when trust.yaml exists")
    action_grant_parser.add_argument("--out", help="Write grant JSON within the workspace")
    action_grant_parser.add_argument("--json", action="store_true", dest="json_output")

    action_approve_parser = action_subparsers.add_parser(
        "approve",
        help="Issue a signed local approval bound to one action request and evidence digest",
    )
    action_approve_parser.add_argument("--name", required=True, help="Action contract name")
    action_approve_parser.add_argument("--request", required=True, help="Action request JSON inside the workspace")
    action_approve_parser.add_argument("--approver", required=True, help="Approver identifier")
    action_approve_parser.add_argument("--role", required=True, help="Approver role required by the contract")
    action_approve_parser.add_argument("--expires-at", required=True, help="RFC 3339 expiration timestamp")
    action_approve_parser.add_argument("--identity-key", help="Personal approver key outside the workspace when trust.yaml exists")
    action_approve_parser.add_argument("--out", help="Write approval JSON within the workspace")
    action_approve_parser.add_argument("--json", action="store_true", dest="json_output")

    action_attest_parser = action_subparsers.add_parser(
        "attest",
        help="Sign an exact action request with an enrolled agent host key",
    )
    action_attest_parser.add_argument("--name", required=True, help="Action contract name")
    action_attest_parser.add_argument("--request", required=True, help="Action request JSON inside the workspace")
    action_attest_parser.add_argument("--agent", required=True, help="Enrolled workload agent ID")
    action_attest_parser.add_argument("--runtime", required=True, help="Enrolled agent runtime")
    action_attest_parser.add_argument("--version", required=True, help="Exact enrolled agent runtime version")
    action_attest_parser.add_argument("--expires-at", required=True, help="RFC 3339 expiration timestamp")
    action_attest_parser.add_argument("--nonce", help="Optional unique workload nonce")
    action_attest_parser.add_argument("--identity-key", help="Protected agent key outside the workspace")
    action_attest_parser.add_argument("--out", help="Write attestation JSON within the workspace")
    action_attest_parser.add_argument("--json", action="store_true", dest="json_output")
    action_evidence_attest_parser = action_subparsers.add_parser(
        "attest-evidence",
        help="Sign one evidence record with a trusted evidence-issuer identity",
    )
    action_evidence_attest_parser.add_argument("--request", required=True, help="Action request JSON inside the workspace")
    action_evidence_attest_parser.add_argument("--evidence", required=True, help="Evidence ID to attest")
    action_evidence_attest_parser.add_argument("--issuer", required=True, help="Trusted evidence issuer signer ID")
    action_evidence_attest_parser.add_argument("--source-kind", required=True, help="Evidence source kind, e.g. ci or target_api")
    action_evidence_attest_parser.add_argument("--source-uri", help="Optional immutable evidence or receipt location")
    action_evidence_attest_parser.add_argument("--identity-key", help="Evidence issuer private key outside the workspace")
    action_evidence_attest_parser.add_argument("--out", help="Write evidence attestation JSON within the workspace")
    action_evidence_attest_parser.add_argument("--json", action="store_true", dest="json_output")

    action_validate_parser = action_subparsers.add_parser(
        "validate",
        help="Evaluate an action contract without executing an external effect",
    )
    action_validate_parser.add_argument("--name", required=True, help="Action contract name")
    action_validate_parser.add_argument("--request", required=True, help="Action request JSON inside the workspace")
    action_validate_parser.add_argument("--grant", help="Signed authority grant JSON inside the workspace")
    action_validate_parser.add_argument("--approval", action="append", default=[], help="Signed approval JSON inside the workspace; may be repeated")
    action_validate_parser.add_argument("--agent-attestation", help="Signed enrolled-agent attestation JSON inside the workspace")
    action_validate_parser.add_argument("--evidence-attestation", action="append", default=[], help="Signed evidence attestation JSON inside the workspace; may be repeated")
    action_validate_parser.add_argument("--json", action="store_true", dest="json_output")
    action_patch_parser = action_subparsers.add_parser("inspect-patch", help="Inspect a pending Git patch for opt-in structural admission evidence")
    action_patch_parser.add_argument("--protected-path", action="append", default=[], help="Path prefix that must not be changed; may be repeated")
    action_patch_parser.add_argument("--json", action="store_true", dest="json_output")

    action_revoke_parser = action_subparsers.add_parser(
        "revoke",
        help="Durably revoke a local authority grant so future validations deny it",
    )
    action_revoke_parser.add_argument("--grant-id", required=True, help="Authority grant ID to revoke")
    action_revoke_parser.add_argument("--by", required=True, help="Principal recording the revocation")
    action_revoke_parser.add_argument("--reason", required=True, help="Why the grant is being revoked")
    action_revoke_parser.add_argument("--json", action="store_true", dest="json_output")

    action_decisions_parser = action_subparsers.add_parser(
        "decisions",
        help="List append-only action-admission decisions from the local ledger",
    )
    action_decisions_parser.add_argument("--name", help="Filter by action contract name")
    action_decisions_parser.add_argument("--request-id", help="Filter by action request ID")
    action_decisions_parser.add_argument("--limit", type=int, default=20, help="Maximum decisions to return")
    action_decisions_parser.add_argument("--json", action="store_true", dest="json_output")

    envelope_parser = subparsers.add_parser("task-envelope", help="Manage advisory task envelopes before agent execution")
    envelope_subparsers = envelope_parser.add_subparsers(dest="envelope_command", required=True)
    envelope_propose_parser = envelope_subparsers.add_parser("propose", help="Propose a new task envelope")
    envelope_propose_parser.add_argument("--dir", default=".", help="Workspace directory")
    envelope_propose_parser.add_argument("--intent", required=True, help="Task intent")
    envelope_propose_parser.add_argument("--entities", nargs="+", default=[], help="Proposed entities and relationships")
    envelope_propose_parser.add_argument("--invariants", nargs="+", default=[], help="Invariants and expectations")
    envelope_propose_parser.add_argument("--paths", nargs="+", default=[], help="Affected paths")
    envelope_propose_parser.add_argument("--commands", nargs="+", default=[], help="Validation commands")
    envelope_propose_parser.add_argument("--uncertainty", nargs="+", default=[], help="Uncertainty and unknowns")
    envelope_propose_parser.add_argument("--agent", default="agent", help="Agent proposing the task envelope")
    envelope_propose_parser.add_argument("--json", action="store_true", dest="json_output")
    envelope_accept_parser = envelope_subparsers.add_parser("accept", help="Accept a proposed task envelope")
    envelope_accept_parser.add_argument("--dir", default=".", help="Workspace directory")
    envelope_accept_parser.add_argument("--id", required=True, help="Task envelope ID")
    envelope_accept_parser.add_argument("--by", default="operator", help="Approver ID")
    envelope_accept_parser.add_argument("--json", action="store_true", dest="json_output")
    envelope_authorize_parser = envelope_subparsers.add_parser("authorize", help="Verify if an envelope authorizes execution")
    envelope_authorize_parser.add_argument("--dir", default=".", help="Workspace directory")
    envelope_authorize_parser.add_argument("--id", required=True, help="Task envelope ID")
    envelope_authorize_parser.add_argument("--json", action="store_true", dest="json_output")

    broker_parser = subparsers.add_parser("broker", help="Agent orchestration broker")
    broker_subparsers = broker_parser.add_subparsers(dest="broker_command", help="Broker commands")
    broker_parser.add_argument("--dir", default=".", help="Target directory")

    decide_parser = broker_subparsers.add_parser("decide", help="Record a proposed decision")
    decide_parser.add_argument("--id", required=True, help="Conflict ID")
    decide_parser.add_argument("--type", required=True, help="Entity Type")
    decide_parser.add_argument("--state", required=True, help="Resolved State")
    decide_parser.add_argument("--rationale", required=True, help="Rationale")
    decide_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    conflict_parser = broker_subparsers.add_parser("conflict", help="Report a contradiction")
    conflict_parser.add_argument("--id", required=True, help="Conflict ID")
    conflict_parser.add_argument("--type", required=True, help="Entity Type")
    conflict_parser.add_argument("--states", required=True, help="Proposed States (JSON)")
    conflict_parser.add_argument("--agent", required=True, help="Agent ID")
    conflict_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    check_parser = broker_subparsers.add_parser("check", help="Check for an existing decision")
    check_parser.add_argument("--id", required=True, help="Conflict ID")

    broker_subparsers.add_parser("conflicts", help="List all pending conflicts")
    broker_subparsers.add_parser("resolutions", help="List all settled resolutions")
    broker_subparsers.add_parser("validate", help="Validate current Schema model")

    agent_register_parser = broker_subparsers.add_parser(
        "agent-register",
        help="Register or update an agent capability profile",
    )
    agent_register_parser.add_argument("--agent", required=True, help="Stable agent ID")
    agent_register_parser.add_argument("--class", dest="agent_class", help="Agent class, e.g. strong, continuation, read-only")
    agent_register_parser.add_argument("--provider", help="Provider or runtime")
    agent_register_parser.add_argument("--model", help="Underlying model")
    agent_register_parser.add_argument("--score", type=float, default=0.5, help="Observed reliability score from 0.0 to 1.0")
    agent_register_parser.add_argument(
        "--capability",
        action="append",
        default=[],
        help="Task-specific score in TASK_TYPE=SCORE form; may be repeated",
    )
    agent_register_parser.add_argument("--allow", action="append", default=[], help="Allowed task classes or risk levels")
    agent_register_parser.add_argument("--restrict", action="append", default=[], help="Restricted task classes or risk levels")
    agent_register_parser.add_argument("--notes", help="Operator notes")
    agent_register_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    agent_list_parser = broker_subparsers.add_parser(
        "agent-list",
        help="List registered agents and capability scores",
    )
    agent_list_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    reviewer_create_parser = broker_subparsers.add_parser(
        "reviewer-create", help="Record a locally confirmed, read-only reviewer persona"
    )
    reviewer_create_parser.add_argument("--id", required=True, help="Stable reviewer persona ID")
    reviewer_create_parser.add_argument("--name", default="", help="Human-readable reviewer name")
    reviewer_create_parser.add_argument("--runtime", default="", help="Codex, Antigravity, or Claude")
    reviewer_create_parser.add_argument("--context", default="", help="Role focus and boundaries")
    reviewer_create_parser.add_argument("--requested-by", required=True, help="Agent or user proposing the reviewer")
    reviewer_create_parser.add_argument("--approved-by", default="", help="Local user principal recording confirmation")
    reviewer_create_parser.add_argument("--json", action="store_true", dest="json_output")

    task_enqueue_parser = broker_subparsers.add_parser(
        "task-enqueue",
        help="Persist a task for capability-gated assignment",
    )
    task_enqueue_parser.add_argument("--id", required=True, help="Stable task ID")
    task_enqueue_parser.add_argument("--title", required=True, help="Human-readable task title")
    task_enqueue_parser.add_argument("--type", required=True, dest="task_type", help="Task type, e.g. tests, docs, terraform")
    task_enqueue_parser.add_argument(
        "--risk",
        default="low_risk",
        choices=["read_only", "low_risk", "medium_risk", "high_risk", "critical"],
        help="Risk level for assignment gating",
    )
    task_enqueue_parser.add_argument("--required-score", type=float, help="Minimum capability score override")
    task_enqueue_parser.add_argument("--details", help="JSON details to persist with the task")
    task_enqueue_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    task_request_parser = broker_subparsers.add_parser(
        "task-request",
        help="Create an idempotent scoped task request without launching an agent",
    )
    task_request_parser.add_argument("--id", required=True, help="Stable task ID")
    task_request_parser.add_argument("--entity", required=True, help="Entity boundary, e.g. entigram-ai or household")
    task_request_parser.add_argument("--workspace", required=True, help="Governed target workspace ID")
    task_request_parser.add_argument("--requested-by", required=True, help="Human or enrolled agent principal")
    task_request_parser.add_argument("--idempotency-key", required=True, help="Stable key that prevents duplicate work")
    task_request_parser.add_argument("--title", required=True, help="Human-readable task title")
    task_request_parser.add_argument("--type", required=True, dest="task_type", help="Task type, e.g. tests, docs, terraform")
    task_request_parser.add_argument("--agent", help="Optional required target agent")
    task_request_parser.add_argument("--risk", default="low_risk", choices=["read_only", "low_risk", "medium_risk", "high_risk", "critical"])
    task_request_parser.add_argument("--required-score", type=float, help="Minimum capability score override")
    task_request_parser.add_argument("--details", help="Structured JSON metadata; never raw prompt or email content")
    task_request_parser.add_argument("--approval", default="NotRequired", choices=["NotRequired", "Pending", "Approved", "Denied"])
    task_request_parser.add_argument("--action-contract", help="Optional governed action contract reference")
    task_request_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    task_session_parser = broker_subparsers.add_parser("task-session", help="Register or refresh a workspace-local agent session")
    task_session_parser.add_argument("--id", required=True, help="Stable live session ID")
    task_session_parser.add_argument("--agent", required=True, help="Registered agent ID")
    task_session_parser.add_argument("--workspace", required=True, help="Workspace ID used by its local task ledger")
    task_session_parser.add_argument("--json", action="store_true", dest="json_output")

    task_inbox_parser = broker_subparsers.add_parser("task-inbox", help="Poll work offered to one active session")
    task_inbox_parser.add_argument("--session", required=True, help="Registered session ID")
    task_inbox_parser.add_argument("--watch", action="store_true", help="Keep polling until interrupted")
    task_inbox_parser.add_argument("--interval", type=float, default=10.0, help="Polling interval in seconds (minimum 5)")
    task_inbox_parser.add_argument("--json", action="store_true", dest="json_output")

    task_handoff_parser = broker_subparsers.add_parser("task-handoff", help="Offer one held task to another live session")
    task_handoff_parser.add_argument("--id", required=True, help="Task ID")
    task_handoff_parser.add_argument("--from-agent", required=True)
    task_handoff_parser.add_argument("--from-session", required=True)
    task_handoff_parser.add_argument("--to-agent", required=True)
    task_handoff_parser.add_argument("--to-session", required=True)
    task_handoff_parser.add_argument("--summary", required=True, help="Bounded handoff checkpoint")
    task_handoff_parser.add_argument("--json", action="store_true", dest="json_output")

    task_assign_parser = broker_subparsers.add_parser(
        "task-assign",
        help="Assign a task to an agent only if capability gates pass",
    )
    task_assign_parser.add_argument("--id", required=True, help="Task ID")
    task_assign_parser.add_argument("--agent", required=True, help="Agent ID")
    task_assign_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    task_claim_parser = broker_subparsers.add_parser("task-claim", help="Atomically lease a ready task to an eligible agent")
    task_claim_parser.add_argument("--id", required=True, help="Task ID")
    task_claim_parser.add_argument("--agent", required=True, help="Registered agent ID")
    task_claim_parser.add_argument("--session", help="Claim as this registered live session")
    task_claim_parser.add_argument("--lease-seconds", type=int, default=300, help="Lease duration from 30 to 3600 seconds")
    task_claim_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    task_heartbeat_parser = broker_subparsers.add_parser("task-heartbeat", help="Renew an active task lease")
    task_heartbeat_parser.add_argument("--id", required=True, help="Task ID")
    task_heartbeat_parser.add_argument("--agent", required=True, help="Claiming agent ID")
    task_heartbeat_parser.add_argument("--session", help="Session that owns the claim")
    task_heartbeat_parser.add_argument("--lease-seconds", type=int, default=300, help="Lease duration from 30 to 3600 seconds")
    task_heartbeat_parser.add_argument("--summary", default="", help="Safe progress summary")
    task_heartbeat_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    task_complete_parser = broker_subparsers.add_parser("task-complete", help="Record completion of a claimed task")
    task_complete_parser.add_argument("--id", required=True, help="Task ID")
    task_complete_parser.add_argument("--agent", required=True, help="Claiming agent ID")
    task_complete_parser.add_argument("--session", help="Session that owns the claim")
    task_complete_parser.add_argument("--summary", required=True, help="Safe result summary")
    task_complete_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    task_fail_parser = broker_subparsers.add_parser("task-fail", help="Record a claimed task failure")
    task_fail_parser.add_argument("--id", required=True, help="Task ID")
    task_fail_parser.add_argument("--agent", required=True, help="Claiming agent ID")
    task_fail_parser.add_argument("--session", help="Session that owns the claim")
    task_fail_parser.add_argument("--summary", required=True, help="Safe failure summary")
    task_fail_parser.add_argument("--retryable", action="store_true", help="Return the task to Queued without auto-dispatch")
    task_fail_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    task_review_parser = broker_subparsers.add_parser("task-review", help="Escalate a task to operator review without executing it")
    task_review_parser.add_argument("--id", required=True, help="Task ID")
    task_review_parser.add_argument("--actor", required=True, help="Agent or human escalating the review")
    task_review_parser.add_argument("--summary", required=True, help="Safe explanation of the policy or evidence conflict")
    task_review_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    task_approve_parser = broker_subparsers.add_parser("task-approve", help="Sign and record a trusted task approval without dispatching work")
    task_approve_parser.add_argument("--id", required=True, help="Task ID")
    task_approve_parser.add_argument("--signer", required=True, help="Trusted human signer, e.g. user:founder")
    task_approve_parser.add_argument("--identity-key", help="Optional path to the signer's private key outside this workspace")
    task_approve_parser.add_argument("--summary", required=True, help="Safe approval note")
    task_approve_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    task_dismiss_parser = broker_subparsers.add_parser("task-dismiss", help="Close obsolete work with an auditable operator reason")
    task_dismiss_parser.add_argument("--id", required=True, help="Task ID")
    task_dismiss_parser.add_argument("--actor", required=True, help="Operator or agent closing the task")
    task_dismiss_parser.add_argument("--summary", required=True, help="Why this work is no longer needed")
    task_dismiss_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    task_events_parser = broker_subparsers.add_parser("task-events", help="List the immutable lifecycle events for one task")
    task_events_parser.add_argument("--id", required=True, help="Task ID")
    task_events_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    task_list_parser = broker_subparsers.add_parser(
        "task-list",
        help="List queued and assigned agent tasks",
    )
    task_list_parser.add_argument("--status", help="Filter by task status")
    task_list_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    task_recover_parser = broker_subparsers.add_parser(
        "task-recover-expired", help="Return expired leased work to the queue with its checkpoints intact",
    )
    task_recover_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    task_dispatch_parser = broker_subparsers.add_parser(
        "task-dispatch",
        help="Claim and run assigned local-agent tasks from the governed ledger",
    )
    task_dispatch_parser.add_argument(
        "--agent", help="Only dispatch work assigned to this registered local agent"
    )
    task_dispatch_parser.add_argument(
        "--workspace-root",
        help="Host workspace root; task workspace IDs are resolved beneath it (defaults to --dir)",
    )
    task_dispatch_parser.add_argument(
        "--watch", action="store_true", help="Keep polling the ledger until interrupted"
    )
    task_dispatch_parser.add_argument(
        "--interval", type=float, default=10.0, help="Polling interval in seconds (minimum 5)"
    )
    task_dispatch_parser.add_argument("--json", action="store_true", dest="json_output")

    hibernate_parser = broker_subparsers.add_parser(
        "hibernate",
        help="Persist a low-token checkpoint for external scheduler resume",
    )
    hibernate_parser.add_argument("--agent", required=True, help="Agent ID")
    hibernate_parser.add_argument("--run-id", help="Current run/session ID")
    hibernate_parser.add_argument("--remaining-tokens", type=int, help="Observed remaining token budget")
    hibernate_parser.add_argument("--threshold", type=int, dest="token_threshold", help="Token threshold that triggered hibernation")
    hibernate_parser.add_argument("--refresh-window-end", help="Refresh window end timestamp")
    hibernate_parser.add_argument("--resume-after", help="Earliest timestamp an external scheduler should resume")
    hibernate_parser.add_argument("--summary", required=True, help="Durable checkpoint summary")
    hibernate_parser.add_argument("--next-action", required=True, help="Exact next action after resume")
    hibernate_parser.add_argument("--pending-task", action="append", default=[], help="Pending task ID; may be repeated")
    hibernate_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    resume_parser = broker_subparsers.add_parser(
        "resume",
        help="Show the latest hibernated checkpoint to resume",
    )
    resume_parser.add_argument("--agent", help="Filter by agent ID")
    resume_parser.add_argument("--mark-resumed", action="store_true", help="Mark the returned checkpoint as resumed")
    resume_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    preflight_parser = broker_subparsers.add_parser(
        "preflight",
        help="Show file risk, impact, and required governance steps before editing",
    )
    preflight_parser.add_argument("--file", required=True, help="Path intended for change")
    preflight_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    commission_parser = broker_subparsers.add_parser(
        "commission",
        aliases=["commissioner"],
        help="Run the Commissioner pre-handoff expectation checklist",
    )
    commission_parser.add_argument(
        "--proof",
        action="append",
        default=[],
        help="Proof text or artifact reference that satisfies a validation_check",
    )
    commission_parser.add_argument("--json", action="store_true", dest="json_output", help="Print checklist as JSON")
    commission_parser.add_argument("--agent", help="Agent ID to attribute evidence to")
    commission_parser.add_argument(
        "--blocked",
        action="append",
        default=[],
        metavar="CHECK",
        help="Mark a validation_check as Blocked (infra failure, not a proof gap)",
    )

    guard_parser = broker_subparsers.add_parser(
        "guard",
        aliases=["verify"],
        help="Run the out-of-the-box expectation guard before agent handoff",
    )
    guard_parser.add_argument(
        "--expectation",
        help="Filter to a specific expectation name",
    )
    guard_parser.add_argument(
        "--proof",
        action="append",
        default=[],
        help="Proof text or artifact reference",
    )
    guard_parser.add_argument(
        "--blocked",
        action="append",
        default=[],
        metavar="CHECK",
        help="Mark a validation_check as Blocked",
    )
    guard_parser.add_argument(
        "--no-run",
        action="store_true",
        help="Do not execute missing validation_check commands; only inspect recorded/provided proof",
    )
    guard_parser.add_argument(
        "--timeout",
        type=int,
        default=120,
        help="Seconds before a validation_check command times out",
    )
    guard_parser.add_argument("--agent", help="Agent ID to attribute evidence to")
    guard_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    deliver_parser = broker_subparsers.add_parser(
        "deliver",
        help="Run commissioner + write a delivery snapshot (deterministic handoff gate)",
    )
    deliver_parser.add_argument(
        "--expectation",
        help="Filter to a specific expectation name",
    )
    deliver_parser.add_argument(
        "--proof",
        action="append",
        default=[],
        help="Proof text or artifact reference",
    )
    deliver_parser.add_argument(
        "--artifact",
        action="append",
        default=[],
        help="Local artifact path to hash and attach to the delivery snapshot",
    )
    deliver_parser.add_argument(
        "--artifact-role",
        default="delivery_artifact",
        help="Role to apply to --artifact entries",
    )
    deliver_parser.add_argument(
        "--blocked",
        action="append",
        default=[],
        metavar="CHECK",
        help="Mark a validation_check as Blocked",
    )
    deliver_parser.add_argument("--agent", help="Agent ID to attribute this delivery to")
    deliver_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    status_parser = broker_subparsers.add_parser(
        "status",
        aliases=["diff"],
        help="Compare current expectations and artifacts against the latest delivery snapshot",
    )
    status_parser.add_argument(
        "--artifact",
        action="append",
        default=[],
        help="Local artifact path expected to be included in the delivery anchor",
    )
    status_parser.add_argument(
        "--artifact-role",
        default="delivery_artifact",
        help="Role to apply to --artifact entries",
    )
    status_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")
    status_parser.add_argument(
        "--read-only",
        action="store_true",
        help="Inspect an existing ledger without creating SQLite sidecars or updating the workspace baseline",
    )

    audit_parser = broker_subparsers.add_parser(
        "export-audit",
        help="Export a tamper-evident JSON audit bundle for the current workspace",
    )
    audit_parser.add_argument("--out", help="Output path for the audit bundle JSON")
    audit_parser.add_argument(
        "--signing-key",
        help="Path to an Ed25519 private key. Defaults to .etg/audit_ed25519_private.pem",
    )
    audit_parser.add_argument("--json", action="store_true", dest="json_output", help="Print full bundle as JSON")

    resolve_parser = broker_subparsers.add_parser(
        "resolve",
        help="Run missing proof commands and record evidence (exit commissioner blocked state)",
    )
    resolve_parser.add_argument(
        "--run-missing-proofs",
        action="store_true",
        help="Attempt to run all validation_check commands and record the outcomes",
    )
    resolve_parser.add_argument("--agent", help="Agent ID to attribute evidence to")
    resolve_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    handoff_parser = broker_subparsers.add_parser(
        "handoff",
        help="Verify Warden integrity, run guard, refresh lock, deliver, and report status",
    )
    handoff_parser.add_argument(
        "--proof",
        action="append",
        default=[],
        help="Proof text or artifact reference",
    )
    handoff_parser.add_argument(
        "--blocked",
        action="append",
        default=[],
        metavar="CHECK",
        help="Mark a validation_check as Blocked",
    )
    handoff_parser.add_argument(
        "--artifact",
        action="append",
        default=[],
        help="Local artifact path to hash and attach to the delivery snapshot",
    )
    handoff_parser.add_argument(
        "--artifact-role",
        default="delivery_artifact",
        help="Role to apply to --artifact entries",
    )
    handoff_parser.add_argument("--agent", help="Agent ID to attribute evidence to")
    handoff_parser.add_argument(
        "--accept-contract-change",
        action="store_true",
        help="Explicitly authorize handoff to lock a contract changed after `warden unlock`",
    )
    handoff_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    recommission_parser = broker_subparsers.add_parser(
        "recommission",
        help="Recompute governed fingerprints and create a current delivery snapshot",
    )
    recommission_parser.add_argument(
        "--accept-contract-change",
        action="store_true",
        help="Explicitly authorize the current contract as the new governed baseline",
    )
    recommission_parser.add_argument(
        "--proof",
        action="append",
        default=[],
        help="Proof text or artifact reference",
    )
    recommission_parser.add_argument("--blocked", action="append", default=[], metavar="CHECK")
    recommission_parser.add_argument("--artifact", action="append", default=[])
    recommission_parser.add_argument("--artifact-role", default="delivery_artifact")
    recommission_parser.add_argument("--agent", help="Agent ID to attribute evidence to")
    recommission_parser.add_argument("--json", action="store_true", dest="json_output", help="Print result as JSON")

    add_package_parser = broker_subparsers.add_parser("add-package", help="Add a package to the manifest")
    add_package_parser.add_argument("--name", required=True, help="Package name")

    broker_subparsers.add_parser("sense", help="Scan active domains for contradictions")
    broker_subparsers.add_parser("sync", help="Propagate human resolutions to domain states")

    safety = subparsers.add_parser("safety", help="Inspect verified outcomes and review restrictive safety rules")
    safety.add_argument("--dir", default=".")
    safety.set_defaults(json_output=True)
    safety_commands = safety.add_subparsers(dest="safety_command", required=True)
    safety_commands.add_parser("status", help="List findings and active restrictions")
    stop = safety_commands.add_parser("suspend", help="Hold governed writes until independently reviewed")
    stop.add_argument("--reason", required=True)
    inspect_case = safety_commands.add_parser("inspect", help="Inspect a recorded execution without raw data")
    inspect_case.add_argument("execution")
    proposal = safety_commands.add_parser("propose", help="Replay a deny-only rule against historical observations")
    proposal.add_argument("execution")
    proposal.add_argument("--step", type=int, required=True)
    proposal.add_argument("--by", required=True)
    request = safety_commands.add_parser("request", help="Prepare an exact, short-lived review request")
    request.add_argument("subject")
    request.add_argument("--decision", required=True, choices=["activate", "retire", "reject", "acknowledge", "resume"])
    request.add_argument("--reason", required=True)
    sign = safety_commands.add_parser("sign", help="Sign a reviewed request with a protected personal key")
    sign.add_argument("--request", required=True)
    sign.add_argument("--signer", required=True)
    sign.add_argument("--key")
    apply_review = safety_commands.add_parser("apply", help="Verify and apply a signed decision")
    apply_review.add_argument("--assertion", required=True)

    # improve command (improvement proposal lifecycle)
    improve_parser = subparsers.add_parser("improve", help="Manage Entigram improvement proposals")
    improve_subparsers = improve_parser.add_subparsers(dest="improve_command", help="Improve commands")
    improve_parser.add_argument("--dir", default=".", help="Target directory")

    propose_parser = improve_subparsers.add_parser("propose", help="Record a new improvement proposal")
    propose_parser.add_argument("--title", required=True, help="Short title for the proposal")
    propose_parser.add_argument("--model", required=True, help="Affected model or entity name")
    propose_parser.add_argument("--rationale", required=True, help="Why this improvement is needed")
    propose_parser.add_argument("--change", required=True, help="Proposed change description (plain text or JSON)")
    propose_parser.add_argument("--benefit", help="Expected benefit")
    propose_parser.add_argument("--by", help="Agent or author ID")
    propose_parser.add_argument(
        "--status",
        default="Proposed",
        help="Lifecycle status: Proposed (default), Reviewed, Implemented, Rejected",
    )

    list_proposals_parser = improve_subparsers.add_parser("list", help="List improvement proposals")
    list_proposals_parser.add_argument(
        "--status",
        default=None,
        help="Filter by lifecycle status (Proposed, Reviewed, Implemented, Rejected)",
    )
    list_proposals_parser.add_argument("--json", action="store_true", dest="json_output", help="Output as JSON")

    # learn command (Entigram_Lesson operational path)
    learn_parser = subparsers.add_parser("learn", help="Record and retrieve reusable lessons from deliveries")
    learn_subparsers = learn_parser.add_subparsers(dest="learn_command", help="Learn commands")
    learn_parser.add_argument("--dir", default=".", help="Target directory")

    learn_record_parser = learn_subparsers.add_parser("record", help="Persist a new lesson to the ledger")
    learn_record_parser.add_argument("--lesson", required=True, help="The lesson learned (plain language)")
    learn_record_parser.add_argument("--task", help="Source task or session context")
    learn_record_parser.add_argument("--rule", help="Reusable rule derived from the lesson")
    learn_record_parser.add_argument("--confidence", type=float, default=1.0, help="Confidence 0.0-1.0 (default 1.0)")
    learn_record_parser.add_argument("--by", help="Agent ID")

    learn_list_parser = learn_subparsers.add_parser("list", help="List recorded lessons")
    learn_list_parser.add_argument("--status", default=None, help="Filter by lifecycle (Active, Archived)")
    learn_list_parser.add_argument("--json", action="store_true", dest="json_output", help="Output as JSON")

    # hydrate / boot command
    hydrate_parser = subparsers.add_parser("hydrate", help="Deterministic boot sequence to align LLM state vector")
    hydrate_parser.add_argument("--dir", help="Target directory (defaults to current directory)")
    hydrate_parser.add_argument("--compact", action="store_true", help="Minimize whitespace for extreme token efficiency")
    hydrate_parser.add_argument("--full", action="store_true", help="Include the full schema, ledger, and delivery state vector")
    hydrate_parser.add_argument("--agent", help="Operating agent when host detection is unavailable")
    hydrate_parser.add_argument("--out", help="Save the hydration vector to a file instead of printing")

    boot_parser = subparsers.add_parser("boot", help="Alias for 'hydrate'")
    boot_parser.add_argument("--dir", help="Target directory (defaults to current directory)")
    boot_parser.add_argument("--compact", action="store_true", help="Minimize whitespace for extreme token efficiency")
    boot_parser.add_argument("--full", action="store_true", help="Include the full schema, ledger, and delivery state vector")
    boot_parser.add_argument("--agent", help="Operating agent when host detection is unavailable")
    boot_parser.add_argument("--out", help="Save the hydration vector to a file instead of printing")

    align_parser = broker_subparsers.add_parser("align", help="Authorize semantic alignment")
    align_parser.add_argument("--src_dom", required=True)
    align_parser.add_argument("--tgt_dom", required=True)
    align_parser.add_argument("--src_con", required=True)
    align_parser.add_argument("--tgt_con", required=True)
    align_parser.add_argument("--conf", type=float, default=1.0)
    align_parser.add_argument("--rat", required=True)
    align_parser.add_argument("--reviewer", default="EntigramBroker", help="Reviewer authorizing the alignment")
    align_parser.add_argument("--evidence", help="Local evidence artifact or external evidence reference")

    synonym_parser = broker_subparsers.add_parser("synonym", help="Manage persistent synonyms for semantic reconciliation")
    synonym_parser.add_argument("--add", help="Add a synonym pair (format: 'term,synonym')")
    synonym_parser.add_argument("--conf", type=float, default=1.0, help="Confidence score")
    synonym_parser.add_argument("--list", action="store_true", help="List all synonyms")

    export_align_parser = broker_subparsers.add_parser("export-alignments", help="Export alignments to EXMO Align API format")
    export_align_parser.add_argument("--domain", help="Filter by source domain")

    import_align_parser = broker_subparsers.add_parser("import-alignments", help="Import alignments from EXMO Align API XML file")
    import_align_parser.add_argument("--file", required=True, help="Path to XML file")

    negotiate_parser = broker_subparsers.add_parser("negotiate", help="Propose alignments between two Schema files")
    negotiate_parser.add_argument("--src", required=True, help="Source Schema file")
    negotiate_parser.add_argument("--tgt", required=True, help="Target Schema file")
    negotiate_parser.add_argument("--threshold", type=float, default=0.6, help="Confidence threshold")

    negotiate_auto_parser = broker_subparsers.add_parser("negotiate-auto", help="Record high-confidence alignment proposals")
    negotiate_auto_parser.add_argument("--src", required=True, help="Source Schema file")
    negotiate_auto_parser.add_argument("--tgt", required=True, help="Target Schema file")
    negotiate_auto_parser.add_argument("--src_dom", required=True, help="Source Domain Name")
    negotiate_auto_parser.add_argument("--tgt_dom", required=True, help="Target Domain Name")
    negotiate_auto_parser.add_argument("--threshold", type=float, default=0.8, help="Proposal confidence threshold")

    scan_parser = broker_subparsers.add_parser(
        "scan",
        help="Run Sentinel's limited package and schema policy checks",
    )
    scan_parser.add_argument("--package", help="Specific package to scan (scans all if omitted)")

    bypass_parser = broker_subparsers.add_parser("bypass", help="Authorize a bypass for a Sentinel vulnerability (Custom Packages Only)")
    bypass_parser.add_argument("--package", required=True, help="Target package name")
    bypass_parser.add_argument("--id", required=True, help="Vulnerability ID (e.g., SNTNL-CUST-001)")
    bypass_parser.add_argument("--rationale", required=True, help="Reason for bypass")

    suppress_parser = broker_subparsers.add_parser(
        "suppress",
        help="Suppress one exact, reviewed Sentinel finding occurrence",
    )
    suppress_parser.add_argument("--package", required=True, help="Target package name")
    suppress_parser.add_argument("--id", required=True, help="Vulnerability ID")
    suppress_parser.add_argument("--fingerprint", required=True, help="Exact finding fingerprint from broker scan")
    suppress_parser.add_argument("--rationale", required=True, help="False-positive or accepted-risk rationale")
    suppress_parser.add_argument("--by", required=True, help="Person authorizing the suppression")
    suppress_parser.add_argument("--expires", help="Optional expiration date in YYYY-MM-DD format")

    mesh_parser = broker_subparsers.add_parser("mesh", help="Automate multi-partner ingestion and alignment")
    mesh_parser.add_argument("--data", required=True, help="Directory containing partner CSV/JSON files")
    mesh_parser.add_argument("--threshold", type=float, default=0.8, help="Auto-alignment confidence threshold")

    impact_parser = broker_subparsers.add_parser("impact", help="Change Impact Analysis")
    impact_parser.add_argument("--file", required=True, help="Path to changed file")

    args = parser.parse_args()

    if args.command and not _paused_command_allowed(args):
        from entigram.workspace_lifecycle import is_workspace_paused, paused_error

        target_dir = _resolve_workspace_dir(getattr(args, "dir", None))
        if is_workspace_paused(target_dir):
            payload = paused_error()
            if getattr(args, "json_output", False):
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                print("Entigram workspace governance is paused.")
                print("Run `etg resume` before using this command.")
            sys.exit(2)

    if not args.command:
        parser.print_help()
    elif hasattr(args, 'func'):
        args.func(args)
    elif args.command == "antigravity-hook":
        from entigram.antigravity_hooks import handle_antigravity_hook

        try:
            raw_payload = sys.stdin.read()
            payload = json.loads(raw_payload) if raw_payload.strip() else {}
        except (OSError, ValueError):
            payload = {}
        workspace = _resolve_workspace_dir(args.dir)
        result = handle_antigravity_hook(
            workspace,
            args.event,
            payload,
        )
        if args.event == "pre-invocation" and isinstance(payload, dict) and result.get("decision") != "deny":
            notice = _agent_task_hook_notice(workspace, "antigravity", payload)
            if notice:
                result.setdefault("injectSteps", []).append({"ephemeralMessage": notice})
        print(json.dumps(result, sort_keys=True))
    elif args.command == "agent-hook":
        from entigram.agent_hooks import handle_agent_hook

        try:
            raw_payload = sys.stdin.read()
            payload = json.loads(raw_payload) if raw_payload.strip() else {}
        except (OSError, ValueError):
            payload = {}
        workspace = _resolve_workspace_dir(args.dir)
        result = handle_agent_hook(
            workspace,
            runtime=args.runtime,
            event=args.event,
            payload=payload,
        )
        if args.event in {"session-start", "post-tool-use"} and isinstance(payload, dict) and result.get("decision") != "deny":
            notice = _agent_task_hook_notice(workspace, args.runtime, payload)
            if notice:
                hook_output = result.setdefault("hookSpecificOutput", {
                    "hookEventName": "SessionStart" if args.event == "session-start" else "PostToolUse",
                    "additionalContext": "",
                })
                hook_output["additionalContext"] = (
                    str(hook_output.get("additionalContext") or "") + "\n\n" + notice
                ).strip()
        print(json.dumps(result, sort_keys=True))
    elif args.command == "agent-hooks":
        from entigram.agent_hooks import agent_hook_status, install_agent_hooks
        from entigram.workspace_lifecycle import (
            WorkspaceLifecycleError,
            active_agent_adapter_status,
        )

        try:
            target_path = _resolve_workspace_dir(args.dir)
            if args.agent_hooks_command == "install":
                result = install_agent_hooks(target_path, engine=args.engine)
            elif args.agent_hooks_command == "status":
                result = agent_hook_status(target_path)
            else:
                print("Use `etg agent-hooks install` or `etg agent-hooks status`.")
                sys.exit(2)
            result["workspace_agent_enforcement"] = active_agent_adapter_status(target_path)
        except WorkspaceLifecycleError as exc:
            _emit_lifecycle_error(exc, json_output=getattr(args, "json_output", False))
            sys.exit(1)
        if getattr(args, "json_output", False):
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            print("Entigram agent lifecycle adapters")
            for runtime, details in result.get("runtimes", {}).items():
                installed = details.get("installed") if isinstance(details, dict) else details
                print(f"  - {runtime}: {'installed' if installed else 'not installed'}")
            git_guard = result.get("git_checkin_guard") or {}
            print(
                "  - portable Git check-in guard: "
                + ("installed" if git_guard.get("installed") else git_guard.get("reason", "not installed"))
            )
            enforcement = result.get("workspace_agent_enforcement") or {}
            print(
                "  - workspace-agent enforcement: "
                f"{enforcement.get('status', 'unknown')}"
            )
            print(
                "    operating agent: "
                f"{enforcement.get('operating_agent') or 'unresolved'} "
                f"({enforcement.get('operating_agent_source') or 'unresolved'})"
            )
            print(f"    next action: {enforcement.get('next_action', 'inspect workspace configuration')}")
    elif args.command == "benchmark":
        from entigram.governance_benchmark import (
            GovernanceBenchmarkError,
            evaluate_governance_report,
            format_governance_report,
        )

        try:
            result = evaluate_governance_report(Path(args.report))
        except GovernanceBenchmarkError as exc:
            print(f"Benchmark error: {exc}")
            sys.exit(2)
        if args.json_output:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            print(format_governance_report(result))
    elif args.command == "task":
        if args.task_command in {"cover", "exempt", "coverage"}:
            from entigram.broker import EntigramBroker
            from entigram.model_coverage import record_declaration, coverage_status, format_coverage
            target_path = _resolve_workspace_dir(args.dir)
            try:
                with EntigramBroker(str(target_path), read_only=args.task_command == "coverage") as coverage_broker:
                    if args.task_command == "coverage":
                        result = coverage_status(target_path, coverage_broker.ledger)
                    else:
                        result = record_declaration(target_path, coverage_broker.ledger, files=args.files,
                            reason=args.reason, expectations=getattr(args, "expectations", []),
                            entities=getattr(args, "entities", []), exception=args.task_command == "exempt", agent=args.agent)
                print(json.dumps(result, indent=2, sort_keys=True) if args.json_output else
                      format_coverage(result) if args.task_command == "coverage" else
                      f"Model declaration recorded for {len(result['declarations'])} file(s). Renew after editing.")
                if not result.get("ok", result.get("valid", False)):
                    sys.exit(1)
            except (ValueError, OSError) as exc:
                print(json.dumps({"ok": False, "error": str(exc)}) if args.json_output else f"Model coverage refused: {exc}")
                sys.exit(1)
            return
        if args.task_command not in {"prepare", "context", "envelope"}:
            print("Use `etg task prepare` or `etg task context`.")
            sys.exit(2)
        from entigram.task_context import (
            build_expectation_envelope,
            load_task_context,
            prepare_task,
            task_context_status,
        )

        target_path = _resolve_workspace_dir(args.dir)
        if args.task_command in {"context", "envelope"}:
            context = load_task_context(target_path)
            manifest_path = target_path / ".etg" / "entigram.yaml"
            manifest = {}
            if manifest_path.is_file():
                try:
                    manifest = _load_yaml_module().safe_load(manifest_path.read_text()) or {}
                except (OSError, ValueError) as exc:
                    payload = {
                        "ok": False,
                        "error": {
                            "code": "TASK_CONTEXT_FAILED",
                            "message": str(exc),
                        },
                    }
                    if args.json_output:
                        print(json.dumps(payload, indent=2, sort_keys=True))
                    else:
                        print(f"❌ Task context failed: {exc}")
                    sys.exit(1)
            if context is None:
                payload = {
                    "ok": False,
                    "error": {
                        "code": "TASK_CONTEXT_MISSING",
                        "message": "No prepared task context found; run `etg task prepare` first.",
                    },
                }
                if args.json_output:
                    print(json.dumps(payload, indent=2, sort_keys=True))
                else:
                    print(f"❌ {payload['error']['message']}")
                sys.exit(1)
            status = task_context_status(target_path, manifest)
            envelope = build_expectation_envelope(context)
            envelope["status"] = status["status"]
            envelope["prepared_at"] = context.get("prepared_at")
            payload = {"ok": status["status"] == "prepared", "envelope": envelope, "status": status}
            if args.json_output:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                print(f"Task expectation context: {envelope.get('task_id')}")
                print(f"  Status: {status['status']}")
                print(f"  Scope: {', '.join(envelope['scope']) or 'not declared'}")
                print(f"  Referenced files: {len(envelope['referenced_files'])}")
                print(f"  Unknowns: {len(envelope['unknowns'])}")
                print(f"  Trust boundary: {envelope['trust_boundary']['model_interpretation']}")
            if status["status"] != "prepared":
                sys.exit(1)
            return
        try:
            if args.description_file:
                description = Path(args.description_file).expanduser().read_text()
            else:
                description = args.description or ""
            progress = None
            if not args.json_output:
                def progress(phase):
                    print(f"Task preparation: {phase}...", flush=True)

            result = prepare_task(
                target_path,
                task_id=args.task_id,
                description=description,
                scope=args.scope,
                agent=args.agent,
                model=args.model,
                progress=progress,
            )
        except (OSError, ValueError) as exc:
            payload = {"ok": False, "error": {"code": "TASK_PREPARE_FAILED", "message": str(exc)}}
            if args.json_output:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                print(f"❌ Task preparation failed: {exc}")
            sys.exit(1)
        if args.json_output:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            task = result["task"]
            status = result["status"]
            print(f"✅ Task prepared: {task['task_id']}")
            print(f"   Files inventoried: {task['file_count']}")
            print(f"   Referenced files: {len(task['referenced_files'])}")
            print(f"   Base revision: {task['base_commit'] or 'unavailable'}")
            print(f"   Context: {task['context_sha256']}")
            print(f"   Status: {status['status']}")
    elif args.command == "usage":
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO

        from entigram.usage import build_usage_report, format_usage_report
        from entigram.workspace_lifecycle import WorkspaceLifecycleError

        target_path = _resolve_workspace_dir(args.dir)
        try:
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                vectors = {
                    "compact": get_hydration_vector(target_path, compact=True),
                    "default": get_hydration_vector(target_path),
                    "full": get_hydration_vector(target_path, full=True),
                }
            report = build_usage_report(
                target_path,
                hydration_vectors=vectors,
                total_tokens=args.total_tokens,
            )
        except (WorkspaceLifecycleError, ValueError) as exc:
            if isinstance(exc, WorkspaceLifecycleError):
                _emit_lifecycle_error(exc, json_output=args.json_output)
            elif args.json_output:
                print(json.dumps({
                    "ok": False,
                    "error": {
                        "code": "INVALID_USAGE_REQUEST",
                        "message": str(exc),
                        "details": {},
                    },
                }, indent=2, sort_keys=True))
            else:
                print(f"Error: {exc}")
            sys.exit(1)
        print(
            json.dumps(report, indent=2, sort_keys=True)
            if args.json_output
            else format_usage_report(report)
        )
    elif args.command == "workspace":
        from entigram.workspace_links import decide, discover

        workspace = _resolve_workspace_dir(args.dir)
        try:
            if args.workspace_command == "discover":
                result = {"ok": True, "parent": str(workspace), "children": discover(workspace)}
            else:
                outcome = decide(workspace, args.child, "allowed" if args.workspace_command == "allow" else "denied")
                result = {"ok": True, "parent": str(workspace), "child": outcome}
            if getattr(args, "json_output", False):
                print(json.dumps(result, indent=2, sort_keys=True))
            elif args.workspace_command == "discover":
                if not result["children"]:
                    print("No Entigram-initialized child workspaces found.")
                else:
                    for child in result["children"]:
                        print(f"{child['decision']} | {child['path']}")
            else:
                print(f"✅ Child workspace {outcome['decision']}: {outcome['path']}")
        except (OSError, ValueError) as exc:
            if getattr(args, "json_output", False):
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2, sort_keys=True))
            else:
                print(f"❌ Workspace link error: {exc}")
            sys.exit(1)
    elif args.command == "pause":
        from entigram.workspace_lifecycle import WorkspaceLifecycleError, pause_workspace

        try:
            result = pause_workspace(
                _resolve_workspace_dir(args.dir),
                reason=args.reason,
                max_changed_files=args.max_changed_files,
            )
        except WorkspaceLifecycleError as exc:
            _emit_lifecycle_error(exc, json_output=args.json_output)
            sys.exit(1)
        _emit_lifecycle_result(result, json_output=args.json_output)
    elif args.command == "pause-status":
        from entigram.workspace_lifecycle import (
            WorkspaceLifecycleError,
            enforce_paused_change_budget,
            paused_change_status,
        )

        try:
            target_path = _resolve_workspace_dir(args.dir)
            result = (
                enforce_paused_change_budget(target_path)
                if args.enforce
                else paused_change_status(target_path)
            )
        except WorkspaceLifecycleError as exc:
            _emit_lifecycle_error(exc, json_output=args.json_output)
            sys.exit(2 if exc.code == "PAUSED_CHANGE_BUDGET_EXCEEDED" else 1)
        _emit_paused_change_status(result, json_output=args.json_output)
    elif args.command == "change-status":
        from entigram.workspace_lifecycle import (
            WorkspaceLifecycleError,
            active_change_status,
            enforce_active_change_budget,
            enforce_paused_change_budget,
            is_workspace_paused,
            paused_change_status,
        )

        try:
            target_path = _resolve_workspace_dir(args.dir)
            paused = is_workspace_paused(target_path)
            if paused:
                result = (
                    enforce_paused_change_budget(target_path)
                    if args.enforce
                    else paused_change_status(target_path)
                )
            else:
                result = (
                    enforce_active_change_budget(target_path)
                    if args.enforce
                    else active_change_status(target_path)
                )
        except WorkspaceLifecycleError as exc:
            _emit_lifecycle_error(exc, json_output=args.json_output)
            sys.exit(
                2
                if exc.code in {
                    "PAUSED_CHANGE_BUDGET_EXCEEDED",
                    "ACTIVE_CHANGE_CHECK_IN_REQUIRED",
                }
                else 1
            )
        if paused:
            _emit_paused_change_status(result, json_output=args.json_output)
        else:
            _emit_active_change_status(result, json_output=args.json_output)
    elif args.command == "resume":
        from entigram.workspace_lifecycle import WorkspaceLifecycleError, resume_workspace

        try:
            result = resume_workspace(_resolve_workspace_dir(args.dir), force=args.force)
        except WorkspaceLifecycleError as exc:
            _emit_lifecycle_error(exc, json_output=args.json_output)
            sys.exit(1)
        _emit_lifecycle_result(result, json_output=args.json_output)
    elif args.command == "eject":
        from entigram.workspace_lifecycle import (
            WorkspaceLifecycleError,
            eject_workspace,
            plan_eject,
        )

        target_path = _resolve_workspace_dir(args.dir)
        archive_path = Path(args.archive).expanduser() if args.archive else None
        try:
            if args.dry_run:
                result = plan_eject(target_path, archive=archive_path)
                if args.json_output:
                    print(json.dumps(result, indent=2, sort_keys=True))
                else:
                    print("Entigram eject dry run")
                    print(f"Archive: {result['archive']}")
                    print("Will remove: .etg")
                    if result["instruction_files"]:
                        print("Entigram blocks will be removed from:")
                        for path in result["instruction_files"]:
                            print(f"  - {path}")
                return
            if not args.yes:
                if not sys.stdin.isatty():
                    print("Error: non-interactive eject requires --yes.")
                    sys.exit(2)
                confirmation = input(
                    "Archive and detach Entigram from this workspace? Type 'eject' to continue: "
                ).strip()
                if confirmation != "eject":
                    print("Aborted.")
                    return
            result = eject_workspace(target_path, archive=archive_path)
        except WorkspaceLifecycleError as exc:
            _emit_lifecycle_error(exc, json_output=args.json_output)
            sys.exit(1)
        _emit_lifecycle_result(result, json_output=args.json_output)
    elif args.command == "init":
        target_dir = args.dir
        if not target_dir:
            confirm = input(f"📂 No --dir provided. Initialize in current directory ({os.getcwd()})? [Y/n]: ").strip().lower()
            if confirm and confirm != 'y':
                print("Aborted.")
                sys.exit(0)
            target_dir = "."
        
        # Safety Check: Does workspace already exist?
        manifest_path = Path(target_dir) / ".etg" / "entigram.yaml"
        if manifest_path.exists() and not args.force:
            confirm = input(f"⚠️  Workspace already exists at {target_dir}. Overwrite configuration? [y/N]: ").strip().lower()
            if confirm != 'y':
                print("Aborted. Use --force to override.")
                sys.exit(0)

        packages = [p.strip() for p in args.packages.split(",")]
        from entigram.injector import inject_entigram_manifest
        success = inject_entigram_manifest(target_dir, packages, args.engine)
        if success:
            print(f"✅ Workspace initialized at {target_dir}")
        else:
            print(f"❌ Failed to initialize workspace.")
            sys.exit(1)

    elif args.command == "config":
        target_dir = args.dir
        manifest_path = Path(target_dir) / ".etg" / "entigram.yaml"
        
        if not manifest_path.exists():
            print(f"❌ No workspace found at {target_dir}. Did you run 'etg init'?")
            sys.exit(1)
            
        try:
            yaml = _load_yaml_module()
            with open(manifest_path, 'r') as f:
                config = yaml.safe_load(f) or {}
        except Exception as e:
            print(f"❌ Failed to read config: {e}")
            sys.exit(1)
            
        if args.list:
            print(f"--- Entigram Workspace Config ({target_dir}) ---")
            for k, v in config.items():
                print(f"{k}: {v}")
            return

        changed = False
        if args.adapter_exception_agent and not (
            args.adapter_exception or args.clear_adapter_exception
        ):
            print("❌ --adapter-exception-agent requires --adapter-exception or --clear-adapter-exception.")
            sys.exit(2)

        if args.engine or args.add_agent or args.remove_agent:
            from entigram.workspace_lifecycle import (
                SUPPORTED_AGENT_RUNTIMES,
                WorkspaceLifecycleError,
                declared_workspace_agents,
                normalize_agent_runtime,
            )

            governance = config.get("agent_governance")
            if not isinstance(governance, dict):
                governance = {}
                config["agent_governance"] = governance
            agents = declared_workspace_agents(config)
            original_agents = list(agents)
            requested = []
            for value in (args.engine, args.add_agent):
                runtime = normalize_agent_runtime(value)
                if runtime and runtime not in requested:
                    requested.append(runtime)

            # Install requested native adapters before changing the manifest so a
            # filesystem failure cannot leave a workspace newly blocked.
            if requested:
                from entigram.agent_hooks import install_agent_hooks

                for runtime in requested:
                    if runtime in SUPPORTED_AGENT_RUNTIMES:
                        try:
                            install_agent_hooks(Path(target_dir), engine=runtime)
                        except WorkspaceLifecycleError as exc:
                            _emit_lifecycle_error(exc, json_output=False)
                            sys.exit(1)
                        except OSError as exc:
                            print(
                                "❌ Could not install the workspace-agent lifecycle "
                                f"adapter for {runtime}: {exc}"
                            )
                            sys.exit(1)
                        print(
                            "✅ Entigram lifecycle adapter installed for workspace agent: "
                            f"{runtime}."
                        )
                    else:
                        print(
                            f"⚠️  No native lifecycle adapter exists for {runtime}. "
                            "Record that agent's exception before it hydrates or hands off."
                        )

            for runtime in requested:
                if runtime not in agents:
                    agents.append(runtime)

            if args.remove_agent:
                removed = normalize_agent_runtime(args.remove_agent)
                if removed not in agents:
                    print(f"❌ {args.remove_agent} is not a declared workspace agent.")
                    sys.exit(2)
                default_runtime = normalize_agent_runtime(
                    args.engine if args.engine else config.get("cli_engine")
                )
                if removed == default_runtime:
                    print(
                        "❌ Choose another default with --engine before removing the "
                        "current default workspace agent."
                    )
                    sys.exit(2)
                agents.remove(removed)
                exceptions = governance.get("adapter_exceptions")
                if isinstance(exceptions, dict):
                    exceptions.pop(removed, None)
                    if not exceptions:
                        governance.pop("adapter_exceptions", None)
                print(f"✅ Removed workspace agent: {removed}.")

            governance["active_agents"] = agents
            governance.pop("active_agent", None)
            legacy_exception = governance.get("adapter_exception")
            if isinstance(legacy_exception, dict) and original_agents:
                exceptions = governance.get("adapter_exceptions")
                if not isinstance(exceptions, dict):
                    exceptions = {}
                    governance["adapter_exceptions"] = exceptions
                exceptions.setdefault(original_agents[0], legacy_exception)
            governance.pop("adapter_exception", None)
            if args.engine:
                config["cli_engine"] = args.engine
                print(f"✅ Default launch engine updated to: {args.engine}")
            config["last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with open(manifest_path, "w") as f:
                yaml.dump(config, f, default_flow_style=False, sort_keys=False)
            changed = True

        if args.adapter_exception:
            if not args.approved_by:
                print("❌ --adapter-exception requires --approved-by.")
                sys.exit(2)
            from entigram.workspace_lifecycle import (
                WorkspaceLifecycleError,
                record_active_agent_adapter_exception,
            )

            try:
                status = record_active_agent_adapter_exception(
                    Path(target_dir),
                    reason=args.adapter_exception,
                    approved_by=args.approved_by,
                    agent=args.adapter_exception_agent,
                )
            except WorkspaceLifecycleError as exc:
                _emit_lifecycle_error(exc, json_output=False)
                sys.exit(1)
            print(
                "✅ Workspace-agent adapter exception recorded in the manifest and ledger "
                f"for {status['recorded_agent']} (evidence "
                f"#{status['recorded_exception']['evidence_id']})."
            )
            changed = True
        elif args.clear_adapter_exception:
            from entigram.workspace_lifecycle import (
                WorkspaceLifecycleError,
                clear_active_agent_adapter_exception,
            )

            try:
                cleared = clear_active_agent_adapter_exception(
                    Path(target_dir), agent=args.adapter_exception_agent
                )
            except WorkspaceLifecycleError as exc:
                _emit_lifecycle_error(exc, json_output=False)
                sys.exit(1)
            if cleared:
                print("✅ Workspace-agent adapter exception cleared; ledger history remains.")
            else:
                print("No workspace-agent adapter exception was configured.")
            changed = True

        if not changed:
            print("No changes requested. Use --engine, --add-agent, or --list to manage settings.")

    elif args.command == "warden":
        from entigram.governance.warden import Warden
        warden = Warden(args.dir)
        if args.warden_command == "lock":
            warden.lock_fingerprint()
        elif args.warden_command == "unlock":
            warden.unlock()
        elif args.warden_command == "check":
            json_output = getattr(args, "json_output", False)
            ok = warden.verify_integrity(emit_human=not json_output)
            if json_output:
                print(json.dumps(warden.halt_event_payload(ok=ok), indent=2, sort_keys=True))
                if not ok:
                    sys.exit(1)
            elif ok:
                print("🛡️  [WARDEN] Schema contracts are intact and verified.")
            else:
                sys.exit(1)
        else:
            warden_parser.print_help()

    elif args.command == "build":
        target_dir = args.dir
        if not target_dir:
            root = find_project_root(os.getcwd())
            if root:
                target_dir = str(root)
            else:
                confirm = input(f"🏗️  No --dir provided and no .etg found. Build from current directory ({os.getcwd()})? [Y/n]: ").strip().lower()
                if confirm and confirm != 'y':
                    print("Aborted.")
                    sys.exit(0)
                target_dir = "."
            
        schema_file = Path(target_dir) / "schema.lds"
        if not schema_file.exists():
            print(f"❌ schema.lds not found in {target_dir}")
            sys.exit(1)
        
        try:
            output = compile_schema_file(str(schema_file), output_format=args.format)
            print(output)
            
            # Lock the Schema Contracts after a successful build
            from entigram.governance.warden import Warden
            Warden(target_dir).lock_fingerprint()
            
        except Exception as e:
            print(f"❌ Build failed: {e}")
            sys.exit(1)
    
    elif args.command == "discover":
        from entigram.schema_compiler.discoverer import discover_source, load_discovery_adapter_module
        try:
            source_path = args.path or args.db
            if not source_path:
                raise ValueError("discover requires --path or --db")
            if args.adapter_module:
                load_discovery_adapter_module(args.adapter_module)
            source = "sqlite" if args.db and not args.path and args.source == "auto" else args.source
            discovery = discover_source(source_path, source=source, domain_name=args.domain)
            schema_content = discovery.to_schema(include_metadata_comment=args.metadata)
            review_summary = _format_discovery_findings(discovery.findings)
            if args.out:
                with open(args.out, 'w') as f:
                    f.write(schema_content)
                print(f"✅ Discovered Schema saved to {args.out}")
                if args.report_json:
                    print(json.dumps(discovery.to_dict(), indent=2, sort_keys=True))
                elif review_summary:
                    print(review_summary)
            elif args.report_json:
                print(json.dumps(discovery.to_dict(), indent=2, sort_keys=True))
            else:
                print(schema_content)
                if review_summary:
                    print(review_summary, file=sys.stderr)
        except Exception as e:
            print(str(e))
            sys.exit(1)

    elif args.command == "assess":
        from entigram.assessment import (
            AssessmentConfigurationError,
            AssessmentSubject,
            assessment_decision,
            assess_subject,
            assess_with_installed_adapter,
            build_assessment_catalog,
            load_assessment_adapter_module,
            load_installed_assessment_adapters,
            record_package_access_request,
            workspace_security_posture,
        )
        try:
            target_dir = Path(args.dir).expanduser().resolve()

            if args.adapter_module and not args.adapter:
                raise ValueError(
                    "--adapter is required with --adapter-module. Use --catalog to "
                    "list packages, or provide --adapter <name> to run an assessment."
                )

            # --- catalog mode ---
            if args.catalog or (not args.adapter and not args.request_access):
                catalog = build_assessment_catalog(target_dir)
                if args.json_output:
                    print(json.dumps(catalog, indent=2, sort_keys=True))
                else:
                    detected = catalog["detected_technologies"]
                    if detected:
                        print("🔍 Detected Technologies:")
                        for tech in detected:
                            print(f"  • {tech['label']} (matched: {', '.join(tech['matched_signals'])})")
                            print(f"    Frameworks: {', '.join(tech['frameworks'])}")
                        print()

                    recommended = catalog["recommended_packages"]
                    if recommended:
                        print("📦 Recommended Assessment Packages:")
                        for pkg in recommended:
                            tier_label = f" [{pkg['tier'].upper()}]" if pkg["tier"] != "standard" else ""
                            status = pkg.get("status", "unknown")
                            status_label = ""
                            if status == "coming_soon":
                                status_label = " ⏳ COMING SOON"
                            elif status == "preview":
                                status_label = " 🧪 PREVIEW"
                            print(f"  {pkg['package']}{tier_label}{status_label}")
                            print(f"    {pkg['description']}")
                            print(f"    Capabilities: {', '.join(pkg['capabilities'])}")
                            print(f"    Frameworks: {', '.join(pkg['frameworks'])}")
                            if status == "coming_soon":
                                print(f"    → Register interest: etg assess --request-access {pkg['package']}")
                            else:
                                print(f"    → Request access: etg assess --request-access {pkg['package']}")
                            print()
                    else:
                        print("✅ No workspace-specific packages recommended.")
                        print()

                    other = catalog["other_packages"]
                    if other:
                        print(f"📋 Other Available Packages ({len(other)}):")
                        for pkg in other:
                            tier_label = f" [{pkg['tier'].upper()}]" if pkg["tier"] != "standard" else ""
                            status = pkg.get("status", "unknown")
                            status_label = " ⏳ COMING SOON" if status == "coming_soon" else ""
                            print(f"  {pkg['package']}{tier_label}{status_label} — {pkg['description']}")
                        print()

                    print(f"🌐 Full catalog: etg assess --catalog")
                    print(f"   Request access: etg assess --request-access <package-name>")
                    print(f"   Or email: developer@entigram.com")
                return

            # --- request-access mode ---
            if args.request_access:
                record = record_package_access_request(target_dir, args.request_access)
                if args.json_output:
                    print(json.dumps(record, indent=2, sort_keys=True))
                else:
                    status = record.get("status", "unknown")
                    if status == "coming_soon":
                        print(f"⏳ {record['package']} is not yet published — your interest has been recorded")
                    else:
                        print(f"✅ Access request recorded for {record['package']}")
                    print(f"   Description: {record['description']}")
                    print(f"   Tier: {record['tier'].upper()}")
                    print(f"   Status: {status.replace('_', ' ').title()}")
                    print(f"   Capabilities: {', '.join(record['capabilities'])}")
                    print(f"   Frameworks: {', '.join(record['frameworks'])}")
                    print()
                    print(f"   🔗 Submit your request (creates a GitHub issue):")
                    print(f"   {record['issue_url']}")
                    print()
                    print(f"   📁 Request saved: .etg/access_requests/")
                    print(f"   📊 Demand tracked: .etg/access_requests/demand_ledger.jsonl")
                return

            # --- run assessment mode (requires --adapter) ---
            if not args.subject_type or not (args.subject or args.subject_file):
                print("Assessment run requires --adapter, --subject-type, and --subject or --subject-file.")
                print("Run 'etg assess' without flags to see available packages.")
                sys.exit(1)
            subject_file = None
            subject_ref = args.subject
            if args.subject_file:
                if args.subject_type != "sha256":
                    raise ValueError("--subject-file requires --subject-type sha256")
                candidate = Path(args.subject_file).expanduser()
                if not candidate.is_absolute():
                    candidate = target_dir / candidate
                subject_file = candidate.resolve()
                if subject_file != target_dir and target_dir not in subject_file.parents:
                    raise ValueError("--subject-file must stay within the target workspace")
                if not subject_file.is_file():
                    raise ValueError("--subject-file must identify a readable file")
                subject_ref = _sha256_file(subject_file)
            subject_data = {}
            if args.input_json:
                input_path = _confined_workspace_path(
                    target_dir,
                    args.input_json,
                    must_exist=True,
                )
                if input_path.stat().st_size > 1024 * 1024:
                    raise ValueError("--input-json exceeds the 1 MiB limit")
                subject_data = json.loads(input_path.read_text())
                if not isinstance(subject_data, dict):
                    raise ValueError("--input-json must contain a JSON object")
            subject = AssessmentSubject(args.subject_type, subject_ref, subject_data)
            if args.adapter_module:
                if not args.allow_executable_adapter:
                    raise ValueError(
                        "--adapter-module executes Python; repeat with "
                        "--allow-executable-adapter after reviewing the module"
                    )
                installed = {"capabilities": []}
                module_path = _confined_workspace_path(
                    target_dir,
                    args.adapter_module,
                    must_exist=True,
                )
                load_assessment_adapter_module(str(module_path))
                result = assess_subject(args.adapter, subject)
            else:
                installed = load_installed_assessment_adapters(target_dir)
                result = assess_with_installed_adapter(target_dir, args.adapter, subject)

            provided_capabilities = sorted(
                set(installed["capabilities"]) | set(result.capabilities)
            )
            posture = workspace_security_posture(
                target_dir,
                provided_capabilities=provided_capabilities,
            )
            decision = assessment_decision(result, posture)
            if subject_file is not None and _sha256_file(subject_file) != subject_ref:
                decision.update(
                    {
                        "decision": "blocked",
                        "safe_to_process": False,
                        "human_review_required": True,
                        "reason_codes": sorted(
                            set(decision["reason_codes"]) | {"SUBJECT_CHANGED_DURING_ASSESSMENT"}
                        ),
                        "recommended_action": (
                            "Do not process the subject. Its bytes changed during assessment; "
                            "quarantine it and restart from a newly calculated digest."
                        ),
                    }
                )
            blocked = decision["decision"] == "blocked"
            payload = {
                "ok": True,
                "assessment": result.to_dict(),
                "security_posture": posture,
                **decision,
            }
            rendered = json.dumps(payload, indent=2, sort_keys=True)
            if args.out:
                output_path = _confined_workspace_path(target_dir, args.out)
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_text(rendered + "\n")
            if args.json_output:
                print(rendered)
            else:
                print(f"Assessment adapter: {result.adapter}")
                print(f"Capabilities: {', '.join(sorted(result.capabilities))}")
                print(f"Decision: {decision['decision'].upper()}")
                print(f"Safe to process: {'yes' if decision['safe_to_process'] else 'no'}")
                print(f"Maximum severity: {decision['max_severity'].upper()}")
                print(f"Findings: {len(result.findings)}")
                for finding in result.findings:
                    print(f"  [{finding.severity.upper()}] {finding.code}: {finding.title}")
                    print(f"    {finding.message}")
                    if finding.recommendation:
                        print(f"    Recommendation: {finding.recommendation}")
                for advisory in posture["advisories"]:
                    ack_tag = " ACKNOWLEDGED" if advisory.get("acknowledged") else ""
                    print(f"  [{advisory['severity'].upper()}{ack_tag}] {advisory['message']}")
                    if advisory.get("acknowledged"):
                        print(f"    Suppressed by: {advisory.get('suppressed_by', 'unknown')}")
                        print(f"    Rationale: {advisory.get('suppression_rationale', 'N/A')}")
                    for mitigation in advisory.get("free_mitigations", []):
                        print(f"    Mitigation: {mitigation}")
                if decision["required_capabilities_unassessed"]:
                    print(
                        "  Required capabilities not exercised by this assessment: "
                        + ", ".join(decision["required_capabilities_unassessed"])
                    )
                print(f"Recommended action: {decision['recommended_action']}")
                if args.out:
                    print(f"Assessment result written: {args.out}")
            if blocked:
                sys.exit(2)
            if decision["decision"] == "review_required":
                sys.exit(3)
        except (OSError, ValueError, TypeError, json.JSONDecodeError,
                AssessmentConfigurationError) as exc:
            print(f"Assessment failed: {exc}")

            sys.exit(1)

    elif args.command == "git":
        from entigram.git_governance import (
            GitGovernanceError,
            assessment_is_fresh,
            assess_repository,
            check_repository,
            install as install_git_governance,
            resolve_conflict,
            run_merge_driver,
            write_assessment,
            write_handoff_bundle,
        )

        try:
            target_path = _resolve_workspace_dir(getattr(args, "dir", None))
            if args.git_command == "merge-driver":
                sys.exit(run_merge_driver(args.base, args.ours, args.theirs))
            if args.git_command == "install":
                result = install_git_governance(
                    target_path,
                    merge_driver=args.merge_driver,
                    ci_github=args.ci == "github",
                    shared=args.shared,
                )
            elif args.git_command == "resolve":
                output = resolve_conflict(
                    target_path, args.report, args.conflict, args.strategy, args.rationale, apply=args.apply
                )
                result = {"ok": True, "resolution": output.relative_to(target_path).as_posix()}
            elif args.git_command == "rebase-check":
                result = assessment_is_fresh(target_path, args.report, args.base, args.head)
                result["safe"] = bool(result.get("safe")) and bool(result.get("fresh"))
                result["ok"] = result["safe"]
            elif args.git_command == "handoff":
                result = check_repository(target_path, args.base, args.head, write_evidence=True)
                result["ok"] = bool(result.get("safe"))
                if result["ok"]:
                    assessment_path = target_path / result["evidence_path"]
                    bundle = write_handoff_bundle(target_path, result, assessment_path)
                    handoff = subprocess.run(
                        [
                            sys.executable, "-m", "entigram.cli_runner.etg_cli", "broker", "--dir", str(target_path),
                            "handoff", "--artifact", bundle.relative_to(target_path).as_posix(), "--json",
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    result["handoff_bundle"] = bundle.relative_to(target_path).as_posix()
                    result["broker_exit_code"] = handoff.returncode
                    result["broker"] = json.loads(handoff.stdout) if handoff.stdout.strip().startswith("{") else handoff.stdout
                    result["ok"] = handoff.returncode == 0
            elif args.git_command == "status":
                result = assess_repository(target_path, args.base, args.head, staged=args.staged)
            else:
                result = check_repository(
                    target_path,
                    args.base,
                    args.head,
                    staged=args.staged,
                    write_evidence=getattr(args, "write_evidence", False),
                )
                result["ok"] = bool(result.get("safe"))
                if args.git_command == "rebase-check":
                    result["rebase_fresh"] = bool(result.get("safe"))
            if getattr(args, "json_output", False):
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                if args.git_command in {"status", "check", "rebase-check", "handoff"}:
                    print(
                        f"Git semantic assessment: {'safe' if result.get('safe') else 'review required'} "
                        f"({len(result.get('paths', []))} LDS files, {len(result.get('conflicts', []))} conflicts)"
                    )
                    if result.get("conflict_marker_paths"):
                        print("Unresolved Git conflict markers: " + ", ".join(result["conflict_marker_paths"]))
                    for conflict in result.get("conflicts", []):
                        print(f"- {conflict['id']}: {conflict['path']} ({conflict['kind']})")
                    if result.get("evidence_path"):
                        print(f"Evidence: {result['evidence_path']}")
                else:
                    print(json.dumps(result, indent=2, sort_keys=True))
            if args.git_command in {"check", "rebase-check", "handoff"} and not result.get("ok", result.get("safe")):
                sys.exit(3)
        except GitGovernanceError as exc:
            if getattr(args, "json_output", False):
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2, sort_keys=True))
            else:
                print(f"Git governance failed: {exc}")
            sys.exit(2)

    elif args.command == "merge":
        try:
            sys.exit(_run_merge_command(args))
        except Exception as e:
            print(f"❌ Merge failed: {e}")
            sys.exit(1)
    
    elif args.command == "registry":
        from entigram.registry import EntigramRegistry
        registry = EntigramRegistry(args.dir)
        if args.registry_command == "add":
            if registry.add_registry(args.url):
                print(f"✅ Added registry: {args.url}")
            else:
                sys.exit(1)
        elif args.registry_command == "list":
            regs = registry.get_registries()
            print("Configured Registries:")
            for r in regs:
                print(f" - {r}")
                
    elif args.command == "package":
        if args.pkg_command == "create":
            builder = PackageBuilder()
            pkg_path = builder.create_package(
                name=args.name,
                output_dir=args.out,
                base_skill=args.skill,
                depends_on=args.depends
            )
            print(f"✅ Package '{args.name}' created at {pkg_path}")
        elif args.pkg_command == "import":
            builder = PackageBuilder()
            pkg_path = builder.create_package_from_schema(
                schema_path=args.schema,
                name=args.name,
                output_dir=args.out
            )
            print(f"✅ Package imported at {pkg_path}")
        elif args.pkg_command == "install":
            from entigram.registry import EntigramRegistry
            registry = EntigramRegistry(args.dir)
            if not registry.install_package(args.name):
                sys.exit(1)
        elif args.pkg_command == "suggest":
            from dataclasses import asdict
            from entigram.package_catalog import (
                format_package_suggestions,
                load_package_catalog,
                suggest_packages,
            )
            catalog = load_package_catalog(args.catalog)
            suggestions = suggest_packages(catalog, args.query, limit=args.limit)
            if args.json:
                print(json.dumps([asdict(suggestion) for suggestion in suggestions], indent=2))
            elif suggestions:
                print(format_package_suggestions(suggestions))
            else:
                print("No matching standard packages found.")
        elif args.pkg_command == "audit":
            from dataclasses import asdict
            from entigram.package_catalog import (
                PackageCatalogIssue,
                format_package_catalog_issues,
                load_package_catalog,
                validate_package_catalog,
            )
            from entigram.package_signing import verify_package
            catalog = load_package_catalog(args.catalog)
            issues = validate_package_catalog(catalog)
            signature_results = []
            if args.verify_signatures:
                catalog_path = Path(args.catalog).expanduser().resolve()
                packages_root = Path(args.packages_root).expanduser().resolve() if args.packages_root else catalog_path.parent
                for package in catalog.get("packages", []):
                    package_path = packages_root / package.get("name", "")
                    verification = verify_package(str(package_path), require_signature=package.get("provenance", {}).get("signed") is True)
                    signature_results.append(asdict(verification))
                    for error in verification.errors:
                        issues.append(PackageCatalogIssue(
                            package=package.get("name", "<unknown>"),
                            field="signature",
                            message=error,
                        ))
            if args.json:
                serialized_issues = [{"package": issue.package, "field": issue.field, "message": issue.message} for issue in issues]
                print(json.dumps({"ok": not issues, "issues": serialized_issues, "signatures": signature_results}, indent=2))
            elif issues:
                print(format_package_catalog_issues(issues))
            else:
                print("Package catalog audit passed.")
            if issues:
                sys.exit(1)
        elif args.pkg_command == "manifest":
            from entigram.package_signing import create_package_manifest, write_package_manifest
            metadata = _catalog_metadata_for_package(args.catalog, args.package) if args.catalog else None
            manifest = create_package_manifest(args.package, metadata)
            path = write_package_manifest(args.package, manifest, out=args.out)
            if args.json:
                print(json.dumps(manifest, indent=2, sort_keys=True))
            else:
                print(f"Package manifest written: {path}")
                print(f"SHA-256: {manifest['sha256']}")
        elif args.pkg_command == "sign":
            from entigram.package_signing import create_package_manifest, sign_package_manifest, write_package_manifest
            if not args.no_manifest:
                metadata = _catalog_metadata_for_package(args.catalog, args.package) if args.catalog else None
                write_package_manifest(args.package, create_package_manifest(args.package, metadata))
            signature = sign_package_manifest(args.package, key_path=args.key)
            if args.json:
                print(json.dumps(signature, indent=2, sort_keys=True))
            else:
                print("Package signed.")
                print(f"Key: {signature['signing_key_path']}")
                print(f"Key ID: {signature['key_id']}")
                print(f"Manifest SHA-256: {signature['manifest_sha256']}")
        elif args.pkg_command == "verify":
            from dataclasses import asdict
            from entigram.package_signing import verify_package
            verification = verify_package(args.package, require_signature=not args.no_signature_required)
            if args.json:
                print(json.dumps(asdict(verification), indent=2))
            elif verification.ok:
                print("Package verification passed.")
                if verification.key_id:
                    print(f"Key ID: {verification.key_id}")
            else:
                for error in verification.errors:
                    print(error)
            if not verification.ok:
                sys.exit(1)
        elif args.pkg_command == "sign-catalog":
            from entigram.package_signing import sign_catalog
            signature = sign_catalog(args.catalog, key_path=args.key, out=args.out)
            if args.json:
                print(json.dumps(signature, indent=2, sort_keys=True))
            else:
                print(f"Catalog signed: {signature['signature_path']}")
                print(f"Key: {signature['signing_key_path']}")
                print(f"Key ID: {signature['key_id']}")
                print(f"Catalog SHA-256: {signature['catalog_sha256']}")
        elif args.pkg_command == "verify-catalog":
            from entigram.package_signing import verify_catalog
            verification = verify_catalog(args.catalog, signature_path=args.signature)
            if args.json:
                print(json.dumps(verification, indent=2))
            elif verification["ok"]:
                print("Catalog verification passed.")
                print(f"Key ID: {verification['key_id']}")
            else:
                for error in verification["errors"]:
                    print(error)
            if not verification["ok"]:
                sys.exit(1)
        else:
            pkg_parser.print_help()

    elif args.command == "inject":
        from entigram.sqlite_ledger.injector import DomainSQLiteInjector
        injector = DomainSQLiteInjector(args.dir)
        successful = injector.inject_all_active(enable_crsqlite=args.crsqlite)
        if successful:
            print(f"✅ Successfully injected SQLite databases for: {', '.join(successful)}")
        else:
            print("⚠️  No domain databases injected.")

    elif args.command == "query":
        target_dir = args.dir
        if not target_dir:
            root = find_project_root(os.getcwd())
            target_dir = str(root) if root else os.getcwd()

        from entigram.governance.warden import Warden
        if not Warden(target_dir).verify_integrity():
            sys.exit(1)

        from entigram.federated_router import FederatedRouter
        router = FederatedRouter(target_dir)
        results = router.execute(args.graphql)
        print(json.dumps(results, indent=2))
    elif args.command == "serve":
        target_dir = args.dir
        if not target_dir:
            root = find_project_root(os.getcwd())
            target_dir = str(root) if root else os.getcwd()

        if args.legacy_graphql or args.transport == "graphql":
            if args.tool_surface != "native":
                parser.error("--tool-surface programmatic requires an MCP transport")
            from entigram.governance.warden import Warden
            if not Warden(target_dir).verify_integrity():
                sys.exit(1)

            from entigram.server import run_server
            run_server(
                port=args.port,
                project_dir=target_dir,
                host=args.host,
                auth_token=os.environ.get(args.auth_token_env),
                allowed_origins=args.allow_origin,
            )
        else:
            from entigram.mcp_server import run_mcp_server
            run_mcp_server(
                target_dir=target_dir,
                transport=args.transport,
                host=args.host,
                port=args.port,
                streamable_http_path=args.mcp_path,
                allow_remote_streamable_http=args.allow_remote_streamable_http,
                surface=args.tool_surface,
            )

    elif args.command == "panel-bridge":
        from entigram.panel_bridge import run_panel_bridge

        target_dir = args.dir
        if not target_dir or target_dir == ".":
            root = find_project_root(os.getcwd())
            target_dir = str(root) if root else os.getcwd()

        run_panel_bridge(
            host=args.host,
            port=args.port,
            proxy_url=args.proxy_url,
            target_dir=target_dir,
            allowed_origins=args.allow_origin,
        )

    elif args.command in {"cloudflare-ollama-proxy", "cloudflare-claude"}:
        from entigram.cli_runner.cloudflare_ollama_proxy import main as proxy_main

        proxy_args = [
            "--host",
            args.host,
            "--port",
            str(args.port),
            "--env-file",
            args.env_file,
        ]
        if args.model:
            proxy_args.extend(["--model", args.model])
        if getattr(args, "model_profile", None):
            proxy_args.extend(["--model-profile", args.model_profile])
        if getattr(args, "no_discover_models", False):
            proxy_args.append("--no-discover-models")
        if args.timeout_seconds is not None:
            proxy_args.extend(["--timeout-seconds", str(args.timeout_seconds)])
        if args.retry_attempts is not None:
            proxy_args.extend(["--retry-attempts", str(args.retry_attempts)])
        if args.retry_sleep_seconds is not None:
            proxy_args.extend(["--retry-sleep-seconds", str(args.retry_sleep_seconds)])
        if args.no_compact_prompts:
            proxy_args.append("--no-compact-prompts")
        if args.max_tool_result_chars is not None:
            proxy_args.extend(["--max-tool-result-chars", str(args.max_tool_result_chars)])
        if args.command == "cloudflare-claude":
            proxy_args.append("--launch-claude")
        if getattr(args, "smoke_test", False):
            proxy_args.append("--smoke-test")
        sys.exit(proxy_main(proxy_args))

    elif args.command == "boot" or args.command == "hydrate":
        # Resolve target directory
        if not args.dir:
            root = find_project_root(os.getcwd())
            target_path = Path(root) if root else Path.cwd()
        else:
            target_path = Path(args.dir).expanduser().resolve()

        vector = get_hydration_vector(
            target_path,
            compact=getattr(args, "compact", False),
            full=getattr(args, "full", False),
            agent=getattr(args, "agent", None),
        )
        
        if getattr(args, "out", None):
            with open(args.out, "w") as f:
                f.write(vector)
            print(f"✅ Hydration vector saved to {args.out}")
        else:
            print(vector)


    elif args.command == "agent-instructions":
        print(_agent_instructions_text())

    elif args.command == "agent":
        if getattr(args, "agent_action", None) == "instructions":
            print(_agent_instructions_text())
            return

        if getattr(args, "agent_action", None) == "start":
            target_dir = _resolve_workspace_dir(getattr(args, "dir", None))
            print(_agent_start_text(target_dir))
            return

        target_dir = args.dir
        if not target_dir:
            root = find_project_root(os.getcwd())
            if root:
                target_dir = str(root)
            else:
                confirm = input(f"🤖 No --dir provided and no .etg found. Launch agent in current directory ({os.getcwd()})? [Y/n]: ").strip().lower()
                if confirm and confirm != 'y':
                    print("Aborted.")
                    sys.exit(0)
                target_dir = "."
        
        # Verify Integrity: Prevent agent from starting if schema contracts have been tampered with
        from entigram.governance.warden import Warden
        if not Warden(target_dir).verify_integrity():
            sys.exit(1)
        
        # Load engine from manifest
        engine = get_default_engine()
        manifest_path = Path(target_dir) / ".etg" / "entigram.yaml"
        if manifest_path.exists():
            try:
                yaml = _load_yaml_module()
                with open(manifest_path, 'r') as f:
                    manifest = yaml.safe_load(f)
                    engine = manifest.get('cli_engine', engine)
            except: pass
            
        # Override if provided
        if args.engine:
            engine = args.engine

        if manifest_path.exists():
            _require_active_agent_adapter(
                target_dir,
                requested_engine=engine,
            )

        print(f"🤖 Launching AI Agent ({engine})...")
        
        # ACTIVE HYDRATION: Force the LLM state vector to align with the local ontology
        # OPTIMIZATION: Use a temporary boot file for long vectors
        hydration_vector = get_hydration_vector(
            Path(target_dir), compact=True, full=True, agent=engine
        )
        
        boot_file = Path(target_dir) / ".etg" / "boot.json"
        with open(boot_file, "w") as f:
            f.write(hydration_vector)
            
        launch_agent(
            target_dir,
            engine,
            model=getattr(args, "model", None),
            ollama_launch_option=getattr(args, "ollama_launch_option", None),
            initial_prompt=f"Initialize from {boot_file}. Silent boot. Ready.",
            headless=args.headless,
        )

    elif args.command == "interview":
        target_dir = args.dir
        if not target_dir:
            root = find_project_root(os.getcwd())
            if root:
                target_dir = str(root)
            else:
                confirm = input(f"🎤 No --dir provided and no .etg found. Start interview in current directory ({os.getcwd()})? [Y/n]: ").strip().lower()
                if confirm and confirm != 'y':
                    print("Aborted.")
                    sys.exit(0)
                target_dir = "."

        # 1. Verify workspace is initialized
        if not (Path(target_dir) / ".etg" / "entigram.yaml").exists():
            print(f"❌ Error: Workspace not initialized in {target_dir}. Run 'etg init' first.")
            sys.exit(1)
            
        # 2. Load engine from manifest
        engine = get_default_engine()
        manifest_path = Path(target_dir) / ".etg" / "entigram.yaml"
        if manifest_path.exists():
            try:
                yaml = _load_yaml_module()
                with open(manifest_path, 'r') as f:
                    manifest = yaml.safe_load(f)
                    engine = manifest.get('cli_engine', engine)
            except: pass
            
        # Override if provided
        if args.engine:
            engine = args.engine

        _require_active_agent_adapter(
            target_dir,
            requested_engine=engine,
        )

        print(f"🎤 Starting Autonomous Modeler Interview ({engine})...")

        # ACTIVE HYDRATION: Force the LLM state vector to align with the local ontology
        # OPTIMIZATION: Use a temporary boot file for long vectors
        hydration_vector = get_hydration_vector(
            Path(target_dir), compact=True, full=True, agent=engine
        )
        
        boot_file = Path(target_dir) / ".etg" / "boot.json"
        with open(boot_file, "w") as f:
            f.write(hydration_vector)
            
        launch_agent(
            target_dir,
            engine,
            model=getattr(args, "model", None),
            ollama_launch_option=getattr(args, "ollama_launch_option", None),
            initial_prompt=f"Initialize from {boot_file}. Silent boot. Ready.",
            headless=args.headless,
        )

    elif args.command == "model":
        target_dir = args.dir
        if not target_dir:
            root = find_project_root(os.getcwd())
            target_dir = str(root) if root else os.getcwd()

        # 1. Load engine
        engine = get_default_engine()
        manifest_path = Path(target_dir) / ".etg" / "entigram.yaml"
        if manifest_path.exists():
            try:
                yaml = _load_yaml_module()
                with open(manifest_path, 'r') as f:
                    manifest = yaml.safe_load(f)
                    engine = manifest.get('cli_engine', engine)
            except: pass
        if args.engine: engine = args.engine

        if manifest_path.exists():
            _require_active_agent_adapter(
                target_dir,
                requested_engine=engine,
            )

        # 2. Construct Prompt
        # ACTIVE HYDRATION: Force the LLM state vector to align with the local ontology
        # OPTIMIZATION: Use a temporary boot file for long vectors
        hydration_vector = get_hydration_vector(
            Path(target_dir), compact=True, full=True, agent=engine
        )
        boot_file = Path(target_dir) / ".etg" / "boot.json"
        with open(boot_file, "w") as f:
            f.write(hydration_vector)

        # We instruct the agent to return ONLY the Schema block.
        system_prompt = f"""Initialize from {boot_file}. Silent boot.

You are the Entigram Domain Modeler. Your goal is to translate a natural language description into a strict Entigram Schema.
Return ONLY the ENTITY and RELATIONSHIP blocks. Do not include any conversational filler.
Format:
ENTITY: Name
ATTRIBUTES:
  - .id (UUID)
  - attribute_name (Type)

RELATIONSHIPS:
- EntityA (1) [MUST] --- [MAY] (MANY) EntityB
"""
        full_prompt = f"{system_prompt}\n\nDOMAIN DESCRIPTION: {args.description}\n\nSCHEMA PAYLOAD:"

        # 3. Headless Execution (Intercepting the Payload)
        print(f"🧠 Intercepting domain payload from {engine}...")
        from entigram.cli_runner.runner import execute_headless_model

        # 4. Validation & Enforcement
        from entigram.schema_compiler.parser import SchemaParser
        repair_limit = 0 if getattr(args, "no_auto_repair", False) else max(0, args.max_repair_attempts)
        prompt = full_prompt
        payload = ""
        entities = {}
        rels = []
        halt_event = None

        for attempt in range(repair_limit + 1):
            if attempt:
                print(f"🔁 Gate retry {attempt}/{repair_limit}: sending HaltEvent feedback to {engine}...")

            payload = execute_headless_model(
                prompt,
                target_dir=target_dir,
                engine=engine,
                model=getattr(args, "model", None),
            )

            if not payload:
                halt_event = _schema_payload_halt_event(
                    "EMPTY_PAYLOAD",
                    "The model returned an empty schema payload.",
                    payload,
                )
            else:
                print("\n--- INTERCEPTED PAYLOAD ---")
                print(payload)
                print("---------------------------\n")
                try:
                    parser = SchemaParser(payload)
                    entities, rels = parser.parse()
                    if not entities:
                        halt_event = _schema_payload_halt_event(
                            "NO_ENTITIES",
                            "No ENTITY blocks were detected in the schema payload.",
                            payload,
                        )
                    else:
                        halt_event = None
                        break
                except Exception as e:
                    halt_event = _schema_payload_halt_event(
                        "INVALID_LDS",
                        "The schema payload could not be parsed as valid LDS.",
                        payload,
                        error=e,
                    )

            if attempt >= repair_limit:
                print("❌ Max Gate feedback retries exhausted.")
                print(json.dumps({"ok": False, "halt_event": halt_event}, indent=2, sort_keys=True))
                sys.exit(1)

            prompt = _model_repair_prompt(
                full_prompt,
                halt_event,
                retry_number=attempt + 1,
                retry_limit=repair_limit,
            )

        print(f"✅ Validated: {len(entities)} entities and {len(rels)} relationships found.")

        if args.append:
            draft_path = Path(target_dir) / "draft_schema.lds"
            with open(draft_path, "a") as f:
                f.write(f"\n\n/* Autonomous model added on {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} */\n")
                f.write(payload)
            print(f"📝 Appended to {draft_path}")

            # Auto-sync ontology
            from entigram.broker import EntigramBroker
            EntigramBroker(target_dir).sync_all_ontologies()
            print("🛡️  Ontology synchronized.")

    elif args.command == "cloud":
        if args.cloud_command == "login":
            creds_dir = Path.home() / ".etg"
            creds_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(creds_dir, 0o700)
            token = args.token or os.environ.get("ENTIGRAM_TOKEN")
            if args.token:
                print("⚠️  --token may be visible in shell history and process listings.")
            if not token:
                token = getpass.getpass("Entigram Cloud token: ").strip()
            if not token:
                print("❌ A non-empty Entigram Cloud token is required.")
                sys.exit(1)
            credentials_path = creds_dir / "credentials"
            credentials_path.write_text(json.dumps({"token": token}) + "\n")
            os.chmod(credentials_path, 0o600)
            print("✅ Successfully logged into Entigram Cloud.")
        elif args.cloud_command == "sync":
            from entigram.broker import EntigramBroker
            broker = EntigramBroker(args.dir)
            
            token = os.environ.get("ENTIGRAM_TOKEN")
            creds_file = Path.home() / ".etg" / "credentials"
            if not token and creds_file.exists():
                try:
                    token = json.loads(creds_file.read_text()).get("token")
                except (OSError, json.JSONDecodeError, AttributeError):
                    token = None
            
            if not broker.ledger.sync_with_cloud(args.endpoint, token or ""):
                sys.exit(1)

    elif args.command == "identity":
        workspace = _resolve_workspace_dir(getattr(args, "dir", None))
        try:
            is_agent_identity = args.identity_command in {"create-agent", "export-agent"}
            if is_agent_identity:
                identity = _agent_identity(
                    workspace,
                    args.agent,
                    args.runtime,
                    args.key,
                    args.name,
                )
            else:
                identity = _personal_identity(
                    workspace,
                    args.signer,
                    args.key,
                    args.name,
                )
            if args.identity_command in {"create", "create-agent"}:
                result = {"ok": True, "identity": identity.create(), "private_key_path": str(identity.key_path)}
            else:
                result = {"ok": True, "identity": identity.public_record()}
                if args.out:
                    destination = Path(args.out).expanduser().resolve()
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_text(json.dumps(result["identity"], indent=2, sort_keys=True) + "\n")
                    result["path"] = str(destination)
            if args.json_output or args.identity_command in {"export", "export-agent"}:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                identity_label = result["identity"].get("signer_id") or result["identity"]["agent_id"]
                identity_type = "Agent" if is_agent_identity else "Personal"
                print(f"✅ {identity_type} identity created: {identity_label}")
                print(f"   Key ID: {result['identity']['key_id']}")
                print(f"   Private key: {result['private_key_path']}")
        except (ValueError, OSError) as exc:
            if getattr(args, "json_output", False):
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2, sort_keys=True))
            else:
                print(f"❌ Identity error: {exc}")
            sys.exit(1)

    elif args.command == "trust":
        from entigram.broker import EntigramBroker
        from entigram.governance.trust import ProjectTrustRegistry, TrustRegistryError
        from entigram.governance.warden import Warden

        workspace = _resolve_workspace_dir(args.dir)
        registry = ProjectTrustRegistry(workspace)
        try:
            mutating_commands = {
                "setup", "init", "add-signer", "rotate-key", "apply-change", "revoke-key", "revoke-grant",
                "enroll-agent", "add-agent-version", "remove-agent-version", "rotate-agent-key", "revoke-agent-key",
            }
            if args.trust_command in mutating_commands and Warden(str(workspace)).is_locked():
                raise TrustRegistryError(
                    "workspace is Warden-locked; run `etg warden --dir . unlock`, review the trust change, "
                    "then run `etg broker --dir . handoff --accept-contract-change`"
                )
            if args.trust_command == "setup":
                identity = _personal_identity(workspace, args.owner, args.identity_key)
                created_identity = False
                if not identity.key_path.exists():
                    identity.create()
                    created_identity = True
                trust_path = workspace / ".etg" / "trust.yaml"
                if trust_path.exists():
                    document = registry.load()
                    if not registry.signer_has_role(args.owner, "trust_admin"):
                        raise TrustRegistryError("existing trust registry does not enroll this signer as trust_admin")
                    result = {"ok": True, "created_identity": created_identity, "registry": document}
                else:
                    document = registry.initialize(
                        project_id=args.project or workspace.name,
                        owner_public_key=identity.public_record(),
                        owner_roles=["trust_admin", "task_approver", "recovery_admin", "authority_issuer"],
                        owner_identity=identity,
                        recovery_quorum=1,
                    )
                    result = {"ok": True, "created_identity": created_identity, "registry": document}
                result["next_step"] = (
                    "Trust is ready. High-risk task approval must use this signer; review the public registry, "
                    "then run `etg broker handoff --accept-contract-change`."
                )
            elif args.trust_command == "init":
                identity = _personal_identity(workspace, args.owner, args.identity_key)
                result = {
                    "ok": True,
                    "registry": registry.initialize(
                        project_id=args.project,
                        owner_public_key=identity.public_record(),
                        owner_roles=args.role,
                        owner_identity=identity,
                        recovery_quorum=args.recovery_quorum,
                    ),
                }
                result["next_step"] = "Review .etg/trust.yaml, then run `etg warden lock` before action admission."
            elif args.trust_command == "show":
                document = registry.load()
                result = {
                    "ok": True,
                    "registry": document,
                    "registry_digest": registry.registry_digest(document),
                }
            elif args.trust_command == "root":
                result = {
                    "ok": True,
                    "root": registry.root_summary(),
                    "next_step": "Compare root_digest over an independent channel, then pin that exact digest on this host.",
                }
            elif args.trust_command == "pin-root":
                path = registry.pin_root(expected_root_digest=args.root_digest)
                result = {
                    "ok": True,
                    "anchor_path": str(path),
                    "next_step": "Shared trust history is now anchored on this host and can be verified.",
                }
            elif args.trust_command in {
                "add-signer", "rotate-key", "revoke-key", "revoke-grant", "enroll-agent", "add-agent-version", "remove-agent-version",
                "rotate-agent-key", "revoke-agent-key",
            }:
                if args.trust_command == "add-signer":
                    change = registry.make_change(
                        operation="add_signer",
                        signer_id=args.signer,
                        public_key=_read_workspace_json(workspace, args.public_key),
                        roles=args.role,
                    )
                    authorizer = _personal_identity(workspace, args.authorized_by, args.identity_key)
                elif args.trust_command == "rotate-key":
                    change = registry.make_change(
                        operation="rotate_key",
                        signer_id=args.signer,
                        public_key=_read_workspace_json(workspace, args.public_key),
                    )
                    authorizer = _personal_identity(workspace, args.signer, args.identity_key)
                elif args.trust_command == "revoke-key":
                    change = registry.make_change(
                        operation="revoke_key",
                        signer_id=args.signer,
                        key_id_to_revoke=args.key_id,
                    )
                    authorizer = _personal_identity(workspace, args.authorized_by, args.identity_key)
                elif args.trust_command == "revoke-grant":
                    change = registry.make_change(
                        operation="revoke_grant",
                        signer_id=args.issuer,
                        grant_id=args.grant_id,
                        grant=_read_workspace_json(workspace, args.grant),
                    )
                    authorizer = _personal_identity(workspace, args.issuer, args.identity_key)
                elif args.trust_command == "enroll-agent":
                    change = registry.make_change(
                        operation="enroll_agent",
                        agent_id=args.agent,
                        owner_id=args.owner,
                        runtime=args.runtime,
                        version=args.version,
                        public_key=_read_workspace_json(workspace, args.public_key),
                    )
                    authorizer = _personal_identity(workspace, args.authorized_by, args.identity_key)
                elif args.trust_command == "add-agent-version":
                    change = registry.make_change(
                        operation="add_agent_version",
                        agent_id=args.agent,
                        version=args.version,
                    )
                    authorizer = _personal_identity(workspace, args.authorized_by, args.identity_key)
                elif args.trust_command == "remove-agent-version":
                    change = registry.make_change(
                        operation="remove_agent_version",
                        agent_id=args.agent,
                        version=args.version,
                    )
                    authorizer = _personal_identity(workspace, args.authorized_by, args.identity_key)
                elif args.trust_command == "rotate-agent-key":
                    change = registry.make_change(
                        operation="rotate_agent_key",
                        agent_id=args.agent,
                        public_key=_read_workspace_json(workspace, args.public_key),
                    )
                    authorizer = _personal_identity(workspace, args.authorized_by, args.identity_key)
                else:
                    change = registry.make_change(
                        operation="revoke_agent_key",
                        agent_id=args.agent,
                        key_id_to_revoke=args.key_id,
                    )
                    authorizer = _personal_identity(workspace, args.authorized_by, args.identity_key)
                approval = registry.approve_change(change, authorizer)
                event = registry.apply_change(change, [approval])
                with EntigramBroker(workspace) as broker:
                    ledger_id = broker.ledger.record_trust_registry_event(
                        event,
                        registry_digest=registry.registry_digest(),
                    )
                result = {
                    "ok": True,
                    "change": change,
                    "event": event,
                    "ledger_id": ledger_id,
                    "next_step": "Review .etg/trust.yaml, then run `etg broker --dir . handoff --accept-contract-change` to lock this already-unlocked change.",
                }
            elif args.trust_command == "recovery-request":
                change = registry.make_change(
                    operation="recover_key",
                    signer_id=args.signer,
                    public_key=_read_workspace_json(workspace, args.public_key),
                )
                path = _write_workspace_json(workspace, args.out, change)
                result = {"ok": True, "change": change, "path": str(path)}
            elif args.trust_command == "approve-change":
                change = _read_workspace_json(workspace, args.change)
                identity = _personal_identity(workspace, args.signer, args.identity_key)
                approval = registry.approve_change(change, identity)
                path = _write_workspace_json(workspace, args.out, approval)
                result = {"ok": True, "approval": approval, "path": str(path)}
            elif args.trust_command == "apply-change":
                change = _read_workspace_json(workspace, args.change)
                approvals = [_read_workspace_json(workspace, path) for path in args.approval]
                event = registry.apply_change(change, approvals)
                with EntigramBroker(workspace) as broker:
                    ledger_id = broker.ledger.record_trust_registry_event(
                        event,
                        registry_digest=registry.registry_digest(),
                    )
                result = {
                    "ok": True,
                    "event": event,
                    "ledger_id": ledger_id,
                    "next_step": "Review .etg/trust.yaml, then run `etg broker --dir . handoff --accept-contract-change` to lock this already-unlocked change.",
                }
            else:
                trust_parser.print_help()
                return
            if getattr(args, "json_output", False):
                print(json.dumps(result, indent=2, sort_keys=True))
            elif args.trust_command == "show":
                print(f"Project trust: {result['registry']['project_id']} ({result['registry_digest'][:12]})")
                for signer in result["registry"]["signers"]:
                    active = sum(1 for key in signer["keys"] if key["state"] == "active")
                    print(f"  {signer['signer_id']} | roles: {', '.join(signer['roles'])} | active keys: {active}")
                for agent in result["registry"].get("agents", []):
                    active = sum(1 for key in agent["keys"] if key["state"] == "active")
                    print(
                        f"  {agent['agent_id']} | runtime: {agent['runtime']} | "
                        f"versions: {', '.join(agent['allowed_versions'])} | active keys: {active}"
                    )
            elif args.trust_command == "root":
                root = result["root"]
                print(f"Signed trust root: {root['project_id']} ({root['root_digest']})")
                print("   Compare this digest independently before running `etg trust pin-root`.")
            else:
                print("✅ Project trust updated.")
                if result.get("next_step"):
                    print(f"   Next: {result['next_step']}")
        except (TrustRegistryError, ValueError, OSError) as exc:
            if getattr(args, "json_output", False):
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2, sort_keys=True))
            else:
                print(f"❌ Trust error: {exc}")
            sys.exit(1)

    elif args.command == "history":
        from entigram.sqlite_ledger.manager import LedgerManager

        workspace = _resolve_workspace_dir(args.dir)
        from entigram.sqlite_ledger.paths import resolve_ledger_path
        manager = LedgerManager(str(resolve_ledger_path(str(workspace))))
        try:
            events = manager.get_workspace_history(limit=args.limit, kind=args.kind)
        finally:
            manager.close()
        if args.json_output:
            print(json.dumps(events, indent=2, sort_keys=True))
        elif not events:
            print("No Entigram provenance events recorded.")
        else:
            print(f"Entigram history — {workspace.name}")
            for event in events:
                actor = event.get("actor") or event.get("agent") or "system"
                print(f"{event['at']} | {event['kind']} | {event['outcome']} | {actor} | {event['summary']}")
                print(f"  {event['event_id']}")

    elif args.command == "provenance":
        from entigram.sqlite_ledger.manager import LedgerManager

        workspace = _resolve_workspace_dir(args.dir)
        from entigram.sqlite_ledger.paths import resolve_ledger_path
        manager = LedgerManager(str(resolve_ledger_path(str(workspace))))
        try:
            event = manager.get_provenance_event(args.event)
        finally:
            manager.close()
        if event is None:
            payload = {"ok": False, "error": f"unknown provenance event: {args.event}"}
            if args.json_output:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                print(f"❌ {payload['error']}")
            sys.exit(1)
        if args.json_output:
            print(json.dumps({"ok": True, "event": event}, indent=2, sort_keys=True))
        else:
            print(f"Provenance: {event['event_id']}")
            print(f"Time: {event['at']}")
            print(f"Kind: {event['kind']}")
            print(f"Actor: {event.get('actor') or 'system'}")
            print(f"Outcome: {event['outcome']}")
            print(json.dumps(event["details"], indent=2, sort_keys=True))

    elif args.command == "action":
        from entigram.broker import EntigramBroker
        from entigram.governance.action_admission import (
            ActionAdmissionEngine,
            ActionContractError,
            LocalActionAuthority,
            agent_attestation_claims,
            action_approval_claims,
            evidence_attestation_claims,
            authority_grant_claims,
        )
        from entigram.governance.trust import ProjectTrustRegistry

        workspace = _resolve_workspace_dir(args.dir)
        authority = LocalActionAuthority(workspace)
        project_trust = ProjectTrustRegistry(workspace)
        try:
            if args.action_command == "init-authority":
                result = authority.initialize()
                if args.json_output:
                    print(json.dumps({"ok": True, "authority": result}, indent=2, sort_keys=True))
                else:
                    print("✅ Local action authority initialized.")
                    print(f"   Key ID: {result['key_id']}")
                    print(f"   Private key: {result['private_key_path']}")
            elif args.action_command == "grant":
                if project_trust.exists():
                    if not args.issuer:
                        raise ValueError("--issuer is required when .etg/trust.yaml is configured")
                    identity = _personal_identity(workspace, args.issuer, args.identity_key)
                    grant = identity.sign(
                        "authority_grant",
                        authority_grant_claims(
                            principal=args.principal,
                            agent_id=args.agent,
                            scopes=args.scope,
                            expires_at=args.expires_at,
                            grant_id=args.grant_id,
                            audience=args.audience,
                            issuer_id=args.issuer,
                        ),
                    )
                else:
                    grant = authority.issue_grant(
                        principal=args.principal,
                        agent_id=args.agent,
                        scopes=args.scope,
                        expires_at=args.expires_at,
                        grant_id=args.grant_id,
                        audience=args.audience,
                    )
                if args.out:
                    path = _write_workspace_json(workspace, args.out, grant)
                    result = {"ok": True, "path": str(path), "grant": grant}
                else:
                    result = {"ok": True, "grant": grant}
                if args.json_output or not args.out:
                    print(json.dumps(result, indent=2, sort_keys=True))
                else:
                    print(f"✅ Authority grant written: {result['path']}")
            elif args.action_command == "approve":
                request = _read_workspace_json(workspace, args.request)
                digests = ActionAdmissionEngine(workspace).action_digests(args.name, request)
                if project_trust.exists():
                    identity = _personal_identity(workspace, args.approver, args.identity_key)
                    approval = identity.sign(
                        "action_approval",
                        action_approval_claims(
                            action_name=args.name,
                            request_id=request["request_id"],
                            approver_id=args.approver,
                            role=args.role,
                            action_digest=digests["request_digest"],
                            evidence_digest=digests["evidence_digest"],
                            expires_at=args.expires_at,
                        ),
                    )
                else:
                    approval = authority.issue_approval(
                        action_name=args.name,
                        request_id=request["request_id"],
                        approver_id=args.approver,
                        role=args.role,
                        action_digest=digests["request_digest"],
                        evidence_digest=digests["evidence_digest"],
                        expires_at=args.expires_at,
                    )
                if args.out:
                    path = _write_workspace_json(workspace, args.out, approval)
                    result = {"ok": True, "path": str(path), "approval": approval}
                else:
                    result = {"ok": True, "approval": approval}
                if args.json_output or not args.out:
                    print(json.dumps(result, indent=2, sort_keys=True))
                else:
                    print(f"✅ Bound action approval written: {result['path']}")
            elif args.action_command == "attest":
                if not project_trust.exists():
                    raise ValueError("agent attest requires .etg/trust.yaml and a human-approved agent enrollment")
                request = _read_workspace_json(workspace, args.request)
                if request.get("agent_id") != args.agent:
                    raise ValueError("--agent must match request.agent_id")
                engine = ActionAdmissionEngine(workspace)
                digests = engine.action_digests(args.name, request)
                identity = _agent_identity(workspace, args.agent, args.runtime, args.identity_key)
                attestation = identity.sign(
                    "action_request",
                    agent_attestation_claims(
                        action_name=args.name,
                        request_id=request["request_id"],
                        request_digest=digests["request_digest"],
                        agent_id=args.agent,
                        runtime=args.runtime,
                        version=args.version,
                        expires_at=args.expires_at,
                        nonce=args.nonce,
                    ),
                )
                if args.out:
                    path = _write_workspace_json(workspace, args.out, attestation)
                    result = {"ok": True, "path": str(path), "attestation": attestation}
                else:
                    result = {"ok": True, "attestation": attestation}
                if args.json_output or not args.out:
                    print(json.dumps(result, indent=2, sort_keys=True))
                else:
                    print(f"✅ Agent request attestation written: {result['path']}")
            elif args.action_command == "attest-evidence":
                if not project_trust.exists():
                    raise ValueError("evidence attest requires .etg/trust.yaml and a trusted evidence issuer")
                request = _read_workspace_json(workspace, args.request)
                evidence = next(
                    (item for item in request.get("evidence", []) if item.get("id") == args.evidence),
                    None,
                )
                if evidence is None:
                    raise ValueError("--evidence must identify an evidence record in the request")
                source = {"kind": args.source_kind}
                if args.source_uri:
                    source["uri"] = args.source_uri
                identity = _personal_identity(workspace, args.issuer, args.identity_key)
                attestation = identity.sign(
                    "evidence_attestation",
                    evidence_attestation_claims(
                        evidence_id=evidence["id"],
                        sha256=evidence["sha256"],
                        observed_at=evidence["observed_at"],
                        source=source,
                    ),
                )
                if args.out:
                    path = _write_workspace_json(workspace, args.out, attestation)
                    result = {"ok": True, "path": str(path), "attestation": attestation}
                else:
                    result = {"ok": True, "attestation": attestation}
                if args.json_output or not args.out:
                    print(json.dumps(result, indent=2, sort_keys=True))
                else:
                    print(f"✅ Evidence attestation written: {result['path']}")
            elif args.action_command == "validate":
                request = _read_workspace_json(workspace, args.request)
                if args.grant:
                    request["authority"] = _read_workspace_json(workspace, args.grant)
                if args.approval:
                    request["approvals"] = [
                        _read_workspace_json(workspace, path)
                        for path in args.approval
                    ]
                if args.agent_attestation:
                    request["agent_attestation"] = _read_workspace_json(workspace, args.agent_attestation)
                for path in args.evidence_attestation:
                    attestation = _read_workspace_json(workspace, path)
                    claims = attestation.get("claims") if isinstance(attestation, dict) else None
                    evidence_id = claims.get("evidence_id") if isinstance(claims, dict) else None
                    matched = next(
                        (item for item in request.get("evidence", []) if item.get("id") == evidence_id),
                        None,
                    )
                    if matched is None:
                        raise ValueError(f"evidence attestation does not match an evidence record: {path}")
                    if "attestation" in matched:
                        raise ValueError(f"multiple attestations supplied for evidence: {evidence_id}")
                    matched["attestation"] = attestation
                with EntigramBroker(workspace) as broker:
                    result = broker.validate_action(args.name, request)
                if args.json_output:
                    print(json.dumps(result, indent=2, sort_keys=True))
                else:
                    print(EntigramBroker.format_action_decision(result))
                if not result.get("ok"):
                    sys.exit(1)
            elif args.action_command == "inspect-patch":
                from entigram.governance.patch_admission import inspect_patch
                from entigram.task_context import task_context_is_ready, task_prepare_required
                from entigram.workspace_lifecycle import load_manifest
                manifest = load_manifest(workspace)
                if task_prepare_required(manifest) and not task_context_is_ready(workspace, manifest):
                    result = {
                        "ok": False,
                        "decision": "deny",
                        "codes": ["TASK_PREPARATION_REQUIRED"],
                        "error": "Prepare the task before inspecting or admitting a patch.",
                        "next_command": "etg task prepare --id <id> --description-file <file>",
                        "scope": "task_bootstrap",
                    }
                else:
                    result = inspect_patch(workspace, protected_paths=tuple(args.protected_path))
                print(json.dumps(result, indent=2, sort_keys=True) if args.json_output else json.dumps(result, indent=2))
                if not result["ok"]:
                    sys.exit(1)
            elif args.action_command == "revoke":
                if project_trust.exists():
                    raise ValueError(
                        "shared grants must be revoked through the trust revoke-grant command so every clone verifies it"
                    )
                with EntigramBroker(workspace) as broker:
                    created = broker.ledger.revoke_action_grant(
                        args.grant_id,
                        revoked_by=args.by,
                        rationale=args.reason,
                    )
                    revocation = broker.ledger.get_action_grant_revocation(args.grant_id)
                result = {
                    "ok": True,
                    "created": created,
                    "revocation": revocation,
                }
                if args.json_output:
                    print(json.dumps(result, indent=2, sort_keys=True))
                elif created:
                    print(f"✅ Authority grant revoked: {args.grant_id}")
                else:
                    print(f"Authority grant was already revoked: {args.grant_id}")
            elif args.action_command == "decisions":
                with EntigramBroker(workspace) as broker:
                    result = broker.ledger.get_action_decisions(
                        action_name=args.name,
                        request_id=args.request_id,
                        limit=args.limit,
                    )
                if args.json_output:
                    print(json.dumps(result, indent=2, sort_keys=True))
                elif not result:
                    print("No action-admission decisions recorded.")
                else:
                    for item in result:
                        print(
                            f"{item['observed_at']} | {item['action_name']} | "
                            f"{item['request_id']} | {item['status']} | {item.get('assurance') or '-'}"
                        )
            else:
                action_parser.print_help()
        except (ActionContractError, ValueError, OSError) as exc:
            if getattr(args, "json_output", False):
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2, sort_keys=True))
            else:
                print(f"❌ Action admission error: {exc}")
            sys.exit(1)

    elif args.command == "task-envelope":
        from entigram.governance.task_envelope import create_envelope, accept_envelope, authorize_execution
        workspace = Path(args.dir).expanduser().resolve()
        try:
            if args.envelope_command == "propose":
                result = create_envelope(
                    workspace,
                    intent=args.intent,
                    proposed_entities=args.entities,
                    invariants=args.invariants,
                    affected_paths=args.paths,
                    validation_commands=args.commands,
                    uncertainty_unknowns=args.uncertainty,
                    agent_id=args.agent,
                )
            elif args.envelope_command == "accept":
                result = accept_envelope(workspace, args.id, args.by)
            else:
                result = authorize_execution(workspace, args.id)
            if args.json_output:
                print(json.dumps(result, indent=2, sort_keys=True))
            elif args.envelope_command == "authorize":
                print("Execution authorized" if result["authorized"] else f"Execution NOT authorized: {result['reason']}")
                if not result["authorized"]:
                    sys.exit(1)
            else:
                print(f"Task envelope {result['envelope_id']} {result.get('status', 'processed')}")
        except (ValueError, OSError) as exc:
            if getattr(args, "json_output", False):
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2, sort_keys=True))
            else:
                print(f"❌ Task envelope error: {exc}")
            sys.exit(1)

    elif args.command == "broker":
        from entigram.broker import EntigramBroker
        workspace = _resolve_workspace_dir(args.dir)
        read_only_status = args.broker_command in ("status", "diff") and getattr(args, "read_only", False)
        try:
            broker = EntigramBroker(args.dir, read_only=read_only_status)
        except (OSError, sqlite3.Error) as exc:
            if not read_only_status:
                raise
            print(f"Read-only broker status unavailable: {exc}", file=sys.stderr)
            sys.exit(1)
        
        if args.broker_command == "decide":
            if getattr(args, "json_output", False):
                from contextlib import redirect_stdout
                from io import StringIO
                with redirect_stdout(StringIO()):
                    success = broker.propose_resolution(args.id, args.type, args.state, args.rationale)
                if success:
                    print(json.dumps({"ok": True, "status": "recorded", "conflict_id": args.id}, indent=2))
                else:
                    print(json.dumps(
                        _halt_response(
                            broker.warden,
                            "DECISION_REJECTED",
                            "Broker rejected the proposed decision.",
                            conflict_id=args.id,
                            entity_type=args.type,
                        ),
                        indent=2,
                        sort_keys=True,
                    ))
                    sys.exit(1)
            elif broker.propose_resolution(args.id, args.type, args.state, args.rationale):
                print(f"✅ Decision '{args.id}' recorded.")
            else:
                sys.exit(1)
        elif args.broker_command == "conflict":
            try:
                states = json.loads(args.states)
            except json.JSONDecodeError as exc:
                if getattr(args, "json_output", False):
                    print(json.dumps({
                        "ok": False,
                        "halt_event": {
                            "halt_code": "INVALID_JSON",
                            "message": "Proposed states must be valid JSON.",
                            "expected_schema": {"states": "JSON object"},
                            "actual_payload": {"states": args.states},
                            "suggested_fix": "Pass --states as a JSON object keyed by agent id.",
                            "details": {"error": str(exc)},
                        },
                    }, indent=2, sort_keys=True))
                else:
                    print(f"❌ Invalid --states JSON: {exc}")
                sys.exit(1)
            if getattr(args, "json_output", False):
                from contextlib import redirect_stdout
                from io import StringIO
                with redirect_stdout(StringIO()):
                    result = broker.report_conflict(args.id, args.type, states, args.agent)
            else:
                result = broker.report_conflict(args.id, args.type, states, args.agent)
            if result:
                # The broker might have auto-resolved it
                decision = broker.check_decision(args.id)
                if getattr(args, "json_output", False):
                    print(json.dumps({
                        "ok": True,
                        "status": "auto_resolved" if decision and "Auto-resolved" in decision.get('rationale', '') else "logged",
                        "conflict_id": args.id,
                    }, indent=2, sort_keys=True))
                elif decision and "Auto-resolved" in decision.get('rationale', ''):
                    print(f"✅ Conflict '{args.id}' was auto-resolved by Policy.")
                else:
                    print(f"✅ Conflict '{args.id}' reported and logged for review.")
            else:
                if getattr(args, "json_output", False):
                    print(json.dumps(
                        _halt_response(
                            broker.warden,
                            "CONFLICT_REJECTED",
                            "Broker rejected the reported conflict.",
                            conflict_id=args.id,
                            entity_type=args.type,
                        ),
                        indent=2,
                        sort_keys=True,
                    ))
                sys.exit(1)
        elif args.broker_command == "check":
            decision = broker.check_decision(args.id)
            if decision:
                print(f"FOUND: {decision['state']} (Rationale: {decision['rationale']})")
            else:
                print("NOT_FOUND")
        elif args.broker_command == "conflicts":
            conflicts = broker.ledger.get_pending_conflicts()
            if not conflicts:
                print("No pending conflicts.")
            for c in conflicts:
                print(f"[{c['timestamp']}] ID: {c['conflict_id']} | Type: {c['entity_type']} | Agents: {c['source_agents']}")
                print(f"  Proposed States: {c['proposed_states']}")
        elif args.broker_command == "resolutions":
            resolutions = broker.ledger.get_all_resolutions()
            if not resolutions:
                print("No resolutions found.")
            for r in resolutions:
                print(f"[{r['timestamp']}] ID: {r['conflict_id']} (v{r['version']}) | State: {r['state']}")
                print(f"  Rationale: {r['rationale']}")
        elif args.broker_command == "validate":
            result = broker.validate_model()
            if result['valid']:
                e_warns = result.get("expectation_warnings", [])
                print(f"✅ Model valid: {result['entity_count']} entities, {result['relationship_count']} rels.")
                if e_warns:
                    print(f"⚠️  {len(e_warns)} expectation-to-test mapping warning(s):")
                    for w in e_warns:
                        print(f"   [{w['code']}] {w['message']}")
                elif not result.get("expectation_count", 0):
                    print("   Behavioral verification: UNMODELED. Add expectations and validation checks.")
                elif not result.get("expectation_warnings"):
                    print("   ✅ All modeled expectations have resolvable validation_check paths.")
            else:
                print(f"❌ Model invalid: {result['error']}")
                sys.exit(1)
        elif args.broker_command == "agent-register":
            try:
                ok = broker.ledger.record_agent(
                    args.agent,
                    agent_class=getattr(args, "agent_class", None),
                    provider=getattr(args, "provider", None),
                    model=getattr(args, "model", None),
                    reliability_score=getattr(args, "score", 0.5),
                    capability_scores=_parse_score_pairs(getattr(args, "capability", [])),
                    allowed_task_classes=_split_classes(getattr(args, "allow", [])),
                    restricted_task_classes=_split_classes(getattr(args, "restrict", [])),
                    last_workspace_seen=str(Path(args.dir).expanduser().resolve()),
                    notes=getattr(args, "notes", None),
                )
            except ValueError as exc:
                print(str(exc))
                sys.exit(1)
            agent = broker.ledger.get_agent(args.agent)
            if getattr(args, "json_output", False):
                print(json.dumps({"ok": ok, "agent": agent}, indent=2, sort_keys=True))
            elif ok:
                print(f"✅ Agent registered: {args.agent} (score {agent['reliability_score']:.2f})")
            else:
                sys.exit(1)
        elif args.broker_command == "agent-list":
            agents = broker.ledger.get_agents()
            if getattr(args, "json_output", False):
                print(json.dumps(agents, indent=2, sort_keys=True))
            elif not agents:
                print("No agents registered.")
            else:
                for agent in agents:
                    print(
                        f"{agent['agent_id']} | score={agent['reliability_score']:.2f} "
                        f"| class={agent.get('agent_class') or '-'} | model={agent.get('model') or '-'}"
                    )
        elif args.broker_command == "reviewer-create":
            from entigram.reviewer_personas import create_reviewer_persona

            result = create_reviewer_persona(
                Path(args.dir).expanduser().resolve(),
                persona_id=args.id,
                name=args.name,
                runtime=args.runtime,
                context=args.context,
                requested_by=args.requested_by,
                approved_by=args.approved_by,
            )
            if result.get("ok"):
                persona = result["persona"]
                broker.ledger.record_agent(
                    result["persona_id"], agent_class="reviewer", provider=persona["runtime"],
                    model=persona["runtime"].title(), reliability_score=0.75,
                    capability_scores={"read_only": 0.75}, allowed_task_classes=["read_only"],
                    notes=f"Locally confirmed reviewer persona created by {persona['requested_by']}.",
                )
            if getattr(args, "json_output", False):
                print(json.dumps(result, indent=2, sort_keys=True))
            elif result.get("ok"):
                print(f"✅ Reviewer created: {result['persona_id']}")
            elif result.get("questions"):
                for question in result["questions"]:
                    print(f"? {question}")
            else:
                print(f"❌ Reviewer was not created: {result.get('reason')}")
            if not result.get("ok"):
                sys.exit(1)
        elif args.broker_command == "task-enqueue":
            try:
                details = _parse_json_arg(getattr(args, "details", None), default={})
                ok = broker.ledger.enqueue_agent_task(
                    args.id,
                    args.title,
                    args.task_type,
                    risk_level=args.risk,
                    required_score=getattr(args, "required_score", None),
                    details=details,
                )
            except ValueError as exc:
                print(str(exc))
                sys.exit(1)
            task = broker.ledger.get_agent_task(args.id)
            if getattr(args, "json_output", False):
                print(json.dumps({"ok": ok, "task": task}, indent=2, sort_keys=True))
            elif ok:
                print(
                    f"✅ Task queued: {args.id} "
                    f"({task['risk_level']}, requires {task['required_score']:.2f})"
                )
            else:
                sys.exit(1)
        elif args.broker_command == "task-request":
            try:
                result = broker.ledger.request_agent_task(
                    args.id, args.title, args.task_type,
                    entity_id=args.entity,
                    workspace_id=args.workspace,
                    requested_by=args.requested_by,
                    idempotency_key=args.idempotency_key,
                    target_agent_id=getattr(args, "agent", None),
                    risk_level=args.risk,
                    required_score=getattr(args, "required_score", None),
                    details=_parse_json_arg(getattr(args, "details", None), default={}),
                    approval_status=args.approval,
                    action_contract_ref=getattr(args, "action_contract", None),
                )
            except ValueError as exc:
                print(str(exc))
                sys.exit(1)
            if getattr(args, "json_output", False):
                print(json.dumps(result, indent=2, sort_keys=True))
            elif result.get("ok"):
                print(f"✅ Task {'requested' if result.get('created') else 'already recorded'}: {args.id}")
            else:
                print(f"❌ Task request rejected: {result.get('reason')}")
            if not result.get("ok"):
                sys.exit(1)
        elif args.broker_command == "task-session":
            result = broker.ledger.register_agent_session(args.id, args.agent, args.workspace)
            if getattr(args, "json_output", False):
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                print(f"Session {args.id} {'registered' if result['ok'] else 'rejected: ' + result['reason']}")
            if not result["ok"]:
                sys.exit(1)
        elif args.broker_command == "task-inbox":
            interval = max(5.0, float(args.interval))
            previous = None
            while True:
                session = broker.ledger.get_agent_session(args.session)
                if not session:
                    result = {"ok": False, "reason": "SESSION_NOT_REGISTERED"}
                else:
                    broker.ledger.register_agent_session(args.session, session["agent_id"], session["workspace_id"])
                    result = broker.ledger.get_agent_inbox(args.session)
                if not result["ok"]:
                    print(json.dumps(result, sort_keys=True) if args.json_output else result["reason"])
                    sys.exit(1)
                fingerprint = tuple((task["task_id"], task["updated_at"]) for task in result["tasks"])
                if fingerprint != previous or not args.watch:
                    if args.json_output:
                        print(json.dumps(result, sort_keys=True), flush=True)
                    elif result["tasks"]:
                        for task in result["tasks"]:
                            print(f"{task['task_id']} | {task['title']} | offered to {args.session}", flush=True)
                    elif not args.watch:
                        print("No work offered to this session.")
                previous = fingerprint
                if not args.watch:
                    break
                time.sleep(interval)
        elif args.broker_command == "task-handoff":
            result = broker.ledger.handoff_agent_task(
                args.id, args.from_agent, args.from_session, args.to_agent, args.to_session, args.summary
            )
            if getattr(args, "json_output", False):
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                print(f"Task {args.id} {'offered to ' + args.to_session if result['ok'] else 'handoff rejected: ' + result['reason']}")
            if not result["ok"]:
                sys.exit(1)
        elif args.broker_command == "task-assign":
            result = broker.ledger.assign_agent_task(args.id, args.agent)
            if getattr(args, "json_output", False):
                print(json.dumps(result, indent=2, sort_keys=True))
            elif result.get("ok"):
                print(f"✅ Assigned {args.id} to {args.agent}: {result['rationale']}")
            else:
                if result.get("serious_conflict"):
                    print("⚠️  Serious assignment conflict recorded for human resolution.")
                print(f"❌ Assignment rejected: {result.get('rationale') or result.get('reason')}")
            if not result.get("ok"):
                sys.exit(1)
        elif args.broker_command == "task-claim":
            result = broker.ledger.claim_agent_task(args.id, args.agent, lease_seconds=args.lease_seconds, session_id=args.session)
            if getattr(args, "json_output", False):
                print(json.dumps(result, indent=2, sort_keys=True))
            elif result.get("ok"):
                print(f"✅ Claimed {args.id} for {args.agent}")
            else:
                print(f"❌ Claim rejected: {result.get('reason')}")
            if not result.get("ok"):
                sys.exit(1)
        elif args.broker_command == "task-heartbeat":
            result = broker.ledger.heartbeat_agent_task(args.id, args.agent, lease_seconds=args.lease_seconds, summary=args.summary, session_id=args.session)
            if getattr(args, "json_output", False):
                print(json.dumps(result, indent=2, sort_keys=True))
            elif result.get("ok"):
                print(f"✅ Heartbeat recorded for {args.id}")
            else:
                print(f"❌ Heartbeat rejected: {result.get('reason')}")
            if not result.get("ok"):
                sys.exit(1)
        elif args.broker_command == "task-complete":
            result = broker.ledger.complete_agent_task(args.id, args.agent, args.summary, session_id=args.session)
            if getattr(args, "json_output", False):
                print(json.dumps(result, indent=2, sort_keys=True))
            elif result.get("ok"):
                print(f"✅ Completed {args.id}")
            else:
                print(f"❌ Completion rejected: {result.get('reason')}")
            if not result.get("ok"):
                sys.exit(1)
        elif args.broker_command == "task-fail":
            result = broker.ledger.fail_agent_task(args.id, args.agent, args.summary, retryable=args.retryable, session_id=args.session)
            if getattr(args, "json_output", False):
                print(json.dumps(result, indent=2, sort_keys=True))
            elif result.get("ok"):
                print(f"✅ Failure recorded for {args.id}")
            else:
                print(f"❌ Failure rejected: {result.get('reason')}")
            if not result.get("ok"):
                sys.exit(1)
        elif args.broker_command == "task-review":
            result = broker.ledger.request_task_review(args.id, args.actor, args.summary)
            if getattr(args, "json_output", False):
                print(json.dumps(result, indent=2, sort_keys=True))
            elif result.get("ok"):
                print(f"⚠️  {args.id} now needs operator review")
            else:
                print(f"❌ Review escalation rejected: {result.get('reason')}")
            if not result.get("ok"):
                sys.exit(1)
        elif args.broker_command == "task-approve":
            task = broker.ledger.get_agent_task(args.id)
            if not task:
                result = {"ok": False, "reason": "TASK_NOT_FOUND"}
            else:
                try:
                    identity = _personal_identity(workspace, args.signer, args.identity_key)
                    claims = broker.ledger.task_approval_claims(
                        task, args.summary, f"approval-{uuid.uuid4()}"
                    )
                    result = broker.ledger.approve_agent_task(
                        args.id, identity.sign("task_approval", claims), args.summary
                    )
                except (ValueError, OSError) as exc:
                    result = {"ok": False, "reason": "TASK_APPROVAL_SIGNING_FAILED", "details": str(exc)}
            if getattr(args, "json_output", False):
                print(json.dumps(result, indent=2, sort_keys=True))
            elif result.get("ok"):
                print(f"✅ Approved {args.id}; it is ready for capability-gated assignment.")
            else:
                print(f"❌ Approval rejected: {result.get('reason')}")
            if not result.get("ok"):
                sys.exit(1)
        elif args.broker_command == "task-dismiss":
            result = broker.ledger.dismiss_agent_task(args.id, args.actor, args.summary)
            if getattr(args, "json_output", False):
                print(json.dumps(result, indent=2, sort_keys=True))
            elif result.get("ok"):
                print(f"✅ Closed {args.id}")
            else:
                print(f"❌ Close rejected: {result.get('reason')}")
            if not result.get("ok"):
                sys.exit(1)
        elif args.broker_command == "task-events":
            events = broker.ledger.get_agent_task_events(args.id)
            if getattr(args, "json_output", False):
                print(json.dumps(events, indent=2, sort_keys=True))
            elif not events:
                print("No task events found.")
            else:
                for event in events:
                    print(f"{event['observed_at']} | {event['event_type']} | {event['actor_id']} | {event['summary']}")
        elif args.broker_command == "task-list":
            tasks = broker.ledger.get_agent_tasks(status=getattr(args, "status", None))
            if getattr(args, "json_output", False):
                print(json.dumps(tasks, indent=2, sort_keys=True))
            elif not tasks:
                print("No agent tasks found.")
            else:
                for task in tasks:
                    owner = task.get("assigned_agent_id") or "-"
                    print(
                        f"{task['task_id']} | {task['status']} | {task['risk_level']} "
                        f"| requires={task['required_score']:.2f} | agent={owner} | {task['title']}"
                    )
        elif args.broker_command == "task-recover-expired":
            tasks = broker.ledger.recover_expired_agent_tasks()
            if getattr(args, "json_output", False):
                print(json.dumps({"ok": True, "recovered": tasks}, indent=2, sort_keys=True))
            elif tasks:
                print(f"↻ Recovered {len(tasks)} expired task{'s' if len(tasks) != 1 else ''} for resume.")
            else:
                print("No expired task leases to recover.")
        elif args.broker_command == "task-dispatch":
            from entigram.agent_dispatch import AgentTaskDispatcher

            interval = max(5.0, float(args.interval))
            dispatcher = AgentTaskDispatcher(
                broker.ledger,
                getattr(args, "workspace_root", None) or args.dir,
            )
            while True:
                outcomes = dispatcher.dispatch_once(agent_id=getattr(args, "agent", None))
                if getattr(args, "json_output", False):
                    print(json.dumps({"ok": True, "outcomes": outcomes}, indent=2, sort_keys=True))
                elif outcomes:
                    for outcome in outcomes:
                        if outcome.get("ok"):
                            print(f"✅ Completed {outcome['task_id']} in {outcome['workspace']}")
                        else:
                            print(f"⚠️  Did not dispatch {outcome['task_id']}: {outcome.get('reason')}")
                elif not getattr(args, "watch", False):
                    print("No eligible assigned tasks to dispatch.")
                if not getattr(args, "watch", False):
                    break
                time.sleep(interval)
        elif args.broker_command == "hibernate":
            plan = broker.ledger.record_agent_hibernation(
                args.agent,
                run_id=getattr(args, "run_id", None),
                token_threshold=getattr(args, "token_threshold", None),
                remaining_tokens=getattr(args, "remaining_tokens", None),
                refresh_window_end=getattr(args, "refresh_window_end", None),
                resume_after=getattr(args, "resume_after", None),
                checkpoint_summary=args.summary,
                next_action=getattr(args, "next_action", None),
                pending_task_ids=getattr(args, "pending_task", []),
            )
            if getattr(args, "json_output", False):
                print(json.dumps({"ok": True, "hibernate": plan}, indent=2, sort_keys=True))
            else:
                print(f"💤 Hibernation checkpoint recorded: {plan['hibernate_id']}")
                print(f"   Resume after: {plan.get('resume_after') or 'external scheduler decides'}")
                print(f"   Next action: {plan.get('next_action')}")
        elif args.broker_command == "resume":
            plan = broker.ledger.get_resume_plan(agent_id=getattr(args, "agent", None))
            if plan and getattr(args, "mark_resumed", False):
                broker.ledger.mark_hibernation_resumed(plan["hibernate_id"])
                plan["status"] = "Resumed"
            if getattr(args, "json_output", False):
                print(json.dumps({"ok": bool(plan), "resume": plan}, indent=2, sort_keys=True))
            elif not plan:
                print("No hibernated checkpoint is ready to resume.")
            else:
                print(f"🔁 Resume checkpoint: {plan['hibernate_id']} ({plan['agent_id']})")
                print(f"   Summary: {plan.get('checkpoint_summary')}")
                print(f"   Next action: {plan.get('next_action')}")
                pending = ", ".join(plan.get("pending_task_ids") or [])
                if pending:
                    print(f"   Pending tasks: {pending}")
        elif args.broker_command == "preflight":
            impact = broker.analyze_impact(args.file)
            preflight = _build_agent_preflight(args.dir, args.file, impact)
            if getattr(args, "json_output", False):
                print(json.dumps(preflight, indent=2, sort_keys=True))
            else:
                print(_format_agent_preflight(preflight))
        elif args.broker_command == "impact":
            impact = broker.analyze_impact(args.file)
            print(json.dumps(impact, indent=2))
        elif args.broker_command in ("commission", "commissioner"):
            result = broker.commission(
                proofs=args.proof,
                blocked_checks=getattr(args, "blocked", []),
                agent_id=getattr(args, "agent", None),
            )
            if args.json_output:
                print(json.dumps(result, indent=2))
            else:
                print(broker.format_commission(result))
            if not result["valid"]:
                sys.exit(1)
        elif args.broker_command in ("guard", "verify"):
            result = broker.expectation_guard(
                proofs=getattr(args, "proof", []),
                blocked_checks=getattr(args, "blocked", []),
                agent_id=getattr(args, "agent", None),
                expectation_name=getattr(args, "expectation", None),
                run_validation_checks=not getattr(args, "no_run", False),
                timeout=getattr(args, "timeout", 120),
            )
            if args.json_output:
                print(json.dumps(result, indent=2))
            else:
                print(broker.format_expectation_guard(result))
            if not result["valid"]:
                sys.exit(1)
        elif args.broker_command == "deliver":
            result = broker.commission_and_record(
                proofs=args.proof,
                blocked_checks=getattr(args, "blocked", []),
                agent_id=getattr(args, "agent", None),
                expectation_name=getattr(args, "expectation", None),
                artifact_paths=getattr(args, "artifact", []),
                artifact_role=getattr(args, "artifact_role", "delivery_artifact"),
            )
            if args.json_output:
                print(json.dumps(result, indent=2))
            else:
                print(broker.format_commission(result))
                if result["valid"]:
                    snap = result.get("snapshot_id", "unknown")
                    ts = result.get("trust_score", {})
                    grade = ts.get("grade", "?")
                    score = ts.get("score", 0.0)
                    print(f"\n📦 Delivery snapshot: {snap}")
                    print(_format_trust_score(ts))
                    bkd = ts.get("breakdown", {})
                    for k, v in bkd.items():
                        if isinstance(v, (int, float)):
                            print(f"   {k}: {v:.0%}")
                        else:
                            print(f"   {k}: {v}")
                    print("✅ Handoff gate: PASSED. Modeled checks are verified; delivery integrity is anchored." if result.get("verification_status") == "verified" else "Delivery integrity: anchored. Behavioral verification: " + result.get("verification_status", "unmodeled") + ".")
                else:
                    ts = result.get("trust_score", {})
                    if ts:
                        print("\n" + _format_trust_score(ts))
                    print("\n❌ Handoff gate: FAILED. Resolve missing proofs before delivering.")
            if not result["valid"]:
                sys.exit(1)
        elif args.broker_command in ("status", "diff"):
            progress = None
            if not args.json_output:
                def progress(phase):
                    print(f"Broker status: {phase}...", flush=True)

            try:
                result = broker.delivery_status(
                    artifact_paths=getattr(args, "artifact", []),
                    artifact_role=getattr(args, "artifact_role", "delivery_artifact"),
                    progress=progress,
                )
            except (OSError, sqlite3.Error) as exc:
                if not read_only_status:
                    raise
                print(f"Read-only broker status unavailable: {exc}", file=sys.stderr)
                sys.exit(1)
            if args.json_output:
                print(json.dumps(result, indent=2))
            else:
                print(broker.format_delivery_status(result))
            if result.get("needs_recommission"):
                sys.exit(1)
        elif args.broker_command == "export-audit":
            bundle = broker.export_audit_bundle(
                out_path=getattr(args, "out", None),
                signing_key_path=getattr(args, "signing_key", None),
            )
            if args.json_output:
                print(json.dumps(bundle, indent=2, sort_keys=True))
            else:
                if bundle.get("path"):
                    print(f"📦 Audit bundle: {bundle['path']}")
                print(f"🔏 SHA-256: {bundle['sha256']}")
                sig = bundle.get("signature", {})
                print(f"Signature: {sig.get('type', 'unknown')} ({sig.get('key_id', 'unknown')})")
                print(f"Signing key: {bundle.get('signing_key_path', 'unknown')}")
        elif args.broker_command == "resolve":
            # Run missing proof commands and record outcomes
            checklist = broker.commission()
            if checklist["valid"]:
                print("✅ Commissioner: all expectations already have proof. Nothing to resolve.")
            else:
                missing = [
                    item for item in checklist["items"]
                    if item["status"] not in ("passed", "blocked")
                ]
                agent_id = getattr(args, "agent", None)
                if getattr(args, "run_missing_proofs", False):
                    import subprocess
                    import shlex
                    results = []
                    for item in missing:
                        cmd = item.get("validation_check", "")
                        if not cmd:
                            continue
                        print(f"▶ Running: {cmd}")
                        try:
                            try:
                                cmd_args = shlex.split(cmd)
                            except ValueError as e:
                                broker.ledger.record_delivery_evidence(
                                    evidence_type="test_run",
                                    artifact_ref=cmd,
                                    expectation_name=item["name"],
                                    command=cmd,
                                    result_summary=f"Invalid validation command: {e}",
                                    passed=False,
                                    agent_id=agent_id,
                                )
                                results.append({"name": item["name"], "passed": False, "command": cmd})
                                print(f"  ❌ INVALID COMMAND: {item['name']} ({e})")
                                continue
                            if not cmd_args:
                                continue
                            if cmd_args[0] in {"python", "python3"}:
                                cmd_args = [sys.executable] + cmd_args[1:]
                            elif cmd_args[0].split("::", 1)[0].endswith(".py"):
                                cmd_args = [sys.executable] + cmd_args
                            proc = subprocess.run(
                                cmd_args,
                                capture_output=True,
                                text=True,
                                timeout=getattr(args, "timeout", 120),
                                cwd=str(broker.target_dir),
                            )
                            passed = proc.returncode == 0
                            summary = (proc.stdout + proc.stderr).strip()[:500]
                            broker.ledger.record_delivery_evidence(
                                evidence_type="test_run",
                                artifact_ref=cmd,
                                expectation_name=item["name"],
                                command=cmd,
                                result_summary=summary,
                                passed=passed,
                                agent_id=agent_id,
                            )
                            status = "✅ PASS" if passed else "❌ FAIL"
                            print(f"  {status}: {item['name']}")
                            results.append({"name": item["name"], "passed": passed, "command": cmd})
                        except FileNotFoundError as e:
                            print(f"  ❌ COMMAND NOT FOUND: {item['name']} ({cmd})")
                            broker.ledger.record_delivery_evidence(
                                evidence_type="test_run",
                                artifact_ref=cmd,
                                expectation_name=item["name"],
                                command=cmd,
                                result_summary=str(e),
                                passed=False,
                                agent_id=agent_id,
                            )
                            results.append({"name": item["name"], "passed": False, "command": cmd})
                        except subprocess.TimeoutExpired:
                            print(f"  ⏰ TIMEOUT: {item['name']} ({cmd})")
                            broker.ledger.record_delivery_evidence(
                                evidence_type="test_run",
                                artifact_ref=cmd,
                                expectation_name=item["name"],
                                command=cmd,
                                result_summary=f"Timeout after {getattr(args, 'timeout', 120)}s",
                                passed=False,
                                agent_id=agent_id,
                            )
                            results.append({"name": item["name"], "passed": False, "command": cmd})
                    all_passed = all(r["passed"] for r in results) if results else False
                    if all_passed:
                        print("\n✅ All missing proofs resolved. Run 'etg broker deliver' to anchor this delivery.")
                    else:
                        print("\n⚠️  Some proofs failed. Address failures before delivering.")
                        if args.json_output:
                            print(json.dumps(results, indent=2))
                        sys.exit(1)
                else:
                    print(f"Commissioner: {len(missing)} expectation(s) need proof:")
                    for item in missing:
                        print(f"  TODO {item['name']}: {item['validation_check']}")
                    print("\nRun with --run-missing-proofs to execute and record them.")
                    sys.exit(1)
        elif args.broker_command in {"handoff", "recommission"}:
            from entigram.governance.warden import Warden
            json_output = getattr(args, "json_output", False)
            is_recommission = args.broker_command == "recommission"
            accepted_contract_change = bool(getattr(args, "accept_contract_change", False))
            if is_recommission and not accepted_contract_change:
                message = (
                    "Recommission refused: explicitly pass "
                    "--accept-contract-change after reviewing the governed contract diff."
                )
                if json_output:
                    print(json.dumps({"ok": False, "error": message}, indent=2))
                else:
                    print(message)
                sys.exit(1)
            adapter_status = broker.active_agent_adapter_status()
            report = {"adapter_enforcement": adapter_status}
            if not adapter_status["ok"]:
                if json_output:
                    print(json.dumps(report, indent=2, sort_keys=True))
                else:
                    print("Handoff refused: workspace-agent lifecycle enforcement is required.")
                    print(adapter_status["next_action"])
                sys.exit(1)
            warden = Warden(args.dir)

            if not json_output:
                print("Step 1/5: warden verify")
            warden_valid = warden.verify_integrity(
                emit_human=not json_output,
                allow_unlocked=(accepted_contract_change and not warden.is_locked()),
            )
            report["warden_verify"] = {
                "ok": warden_valid,
                "halt_event": (
                    warden.last_halt_event.to_dict()
                    if warden.last_halt_event is not None
                    else None
                ),
            }
            if not warden_valid:
                if json_output:
                    print(json.dumps(report, indent=2, sort_keys=True))
                else:
                    print(
                        "Handoff refused: governed schema or ontology drifted after the "
                        "last lock. Restore it, or explicitly run `etg warden unlock` "
                        "before an authorized contract change."
                    )
                sys.exit(1)

            pending_contract_change = warden.has_pending_contract_change()
            report["contract_change"] = {
                "pending": pending_contract_change,
                "accepted": accepted_contract_change,
                "differences": warden.integrity_state().get("differences", []),
            }
            if pending_contract_change and not accepted_contract_change:
                if json_output:
                    print(json.dumps(report, indent=2, sort_keys=True))
                else:
                    print(
                        "Handoff refused: `warden unlock` marked a pending contract change. "
                        "Review the schema/ontology diff and repeat with "
                        "--accept-contract-change to authorize the new lock."
                    )
                sys.exit(1)

            # Pin the exact contract reviewed at the start of handoff. This is
            # needed even after an authorized unlock, when no stored lock exists
            # to catch a validation command that mutates the schema.
            pre_guard_fingerprint = warden.generate_fingerprint()
            manifest_backup = (
                warden.manifest_path.read_bytes()
                if warden.manifest_path.exists()
                else None
            )

            if not json_output:
                print("\nStep 2/5: broker guard")
            guard_result = broker.expectation_guard(
                proofs=getattr(args, "proof", []),
                blocked_checks=getattr(args, "blocked", []),
                agent_id=getattr(args, "agent", None),
            )
            report["guard"] = guard_result
            if not json_output:
                print(broker.format_expectation_guard(guard_result))
            if not guard_result["valid"]:
                if json_output:
                    print(json.dumps(report, indent=2, sort_keys=True))
                sys.exit(1)

            if not json_output:
                print("\nStep 3/5: warden compare-and-lock")
            try:
                if json_output:
                    from contextlib import redirect_stdout
                    from io import StringIO
                    with redirect_stdout(StringIO()):
                        warden.lock_fingerprint(
                            require_existing_match=True,
                            expected_fingerprint=pre_guard_fingerprint,
                        )
                else:
                    warden.lock_fingerprint(
                        require_existing_match=True,
                        expected_fingerprint=pre_guard_fingerprint,
                    )
                report["warden_lock"] = {"ok": True}
            except RuntimeError as exc:
                report["warden_lock"] = {"ok": False, "error": str(exc)}
                if json_output:
                    print(json.dumps(report, indent=2, sort_keys=True))
                else:
                    print(f"Handoff refused: {exc}")
                sys.exit(1)

            if not json_output:
                print("\nStep 4/5: broker deliver")
            deliver_result = broker.commission_and_record(
                proofs=getattr(args, "proof", []),
                blocked_checks=getattr(args, "blocked", []),
                agent_id=getattr(args, "agent", None),
                artifact_paths=getattr(args, "artifact", []),
                artifact_role=getattr(args, "artifact_role", "delivery_artifact"),
            )
            report["deliver"] = deliver_result
            if not json_output:
                print(broker.format_commission(deliver_result))
                if deliver_result["valid"]:
                    snap = deliver_result.get("snapshot_id", "unknown")
                    ts = deliver_result.get("trust_score", {})
                    print(f"\nDelivery snapshot: {snap}")
                    print(_format_trust_score(ts))
                else:
                    print("\nHandoff gate: FAILED. Resolve missing proofs before delivering.")
            if not deliver_result["valid"]:
                # Locking is part of the handoff transaction.  If delivery or
                # its proof gate fails, restore the pre-handoff manifest so a
                # retry sees the same authorized/unlocked state.
                if manifest_backup is not None:
                    warden.manifest_path.write_bytes(manifest_backup)
                if json_output:
                    print(json.dumps(report, indent=2, sort_keys=True))
                sys.exit(1)

            if not json_output:
                print("\nStep 5/5: broker status")
            status_result = broker.delivery_status(
                artifact_paths=getattr(args, "artifact", []),
                artifact_role=getattr(args, "artifact_role", "delivery_artifact"),
            )
            report["status"] = status_result
            if json_output:
                print(json.dumps(report, indent=2, sort_keys=True))
            else:
                print(broker.format_delivery_status(status_result))
            if status_result.get("needs_recommission"):
                sys.exit(1)
        elif args.broker_command == "add-package":
            if broker.add_package(args.name):
                print(f"✅ Package '{args.name}' added to manifest.")
            else:
                sys.exit(1)
        elif args.broker_command == "sense":
            conflicts = broker.sense_all()
            if not conflicts:
                print("✅ No cross-domain contradictions detected.")
            else:
                print(f"⚠️  Detected {len(conflicts)} contradictions:")
                for c in conflicts:
                    print(f" - {c['id']}: {c['rationale']}")
                    print(f"   States: {c['proposed_states']}")
        elif args.broker_command == "sync":
            broker.sync_resolutions()
            print("✅ Domain states synchronized with human resolutions.")
        elif args.broker_command == "align":
            if broker.authorize_alignment(
                args.src_dom,
                args.tgt_dom,
                args.src_con,
                args.tgt_con,
                args.conf,
                args.rat,
                verified_by=args.reviewer,
                source_artifact=args.evidence,
                validate_schema=True,
            ):
                print(f"✅ Alignment Authorized.")
            else:
                sys.exit(1)
        elif args.broker_command == "synonym":
            if args.add:
                try:
                    term, synonym = args.add.split(",")
                    if broker.ledger.record_synonym(term, synonym, args.conf):
                        print(f"✅ Synonym added: {term} <-> {synonym} ({args.conf})")
                    else:
                        sys.exit(1)
                except ValueError:
                    print("❌ Invalid format for --add. Use 'term,synonym'.")
                    sys.exit(1)
            elif args.list:
                syns = broker.ledger.get_synonyms()
                if not syns:
                    print("No synonyms recorded.")
                else:
                    print("Global Synonym Ledger:")
                    for s in syns:
                        print(f" - {s['term']} <-> {s['synonym']} ({s['confidence']})")
            else:
                synonym_parser.print_help()
        elif args.broker_command == "export-alignments":
            output = broker.export_alignments(args.domain)
            if output:
                print(output)
            else:
                print("No alignments found.")
        elif args.broker_command == "import-alignments":
            count = broker.import_alignments(args.file)
            print(f"✅ Successfully imported and authorized {count} alignments from {args.file}")
        elif args.broker_command == "negotiate":
            proposals = broker.negotiate_alignments(args.src, args.tgt, args.threshold)
            if not proposals:
                print("No alignment proposals found above threshold.")
            else:
                print(f"Found {len(proposals)} alignment proposals:")
                for p in proposals:
                    print(f" - [{p['confidence']}] {p['source_concept']} <-> {p['target_concept']}")
                    print(f"   Rationale: {p['rationale']}")
        elif args.broker_command == "negotiate-auto":
            proposals = broker.negotiate_alignments(args.src, args.tgt, args.threshold)
            count = 0
            for p in proposals:
                if broker.propose_alignment(
                    source_domain=args.src_dom,
                    target_domain=args.tgt_dom,
                    source_concept=p['source_concept'],
                    target_concept=p['target_concept'],
                    confidence=p['confidence'],
                    rationale=f"Negotiated proposal: {p['rationale']}",
                    source_artifact=f"{args.src}::{args.tgt}",
                ):
                    print(f"✅ Proposed: {p['source_concept']} <-> {p['target_concept']} ({p['confidence']})")
                    count += 1
            print(f"\n✅ Recorded {count} alignment proposals between {args.src_dom} and {args.tgt_dom}.")
        elif args.broker_command == "mesh":
            from entigram.sensing.partner_mesh import PartnerMesh
            mesh = PartnerMesh(args.dir)
            results = mesh.mesh_directory(args.data, auto_align_threshold=args.threshold)
            print(json.dumps(results, indent=2))
        elif args.broker_command == "scan":
            from entigram.governance.sentinel import SentinelScanner
            scanner = SentinelScanner(args.dir)
            if args.package:
                results = {args.package: scanner.scan_package(args.package)}
            else:
                results = scanner.scan_all()
            
            if "status" in results and results["status"] == "no_packages_found":
                print("No packages found to scan.")
            else:
                total_vulns = 0
                total_suppressed = 0
                for pkg, result in results.items():
                    vulns = result.get("vulnerabilities", [])
                    suppressed = result.get("suppressed", [])
                    total_vulns += len(vulns)
                    total_suppressed += len(suppressed)
                    if vulns:
                        pkg_type = "Standard" if result["is_standard"] else "Custom"
                        print(f"\n🛡️  Sentinel Scan: {pkg} ({pkg_type} Package)")
                        for v in vulns:
                            print(f"  [{v['severity']}] {v['id']}: {v['description']}")
                            if v.get("artifact"):
                                print(f"    Location: {v['artifact']}:{v.get('line', '?')}:{v.get('column', '?')}")
                            if v.get("fingerprint"):
                                print(f"    Fingerprint: {v['fingerprint']}")
                    if suppressed:
                        print(f"\n📝 Sentinel Suppressions: {pkg}")
                        for finding in suppressed:
                            suppression = finding["suppression"]
                            print(f"  [SUPPRESSED] {finding['id']}: {finding['description']}")
                            if finding.get("artifact"):
                                print(
                                    f"    Location: {finding['artifact']}:"
                                    f"{finding.get('line', '?')}:{finding.get('column', '?')}"
                                )
                            print(f"    Rationale: {suppression['rationale']}")
                            print(
                                f"    Authorized by: {suppression['authorized_by']} "
                                f"at {suppression['authorized_at']}"
                            )
                
                if total_vulns == 0:
                    print("✅ Sentinel policy scan: no active findings in configured rules.")
                    print(
                        "   Coverage note: this is package/schema linting, not a repository "
                        "malware, dependency, or general vulnerability scan."
                    )
                else:
                    print(f"\n⚠️  Sentinel policy scan: found {total_vulns} active finding(s).")
                    print("   To bypass custom package warnings, use: broker bypass --package <pkg> --id <id> --rationale \"<reason>\"")
                    print(
                        "   To suppress one reviewed occurrence, use: broker suppress "
                        "--package <pkg> --id <id> --fingerprint <sha256:...> "
                        "--rationale \"<reason>\" --by \"<authorizer>\""
                    )
                if total_suppressed:
                    print(
                        f"   Audit note: {total_suppressed} occurrence-specific "
                        "suppression(s) remain visible."
                    )
        
        elif args.broker_command == "bypass":
            from entigram.governance.sentinel import SentinelScanner
            scanner = SentinelScanner(args.dir)
            if not scanner.authorize_bypass(args.package, args.id, args.rationale):
                sys.exit(1)

        elif args.broker_command == "suppress":
            from entigram.governance.sentinel import SentinelScanner
            scanner = SentinelScanner(args.dir)
            if not scanner.authorize_suppression(
                package_name=args.package,
                vulnerability_id=args.id,
                fingerprint=args.fingerprint,
                rationale=args.rationale,
                authorized_by=args.by,
                expires_at=args.expires,
            ):
                sys.exit(1)
    
    elif args.command == "safety":
        from entigram.broker import EntigramBroker
        from entigram.governance.improvement import REVIEW_KIND, SafetyReview
        from entigram.governance.outcomes import fingerprint
        try:
            with EntigramBroker(args.dir, seed_synonyms=False) as broker:
                review = SafetyReview(broker.ledger, broker.target_dir)
                if args.safety_command == "status":
                    result = broker.safety_status()
                elif args.safety_command == "suspend":
                    from entigram.governance.runtime_safety import suspend
                    result = {"subject": suspend(broker.ledger, args.reason), "writes_blocked": True}
                elif args.safety_command == "inspect":
                    result = broker.ledger.safety_state()["cases"][args.execution]
                elif args.safety_command == "propose":
                    result = review.propose(args.execution, args.step, args.by)
                elif args.safety_command == "request":
                    result = review.request(args.subject, args.decision, args.reason)
                elif args.safety_command == "sign":
                    requested = json.loads(Path(args.request).read_text())
                    current = review.request(requested["subject"], requested["decision"], requested["reason"],
                                             expires_at=requested["expires_at"])
                    if fingerprint(current) != fingerprint(requested):
                        raise ValueError("Review request no longer matches current evidence")
                    identity = _personal_identity(broker.target_dir, args.signer, args.key)
                    result = identity.sign(REVIEW_KIND, current)
                else:
                    assertion = json.loads(Path(args.assertion).read_text())
                    result = {"review_id": review.apply(assertion)}
            print(json.dumps(result, indent=2, sort_keys=True))
            if args.safety_command == "status" and not result["valid"]:
                sys.exit(1)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}))
            sys.exit(1)
    elif args.command == "improve":
        from entigram.broker import EntigramBroker
        broker = EntigramBroker(args.dir)
        if args.improve_command == "propose":
            try:
                import json as _json
                change = _json.loads(args.change)
            except (ValueError, TypeError):
                change = {"description": args.change}
            proposal_id = broker.record_improvement_proposal(
                title=args.title,
                affected_model=args.model,
                proposed_change=change,
                rationale=args.rationale,
                expected_benefit=getattr(args, "benefit", None),
                created_by=getattr(args, "by", None),
                lifecycle_status=getattr(args, "status", "Proposed"),
            )
            if proposal_id:
                status_label = getattr(args, "status", "Proposed")
                print(f"✅ Improvement proposal #{proposal_id} recorded: '{args.title}'")
                print(f"   Affected model: {args.model}")
                print(f"   Lifecycle: {status_label}")
                if status_label == "Proposed":
                    print("   Advance with: etg improve list --status Proposed")
            else:
                print("❌ Failed to record proposal.")
                sys.exit(1)
        elif args.improve_command == "list":
            proposals = broker.ledger.get_improvement_proposals(
                lifecycle_status=getattr(args, "status", None)
            )
            if getattr(args, "json_output", False):
                print(json.dumps(proposals, indent=2))
            elif not proposals:
                status_filter = getattr(args, "status", None)
                label = f" (status: {status_filter})" if status_filter else ""
                print(f"No improvement proposals found{label}.")
            else:
                print(f"Improvement Proposals ({len(proposals)} found):")
                for p in proposals:
                    icon = {"Proposed": "🔵", "Reviewed": "🟡", "Implemented": "🟢", "Rejected": "🔴"}.get(
                        p["lifecycle_status"], "⚪"
                    )
                    print(f"  {icon} [{p['lifecycle_status']}] #{p['id']} {p['title']}")
                    print(f"    Model: {p['affected_model']}")
                    print(f"    Rationale: {p['rationale']}")
                    if p.get("expected_benefit"):
                        print(f"    Benefit: {p['expected_benefit']}")
                    print(f"    Created: {p['created_at']} by {p.get('created_by', 'unknown')}")
        else:
            improve_parser.print_help()

    elif args.command == "learn":
        from entigram.broker import EntigramBroker
        broker = EntigramBroker(args.dir)
        if args.learn_command == "record":
            lesson_id = broker.record_lesson(
                lesson=args.lesson,
                source_task=getattr(args, "task", None),
                reusable_rule=getattr(args, "rule", None),
                confidence=getattr(args, "confidence", 1.0),
                agent_id=getattr(args, "by", None),
            )
            if lesson_id:
                print(f"✅ Lesson #{lesson_id} recorded.")
                if getattr(args, "rule", None):
                    print(f"   Rule: {args.rule}")
                print("   View with: etg learn list")
            else:
                print("❌ Failed to record lesson.")
                sys.exit(1)
        elif args.learn_command == "list":
            lessons = broker.ledger.get_lessons(
                lifecycle_status=getattr(args, "status", None)
            )
            if getattr(args, "json_output", False):
                print(json.dumps(lessons, indent=2))
            elif not lessons:
                print("No lessons recorded yet.")
            else:
                print(f"Lessons ({len(lessons)} found):")
                for l in lessons:
                    print(f"  [{l['lifecycle_status']}] #{l['id']} {l['lesson'][:80]}")
                    if l.get("reusable_rule"):
                        print(f"    Rule: {l['reusable_rule']}")
                    if l.get("source_task"):
                        print(f"    Task: {l['source_task']}")
                    conf = l.get("confidence", 1.0)
                    print(f"    Confidence: {conf:.0%} | Agent: {l.get('agent_id', 'unknown')} | {l['observed_at']}")
        else:
            learn_parser.print_help()

    else:
        parser.print_help()


def _cli_operation(argv) -> str:
    if Path(argv[0]).name == "hydrate":
        return "hydrate"
    for value in argv[1:]:
        if value == "--version":
            return ""
        if not value.startswith("-"):
            return value
    return ""


def _cli_workspace(argv) -> Path:
    for index, value in enumerate(argv[1:]):
        if value.startswith("--dir="):
            return Path(value.split("=", 1)[1]).expanduser().resolve()
        if value == "--dir" and index + 2 < len(argv):
            return Path(argv[index + 2]).expanduser().resolve()
    return _resolve_workspace_dir()


def _track_cli_operation(operation: str, argv) -> bool:
    # A read-only status must not write even the CLI usage receipt. This path
    # is used by scheduled checks inside read-only agent sandboxes.
    if operation == "broker" and "--read-only" in argv and any(
        value in {"status", "diff"} for value in argv[2:]
    ):
        return False
    if not operation or operation in {
        "usage",
        "antigravity-hook",
        "agent-hook",
        "agent-hooks",
        "benchmark",
        "eject",
        "serve",
        "panel-bridge",
        "cloudflare-ollama-proxy",
        "cloudflare-claude",
        "interview",
        "model",
    }:
        return False
    if operation == "agent":
        return any(value in {"start", "instructions"} for value in argv[2:])
    return True


def main():
    argv = list(sys.argv)
    operation = _cli_operation(argv)
    should_track = _track_cli_operation(operation, argv)
    if not should_track:
        return _main()

    from entigram.usage import CountingWriter, record_workspace_usage

    target_path = _cli_workspace(argv) if should_track else None
    input_characters = len(" ".join(argv[1:]))
    original_stdout = sys.stdout
    original_stderr = sys.stderr
    counted_stdout = CountingWriter(original_stdout)
    counted_stderr = CountingWriter(original_stderr)
    exit_code = 0
    if should_track:
        sys.stdout = counted_stdout
        sys.stderr = counted_stderr
    try:
        return _main()
    except SystemExit as exc:
        exit_code = exc.code if isinstance(exc.code, int) else 1
        raise
    except Exception:
        exit_code = 1
        raise
    finally:
        if should_track:
            sys.stdout = original_stdout
            sys.stderr = original_stderr
            from entigram.workspace_lifecycle import is_workspace_paused

            paused = bool(target_path and is_workspace_paused(target_path))
            if not (operation in {"hydrate", "boot"} and paused):
                record_workspace_usage(
                    target_path,
                    operation=operation,
                    surface="cli",
                    input_characters=input_characters,
                    output_characters=(
                        counted_stdout.character_count + counted_stderr.character_count
                    ),
                    lifecycle_state="paused" if paused else "active",
                    metadata={"command": operation, "exit_code": exit_code},
                )


if __name__ == "__main__":
    main()
