"""Task-scoped model declarations. Declarations are audit records, never test proof."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .governance.commissioner import Commissioner
from .task_context import load_task_context, task_context_is_ready
from .workspace_contract import authoritative_schema_paths

EVIDENCE_TYPE = "model_change_declaration"
STARTER_ENTITIES = {"kind_of_thing", "descriptor", "entity", "attribute", "relationship", "link", "identifier"}
BEHAVIOR_SUFFIXES = set(".py .pyi .js .jsx .mjs .cjs .ts .tsx .vue .svelte .html .css .scss .java .kt .kts .go .rs .cs .fs .rb .php .swift .c .h .cc .cpp .hpp .scala .sh .bash .zsh .ps1 .sql .graphql .gql .proto .tf .hcl .toml .yaml .yml .json .ini .cfg .xml".split())
NEXT_ACTION = ("Maintain the domain model as behavior changes. Run `etg task cover --file PATH "
               "--expectation NAME --reason WHY`, or record a scoped exception with "
               "`etg task exempt --file PATH --reason WHY`. Renew the declaration after editing.")


def relative_path(root: Path, value: str) -> str:
    root = root.resolve()
    path = Path(value)
    path = path if path.is_absolute() else root / path
    # Resolve symlinks too: a declaration cannot authorize a different workspace.
    return path.resolve().relative_to(root).as_posix()


def behavior_path(value: str) -> bool:
    path = Path(value)
    if path.name == "actions.yaml":
        return False
    if any(p in {".git", ".etg", ".codex", ".agents", ".claude", "tests", "test", "docs", "node_modules", ".venv", "venv", "__pycache__", "build", "dist"} for p in path.parts):
        return False
    if path.name.startswith("test_") or path.name.endswith(("_test.py", ".test.js", ".test.ts", ".spec.js", ".spec.ts")):
        return False
    return path.suffix.lower() in BEHAVIOR_SUFFIXES or path.name in {"Makefile", "Dockerfile", "Gemfile", "go.mod", "go.sum"} or path.name.startswith("requirements") and path.suffix == ".txt"


def file_digest(root: Path, path: str) -> str:
    target = root / path
    return hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else "absent"


def model_context(root: Path) -> dict[str, Any]:
    root = root.resolve()
    paths = authoritative_schema_paths(root)
    records = [(p.relative_to(root).as_posix(), hashlib.sha256(p.read_bytes()).hexdigest()) for p in paths]
    text = "\n".join(p.read_text() for p in paths)
    entities = sorted(set(re.findall(r"(?m)^\s*ENTITY:\s*([A-Za-z_][A-Za-z0-9_]*)", text)))
    return {"fingerprint": hashlib.sha256(json.dumps(records).encode()).hexdigest(),
            "entities": entities, "starter_only": bool(entities) and set(entities) <= STARTER_ENTITIES,
            "expectations": [e.name for e in Commissioner(text).expectations]}


def changed_behavior_paths(root: Path) -> list[str]:
    from .workspace_lifecycle import ACTIVE_CHANGE_BASELINE_PATH, _workspace_metadata_snapshot, _active_observation_policy, _active_observation_includes
    baseline_path = root / ACTIVE_CHANGE_BASELINE_PATH
    current = _workspace_metadata_snapshot(root)
    from .workspace_contract import governed_artifact_paths
    governed = {p.relative_to(root).as_posix() for p in governed_artifact_paths(root)}
    if not baseline_path.is_file():
        # A standalone handoff cannot establish coverage by silently accepting
        # all pre-existing application files as a compatibility baseline.
        return sorted(p for p in current if p in governed and behavior_path(p))
    baseline = json.loads(baseline_path.read_text())["baseline"]
    policy = _active_observation_policy(root)
    return sorted(p for p in set(current) | set(baseline)
                  if behavior_path(p) and (p not in current or p in governed) and _active_observation_includes(p, policy)
                  and current.get(p) != baseline.get(p))


def record_declaration(root: Path, ledger: Any, *, files: list[str], reason: str,
                       expectations: list[str] | None = None, entities: list[str] | None = None,
                       exception: bool = False, agent: str | None = None) -> dict[str, Any]:
    root = root.resolve()
    if not task_context_is_ready(root):
        raise ValueError("Prepare the current task before recording model coverage.")
    if not reason.strip() or not files:
        raise ValueError("A declaration requires file paths and a non-empty reason.")
    context = load_task_context(root)
    model = model_context(root)
    expectations, entities = expectations or [], entities or []
    if not exception and not expectations:
        raise ValueError("Behavior coverage requires at least one modeled expectation with a validation check.")
    unknown = set(expectations) - set(model["expectations"])
    unknown_entities = set(entities) - (set(model["entities"]) - STARTER_ENTITIES)
    if unknown or unknown_entities:
        raise ValueError(f"Unknown model references: {sorted(unknown | unknown_entities)}")
    paths = sorted({relative_path(root, p) for p in files})
    if any(not behavior_path(p) for p in paths):
        raise ValueError("Coverage declarations must name behavior-changing source or configuration files.")
    rows = []
    for path in paths:
        record = {"version": 1, "path": path, "task_id": context["task_id"],
                  "context_sha256": context["context_sha256"], "model_sha256": model["fingerprint"],
                  "content_sha256": file_digest(root, path), "expectations": sorted(set(expectations)),
                  "entities": sorted(set(entities)), "mode": "exception" if exception else "covered",
                  "reason": reason.strip()}
        evidence_id = ledger.record_delivery_evidence(
            evidence_type=EVIDENCE_TYPE, artifact_ref=path, result_summary=json.dumps(record, sort_keys=True),
            passed=False, agent_id=agent or context.get("agent") or "agent")
        if not evidence_id:
            raise ValueError("Could not persist model declaration; no coverage was admitted.")
        rows.append({**record, "evidence_id": evidence_id})
    return {"ok": True, "declarations": rows, "next_action": NEXT_ACTION}


def coverage_status(root: Path, ledger: Any, *, paths: list[str] | None = None) -> dict[str, Any]:
    root = root.resolve()
    model = model_context(root)
    task = load_task_context(root) or {}
    candidates = set(changed_behavior_paths(root))
    snapshot = ledger.get_latest_snapshot() if ledger else None
    inherited = {entry["path"]: entry for entry in ((snapshot or {}).get("metadata") or {}).get("model_coverage", {}).get("entries", [])}
    changed = set(candidates)
    candidates.update(inherited)
    prospective = {relative_path(root, p) for p in paths or []}
    candidates.update(prospective)
    candidates = {p for p in candidates if behavior_path(p)}
    entries, missing = [], []
    for path in sorted(candidates):
        previous = inherited.get(path)
        if path not in changed and path not in prospective and previous and previous.get("model_sha256") == model["fingerprint"] and previous.get("content_sha256") == file_digest(root, path):
            entries.append(previous)
            continue
        rows = ledger.get_delivery_evidence(evidence_type=EVIDENCE_TYPE, artifact_ref=path, limit=1) if ledger else []
        try:
            row = rows[0]
            record = json.loads(row["result_summary"])
            matches = (record.get("version") == 1 and record.get("path") == path
                       and record.get("context_sha256") == task.get("context_sha256")
                       and bool(task.get("context_sha256")) and task_context_is_ready(root)
                       and record.get("model_sha256") == model["fingerprint"]
                       and record.get("content_sha256") == file_digest(root, path)
                       and record.get("mode") in {"covered", "exception"})
            if record.get("mode") == "covered":
                matches = matches and bool(record.get("expectations")) and set(record["expectations"]) <= set(model["expectations"])
            if not matches:
                raise ValueError("stale declaration")
            entries.append({**record, "evidence_id": row["id"]})
        except (IndexError, KeyError, TypeError, ValueError):
            missing.append(path)
    exceptions = [r for r in entries if r["mode"] == "exception"]
    state = "uncovered" if missing else "exception" if exceptions else "unmodeled" if not model["expectations"] else "covered"
    return {"valid": not missing, "status": state, "starter_only": model["starter_only"],
            "expectation_count": len(model["expectations"]), "entries": entries,
            "uncovered_paths": missing, "exception_count": len(exceptions), "next_action": NEXT_ACTION}


def format_coverage(result: dict[str, Any]) -> str:
    lines = [f"Model coverage: {result['status']}"]
    if result.get("starter_only"):
        lines.append("Only the starter meta-schema is present. Model the actual domain incrementally.")
    if result.get("uncovered_paths"):
        lines.append("Uncovered or stale: " + ", ".join(result["uncovered_paths"]))
    if result.get("exception_count"):
        lines.append(f"Recorded exceptions: {result['exception_count']} (behavior remains unverified).")
    if result["status"] != "covered":
        lines.append(result["next_action"])
    return "\n".join(lines)


def tool_paths(root: Path, args: dict[str, Any]) -> list[str]:
    values = []
    for key in ("file_path", "path", "TargetFile", "target_file", "AbsolutePath"):
        if isinstance(args.get(key), str):
            values.append(args[key])
    patch = str(args.get("patch") or args.get("input") or "")
    values.extend(re.findall(r"(?m)^\*\*\* (?:Add|Update|Delete) File: (.+)$", patch))
    result = []
    for value in values:
        try:
            path = relative_path(root, value)
        except ValueError:
            continue
        result.append(path)
    return sorted(set(result))


def tool_behavior_paths(root: Path, args: dict[str, Any]) -> list[str]:
    return [p for p in tool_paths(root, args) if behavior_path(p)]
