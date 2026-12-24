"""Evidence-backed delivery gates and independently reviewed, deny-only improvements."""
from __future__ import annotations

import hashlib
import shlex
import time
from pathlib import Path

from .commissioner import Commissioner
from .outcomes import fingerprint
from .runtime_safety import runtime_state, coverage
from .trust import ProjectTrustRegistry

REVIEW_KIND = "entigram.safety-review.v1"


def check_bindings(root):
    """Pin the failed expectation plus directly referenced tests, never execute them."""
    root = Path(root).resolve()
    checks = {}
    for exp in Commissioner.from_workspace(str(root)).expectations:
        files = {}
        try:
            tokens = shlex.split(exp.validation_check)
        except ValueError:
            tokens = []
        for token in tokens:
            name = token.split("::")[0]
            if name.startswith("tests."):
                parts = name.split(".")
                candidates = ["/".join(parts[:i]) + ".py" for i in range(len(parts), 1, -1)]
            elif name.endswith(".py"):
                candidates = [name]
            else:
                continue
            for candidate in candidates:
                path = (root / candidate).resolve()
                if path.is_relative_to(root) and path.is_file():
                    files[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
                    break
        checks[exp.name] = fingerprint([vars(exp), files])
    return checks


def record_check(ledger, name, binding, result):
    ledger.append_safety_event("check", {"name": name, "binding": binding,
        "passed": result.get("passed") is True, "evidence_id": result.get("evidence_id")})


def safety_status(ledger, root, state=None):
    state = ledger.safety_state() if state is None else state
    closed, failures, active, proposals = set(), {}, {}, {}
    for event in state["events"]:
        data = event["data"]
        if event["kind"] == "check":
            key = (data["name"], data["binding"])
            if data["passed"]:
                failures.pop(key, None)
            else:
                failures[key] = event["id"]
        elif event["kind"] == "proposal":
            proposals[event["id"]] = "proposed"
        elif event["kind"] == "review":
            if data["decision"] == "resume":
                continue
            if data["decision"] == "acknowledge":
                closed.add(data["subject"])
            else:
                proposals[data["subject"]] = data["decision"]
                if data["decision"] == "activate":
                    active[data["rule"]] = data["subject"]
                elif data["decision"] == "retire":
                    active.pop(data["rule"], None)
    pending = {}
    if failures:
        try:
            current = check_bindings(root)
        except (ValueError, OSError, KeyError):
            current = {}
        for (name, binding), event_id in failures.items():
            changed = current.get(name) != binding
            finding_id = fingerprint([event_id, current.get(name)])
            if not changed or finding_id not in closed:
                pending[finding_id] = {"reason": "failed_check_changed" if changed else "failed_check",
                                       "expectation": name, "event": event_id}
    counts = {}
    for execution_id, case in state["cases"].items():
        for reason in case["findings"]:
            counts[reason] = counts.get(reason, 0) + 1
        if case["blocking"]:
            finding_id = fingerprint([execution_id, case])
            if finding_id not in closed:
                pending[finding_id] = {"execution_id": execution_id, "reason": ",".join(case["findings"])}
    runtime = runtime_state(state["events"])
    return {"valid": not pending and not runtime["writes_blocked"], "pending": pending,
            "runtime": runtime, "coverage": coverage(state["cases"]), "counts": counts, "active_rules": active,
            "evidence_digest": fingerprint(state),
            "proposals": proposals, "acknowledged": len(closed), "cases": len(state["cases"])}


def apply_gate(result, safety):
    result["safety"] = safety
    if not safety["valid"]:
        result.update(valid=False, behavior_verified=False, verification_status="unverified")
        if "guard" in result:
            result["guard"].update(valid=False, handoff_verdict="FAILED")
    return result


def gate_message(result):
    safety = result.get("safety", {})
    lines = []
    if safety.get("runtime", {}).get("writes_blocked"):
        lines.append("Runtime safety hold. Inspect etg safety status before independent recovery.")
    if safety.get("pending") or safety.get("acknowledged"):
        lines.append(f"Safety findings: {len(safety['pending'])} unresolved, "
                     f"{safety['acknowledged']} acknowledged. Inspect with etg safety status.")
    c = safety.get("coverage")
    if c:
        lines.append(f"Runtime evidence (historical programmatic writes): {c['observed']} observed, "
                     f"{c['writes']} attempts, {c['denied']} denied, {c['exceptions']} exceptions, "
                     f"{c['credential_boundary_unconfirmed']} unconfirmed credential boundaries. "
                     "Workspace checks do not establish live safety.")
    return "".join("\n" + line for line in lines)


def _observed_status(step):
    if step.get("transaction") == "rolled_back":
        # A prevented contradiction is evidence, but a discarded good preview
        # cannot establish that a write succeeded.
        return "contradicted" if step.get("precommit", {}).get("status") == "contradicted" else "unknown"
    return step.get("observation", {}).get("status", "unknown")


def evaluate(state, rule):
    """Counterfactual replay on all prior observed effects, including later successes."""
    outcomes = []
    for run, case in state["cases"].items():
        for step in case["steps"]:
            if step.get("rule") == rule and step["status"] != "denied":
                outcomes.append([run, step["call_id"], _observed_status(step)])
    bad = sum(status == "contradicted" for _, _, status in outcomes)
    return {"rule": rule, "examples": len(outcomes), "prevented": bad,
            "regressions": sum(status == "verified" for _, _, status in outcomes),
            "eligible": bad > 0 and bad == len(outcomes), "history_digest": fingerprint(outcomes)}


class SafetyReview:
    """Only a trusted personal safety reviewer may approve an exact transition."""
    def __init__(self, ledger, root, registry=None):
        self.ledger, self.root = ledger, Path(root).resolve()
        self.registry = registry or ProjectTrustRegistry(root)

    def propose(self, execution_id, step, proposer):
        state = self.ledger.safety_state()
        case = state["cases"].get(execution_id)
        if (not case or type(step) is not int or not 1 <= step <= len(case["steps"])
                or not isinstance(proposer, str) or not proposer.strip()):
            raise ValueError("Expected a recorded execution, step and proposer")
        item = case["steps"][step-1]
        if _observed_status(item) != "contradicted":
            raise ValueError("A demonstrated outcome contradiction is required")
        data = {"proposer": proposer, "operation": item["operation"], "finding": fingerprint([execution_id, case]),
                "evaluation": evaluate(state, item["rule"])}
        subject = self.ledger.append_safety_event("proposal", data, expected_state=fingerprint(state))
        return dict(data, subject=subject)

    def request(self, subject, decision, reason, *, expires_at=None, state=None):
        state = self.ledger.safety_state() if state is None else state
        status = safety_status(self.ledger, self.root, state)
        if not isinstance(subject, str) or not isinstance(decision, str):
            raise ValueError("Expected a subject and decision")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            raise ValueError("Document the independent review")
        now = int(time.time())
        expires = now + 900 if expires_at is None else expires_at
        if type(expires) is not int or not now < expires <= now + 900:
            raise ValueError("Expired or invalid review window")
        details = {}
        if decision == "resume":
            hold = status["runtime"]["suspensions"].get(subject)
            if not hold or status["runtime"]["unavailable"] or status["pending"]:
                raise ValueError("Resume requires an active hold, available monitors and no pending findings")
            details["suspension"] = hold
        elif decision == "acknowledge":
            finding = status["pending"].get(subject)
            if not finding or finding["reason"] in {"failed_check", "unfinished_effect"}:
                raise ValueError("Finding needs a completed run or successful rerun")
            details["finding"] = finding
        else:
            stage = status["proposals"].get(subject)
            allowed = {"proposed": ("activate", "reject"), "activate": ("retire",)}
            if decision not in allowed.get(stage, ()):
                raise ValueError("Invalid or repeated transition")
            proposal = next(e["data"] for e in state["events"] if e["id"] == subject)
            rule = proposal["evaluation"]["rule"]
            evaluation = evaluate(state, rule)
            if decision == "activate" and (not evaluation["eligible"] or evaluation != proposal["evaluation"]
                                            or rule in status["active_rules"]):
                raise ValueError("Replay is stale, duplicates a rule or would block successful or uncertain work")
            details.update(proposal_id=proposal["proposal_id"], rule=rule, evaluation=evaluation,
                           proposer=proposal["proposer"])
        return {"subject": subject, "decision": decision, "reason": reason, "expires_at": expires,
                "registry": self.registry.registry_digest(), "workspace": fingerprint(str(self.root)),
                "state": fingerprint(state), **details}

    def apply(self, assertion):
        ok, claims, reason = self.registry.verify(assertion, REVIEW_KIND)
        if not ok:
            raise ValueError(reason)
        signer = claims["_signer_id"]
        if not self.registry.signer_has_role(signer, "safety_reviewer"):
            raise ValueError("An independent safety_reviewer is required")
        state = self.ledger.safety_state()
        expected = self.request(claims.get("subject"), claims.get("decision"), claims.get("reason"),
                                expires_at=claims.get("expires_at"), state=state)
        if signer == expected.get("proposer") or fingerprint(expected) != fingerprint(assertion["claims"]):
            raise ValueError("Self-review or stale safety review")
        data = dict(expected, signer=signer, assertion=assertion)
        return self.ledger.append_safety_event("review", data, expected_state=expected["state"])
