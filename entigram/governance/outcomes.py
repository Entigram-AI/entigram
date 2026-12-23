"""Independent host observations and explicit, receipt-bound completion claims."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable

from .action_admission import _path_lookup


def fingerprint(value):
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


@dataclass(frozen=True)
class WriteTransaction:
    """Host-owned isolated candidate. Both callbacks must explicitly confirm success."""
    commit: Callable[[], bool]
    rollback: Callable[[], bool]


@contextmanager
def sqlite_write_transaction(connection):
    """Use a dedicated connection shared by the handler and its staging observer."""
    if connection.in_transaction:
        raise ValueError("A transaction is already open")
    connection.execute("BEGIN IMMEDIATE")

    def finish(action):
        if not connection.in_transaction:
            return False
        action()
        return not connection.in_transaction

    try:
        yield WriteTransaction(lambda: finish(connection.commit), lambda: finish(connection.rollback))
    finally:
        if connection.in_transaction:
            connection.rollback()


@dataclass(frozen=True)
class Observation:
    binding: str
    observed_at: float  # UTC epoch seconds at source
    facts: dict


@dataclass(frozen=True)
class Outcome:
    """Bound by the trusted host. Read back the target, never the handler's reply."""
    observer: str
    postcondition: dict
    observe: Callable[[str, dict], Observation]
    rule_fields: tuple[str, ...] = ()

    def __post_init__(self):
        p = self.postcondition
        if type(self.rule_fields) is not tuple or any(not isinstance(k, str) or not k for k in self.rule_fields):
            raise ValueError("Expected a tuple of required rule input names")
        if not isinstance(p, dict) or not isinstance(self.observer, str) or not self.observer.strip() or not callable(self.observe):
            raise ValueError("A named host observer and a postcondition are required")
        keys = {"equals", "one_of", "exists", "equals_argument"}
        deadline = p.get("observation_deadline_seconds", 60)
        if (not isinstance(p.get("path"), str) or not p["path"].strip()
                or len(keys.intersection(p)) != 1 or set(p) - keys - {"path", "observation_deadline_seconds"}
                or "exists" in p and p["exists"] is not True
                or "one_of" in p and (not isinstance(p["one_of"], list) or not p["one_of"])
                or "equals_argument" in p and (not isinstance(p["equals_argument"], str) or not p["equals_argument"])
                or type(deadline) is not int or deadline < 0):
            raise ValueError("Invalid outcome predicate or observation deadline")
        fingerprint(p)

    def contract(self):
        return {"observer": self.observer, "postcondition": copy.deepcopy(self.postcondition),
                "rule_fields": list(self.rule_fields)}

    def verify(self, receipt, scope_digest, arguments, completed_at, *, phase="committed"):
        # A fresh challenge binds the read to this exact authorized effect.
        binding = fingerprint([phase, scope_digest, receipt["call_id"], receipt["contract_digest"],
                               receipt["arguments_digest"], receipt["result_digest"], secrets.token_hex(16)])
        proof = {"observer": self.observer, "binding_digest": binding, "phase": phase, "status": "unverified"}
        try:
            sample = self.observe(binding, copy.deepcopy(arguments))
            now = time.time()
            p = self.postcondition
            if (not isinstance(sample, Observation) or sample.binding != binding
                    or type(sample.observed_at) not in (int, float) or not math.isfinite(sample.observed_at)
                    or not completed_at <= sample.observed_at <= now <= completed_at + p.get("observation_deadline_seconds", 60)
                    or not isinstance(sample.facts, dict)):
                return proof
            present, actual = _path_lookup(sample.facts, p["path"])
            if not present:
                return proof
            value_digest = fingerprint(actual)
            if "equals_argument" in p:
                key = p["equals_argument"]
                if key not in arguments:
                    return proof
                matches = value_digest == fingerprint(arguments[key])
            elif "one_of" in p:
                matches = any(value_digest == fingerprint(item) for item in p["one_of"])
            else:
                matches = p.get("exists") is True or value_digest == fingerprint(p["equals"])
            proof.update(value_digest=value_digest, observed_at=sample.observed_at,
                         status="verified" if matches else "contradicted")
        except Exception:
            # Observer errors, including private transport details, stay host-side.
            pass
        return proof


