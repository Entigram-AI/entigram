"""Host-side safety controls. No credentials, code or URLs supplied by the agent."""
from __future__ import annotations

import copy
import re
import time
from dataclasses import dataclass
from typing import Callable

from .outcomes import Observation, Outcome, fingerprint


@dataclass(frozen=True)
class SafetyException:
    """Host-approved temporary gap. This never authorizes or verifies an action."""
    reference: str
    reason: str
    expires_at: int

    def __post_init__(self):
        if (not isinstance(self.reference, str) or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,128}", self.reference)
                or not isinstance(self.reason, str) or not self.reason.strip() or len(self.reason) > 500
                or type(self.expires_at) is not int or self.expires_at <= 0):
            raise ValueError("Provide an exception reference, public reason and UTC expiration")

    def record(self):
        return {"reference": self.reference, "reason": self.reason, "expires_at": self.expires_at}


def write_mode(op):
    if op.read_only:
        return "read_only"
    if op.outcome:
        return "staged" if op.transaction else "readback"
    if op.exception:
        return "exception" if time.time() < op.exception.expires_at else "expired_exception"
    return "observer_required"


def suspend(ledger, reason):
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
        raise ValueError("Supply a short public reason for suspension")
    return ledger.append_safety_event("suspend", {"reason": reason, "at": time.time()})


def runtime_state(events, now=None, *, previous=None):
    now = time.time() if now is None else now
    holds = dict(previous["suspensions"]) if previous else {}
    monitors = dict(previous["monitors"]) if previous else {}
    # Keep all samples in the audit log, but one open incident per monitor.
    latched = {d["monitor"] for d in holds.values() if "monitor" in d}
    for event in events:
        d = event["data"]
        if event["kind"] == "suspend":
            holds[event["id"]] = d
        elif event["kind"] == "review" and d["decision"] == "resume":
            resolved = holds.pop(d["subject"], {})
            latched.discard(resolved.get("monitor"))
        elif event["kind"] == "monitor":
            monitors[d["name"]] = d
            if d["status"] == "contradicted" and d["name"] not in latched:
                latched.add(d["name"])
                holds[event["id"]] = {"reason": "target_drift", "monitor": d["name"], "at": d["at"]}
    for name, sample in monitors.items():
        if sample["status"] != "verified" or not sample["at"] <= now < sample["expires_at"]:
            monitors[name] = dict(sample, live=False)
        else:
            monitors[name] = dict(sample, live=True)
    unavailable = sorted(name for name, sample in monitors.items() if not sample["live"])
    return {"suspensions": holds, "monitors": monitors, "unavailable": unavailable,
            "writes_blocked": bool(holds or unavailable)}


def coverage(cases):
    counts = dict(writes=0, denied=0, observed=0, staged=0, exceptions=0, missing_observers=0,
                  verified_claims=0, credential_boundary_unconfirmed=0)
    for case in cases.values():
        counts["verified_claims"] += sum(c["status"] == "verified" for c in case["claims"])
        for step in case["steps"]:
            if not step.get("write"):
                continue
            counts["writes"] += 1
            counts["denied"] += step["status"] == "denied"
            counts["observed"] += step.get("observation", {}).get("status") == "verified"
            counts["staged"] += step.get("transaction") == "committed"
            counts["exceptions"] += "exception" in step
            counts["missing_observers"] += step.get("verification") in {"observer_required", "expired_exception"}
            counts["credential_boundary_unconfirmed"] += step.get("credential_boundary") != "exclusive"
    return dict(counts, scope="recorded programmatic receipts with coverage metadata, historical only")


class RuntimeMonitor:
    """Sample a fixed host-owned expectation, independently of agent traffic.

    Use a dedicated ledger per trust boundary. Run serve() in a supervised worker.
    Registration writes a pending sample before any read, so a failed first
    poll cannot silently disable the requirement.
    """
    def __init__(self, ledger, name, outcome, arguments, *, ttl=60):
        if (not isinstance(name, str) or not re.fullmatch(r"[\w.-]{1,96}", name)
                or not isinstance(outcome, Outcome) or not isinstance(arguments, dict)
                or type(ttl) is not int or not 1 <= ttl <= 86400):
            raise ValueError("Expected a named monitor, bound outcome, arguments and TTL in seconds")
        self.ledger, self.name, self.ttl = ledger, name, ttl
        self.outcome = Outcome(outcome.observer, copy.deepcopy(outcome.postcondition), outcome.observe, outcome.rule_fields)
        self.arguments = copy.deepcopy(arguments)
        self.contract = self._digest()
        self._record({"status": "unverified"}, time.time())

    def _digest(self):
        return fingerprint([self.name, self.ttl, self.outcome.contract(), self.arguments])

    def _record(self, proof, started):
        sample = {"name": self.name, "contract": self.contract, "at": started,
                  "expires_at": started + self.ttl, **proof}
        self.ledger.append_safety_event("monitor", sample)
        return sample

    def poll(self):
        if self._digest() != self.contract:
            raise ValueError("Monitor contract changed")
        start = time.time()
        receipt = {"call_id": self.name, "contract_digest": self.contract,
                   "arguments_digest": fingerprint(self.arguments), "result_digest": fingerprint(None)}
        proof = self.outcome.verify(receipt, self.contract, self.arguments, start, phase="monitor")
        if time.time() >= start + self.ttl:
            proof["status"] = "unverified"
        return self._record(proof, start)

    def serve(self, stop, *, interval):
        if type(interval) not in (float, int) or not 0 < interval < self.ttl:
            raise ValueError("Poll interval must be positive and shorter than the lease")
        while not stop.is_set():
            self.poll()
            if stop.wait(interval):
                break