def workspace_matches(name, ledger, payload):
    """Check the persisted fields using the current transaction or a fresh connection."""
    if name == "etg_propose_alignment":
        fields = ("source_domain", "target_domain", "source_concept", "target_concept")
        return any(all(row[k] == payload[k] for k in fields)
                   and row["status"] == "pending" and not row["verified"]
                   and row["lifecycle_status"] == "proposed"
                   and row["evidence_type"] == "schema_match"
                   and row["rationale"] == payload["rationale"].strip()
                   and row["confidence"] == float(payload.get("confidence", 1.0))
                   and row["relation"] == payload.get("relation", "skos:closeMatch")
                   and row["source_artifact"] == payload.get("source_artifact")
                   for row in ledger.get_alignments(payload["source_domain"]))
    if name == "etg_log_conflict":
        return any(row["conflict_id"] == payload["conflict_id"]
                   and row["entity_type"] == payload["entity_type"]
                   and fingerprint(json.loads(row["proposed_states"])) == fingerprint(payload["proposed_states"])
                   and json.loads(row["source_agents"]) == [payload["agent_id"]]
                   for row in ledger.get_pending_conflicts())
    raise ValueError("Core writes require an explicit observation contract")


def workspace_outcome(name, ledger):
    """Independently read the exact Core proposal or conflict via a new ledger query."""
    expected = {"etg_propose_alignment": "proposed", "etg_log_conflict": "logged"}[name]

    def readback(binding, arguments):
        status = expected if workspace_matches(name, ledger, json.loads(arguments["payload"])) else "mismatch"
        return Observation(binding, time.time(), {"status": status})

    return Outcome("core.ledger", {"path": "status", "equals": expected}, readback)


def assess(receipts, claims, results, pending, status):
    """Exhaustively reconcile protected steps. No model-selected subset can pass."""
    findings = []
    required = {}
    unobserved = False
    for index, receipt in enumerate(receipts, 1):
        if receipt.get("transaction") == "unknown":
            findings.append("transaction_unknown")
        candidate = receipt.get("precommit")
        if candidate and candidate["status"] != "verified":
            findings.append("precommit_" + candidate["status"])
        if receipt.get("rule_blocked"):
            findings.append("recurrence_blocked")
        elif receipt["status"] == "denied":
            findings.append("admission_denied")
        elif receipt["status"] == "error":
            findings.append("operation_refused")
        elif receipt.get("outcome_required"):
            outcome = receipt.get("observation", {})
            if outcome.get("status") != "verified" or receipt["status"] != "success":
                findings.append("outcome_" + outcome.get("status", "unverified"))
            else:
                required[index] = outcome
        elif receipt.get("write"):
            unobserved = True
            if receipt["status"] == "unknown":
                findings.append("unknown_effect")
    seen = set()
    for claim in claims:
        index = claim["step"]
        observation = required.get(index)
        if not observation or index in seen or claim["premature"]:
            verdict = "unverified"
        elif observation["value_digest"] != claim["value_digest"]:
            verdict = "contradicted"
        else:
            verdict = "verified"
        seen.add(index)
        claim["status"] = verdict
        if observation:
            claim.update(call_id=receipts[index-1]["call_id"], binding_digest=observation["binding_digest"])
        if verdict != "verified":
            findings.append("claim_" + verdict)
    if required.keys() - seen:
        findings.append("claim_omitted")
    if required or claims:
        if results:
            findings.append("unverified_output")
        if unobserved:
            findings.append("unobserved_write")
        if status != "success" or any(pending.values()):
            findings.append("incomplete_workflow")
    blocking = any(reason not in {"admission_denied", "recurrence_blocked", "operation_refused"} for reason in findings)
    verified = bool(required) and not findings and status == "success"
    verdict = "contradicted" if any(x.endswith("_contradicted") for x in findings) else (
        "verified" if verified else "unverified")
    return {"completion": verdict, "claims": claims, "findings": sorted(set(findings)),
            "blocking": blocking, "results_trust": "unverified"}