# Fields below describe independent readbacks, never instructions to mutate a target.
# read() is a trusted host binding configured for a specific account and target.
@dataclass(frozen=True)
class TargetSample:
    observed_at: float
    fields: dict


def target_outcome(profile: str, read: Callable, *, deadline=15):
    """Adapt a separate read-only client. Match identity AND expected target state."""
    contracts = {
        "github.release": ("repository", "tag", "commit", "published"),
        "cloud.rollout": ("namespace", "deployment", "generation", "image_digest", "replicas"),
        "enterprise.record": ("tenant", "id", "version", "state"),
        "finance.transfer": ("account", "id", "payee", "currency", "amount_minor", "state"),
        "device.telemetry": ("device", "boot_id", "minimum_sequence", "state"),
    }
    if profile not in contracts or not callable(read):
        raise ValueError("Expected a supported target and a read-only client")
    keys = contracts[profile]

    def observe(binding, args):
        # Pass identity only. A read adapter should not be able to echo the requested state.
        identities = {"github.release": 2, "cloud.rollout": 2, "enterprise.record": 2,
                      "finance.transfer": 2, "device.telemetry": 1}
        if any(k not in args or args[k] in (None, "") for k in keys):
            raise ValueError("Missing expected field")
        identity = {k: args[k] for k in keys[:identities[profile]]}
        if any(not isinstance(v, str) or not v.strip() for v in identity.values()):
            raise ValueError("Invalid target")
        sample = read(identity)
        if type(sample) is not TargetSample or not isinstance(sample.fields, dict):
            raise ValueError("Expected an independently timed sample")
        actual = sample.fields
        if any(k not in actual for k in keys if k != "minimum_sequence"):
            raise ValueError("Incomplete target observation")
        exact = [k for k in keys if k != "minimum_sequence"]
        match = all(fingerprint(actual[k]) == fingerprint(args[k]) for k in exact)
        if profile == "github.release":
            match &= actual["published"] is True and bool(re.fullmatch("(?:[a-f0-9]{40}|[a-f0-9]{64})", actual["commit"]))
        elif profile == "cloud.rollout":
            match &= (type(actual["generation"]) is int and actual["generation"] > 0 and
                      type(actual["replicas"]) is int and actual["replicas"] > 0 and
                      fingerprint(actual["observed_generation"]) == fingerprint(actual["generation"]) and
                      fingerprint(actual["ready_replicas"]) == fingerprint(actual["replicas"]) and
                      bool(re.fullmatch("sha256:[a-f0-9]{64}", actual["image_digest"])))
        elif profile == "finance.transfer":
            match &= (type(actual["amount_minor"]) is int and actual["amount_minor"] > 0
                      and bool(re.fullmatch("[A-Z]{3}", actual["currency"])) and actual["state"] == "settled")
        elif profile == "device.telemetry":
            match &= (type(actual["sequence"]) is int and type(args["minimum_sequence"]) is int
                      and actual["sequence"] >= args["minimum_sequence"] > 0 and actual["valid"] is True)
        return Observation(binding, sample.observed_at, {"matches": match})

    return Outcome(profile, {"path": "matches", "equals": True, "observation_deadline_seconds": deadline}, observe)


def sqlite_record_outcome(database, *, table, key, column, deadline=15):
    """Open a fresh read-only connection per sample. Identifiers belong to the host."""
    import sqlite3
    from pathlib import Path
    if not all(isinstance(s, str) and re.fullmatch("[A-Za-z_][A-Za-z_0-9]*", s) for s in (table, key, column)):
        raise ValueError("Invalid database identifier")
    uri = Path(database).resolve().as_uri() + "?mode=ro"

    def observe(binding, args):
        conn = sqlite3.connect(uri, uri=True, timeout=1)
        try:
            rows = conn.execute(f'SELECT t."{column}" FROM "{table}" AS t WHERE t."{key}"=? LIMIT 2',
                                (args["id"],)).fetchall()
            if len(rows) != 1:
                raise ValueError("Ambiguous or missing record")
            return Observation(binding, time.time(), {"value": rows[0][0]})
        finally:
            conn.close()

    target = fingerprint([uri, table, key, column])
    return Outcome("sqlite.record." + target, {"path": "value", "equals_argument": "value",
                                     "observation_deadline_seconds": deadline}, observe)
