"""Bounded programs over host-owned operations, without Python eval/exec.

This is an interpreter for a deliberately small Python-shaped language, not an
arbitrary-code sandbox. Only registered callbacks can perform effects. They keep
their credentials, authorization and I/O deadlines outside the program runtime.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import math
import operator
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, ContextManager

from .governance.hydrated_mediator import HydratedPolicyMediator
from .governance.action_admission import decision_event
from .governance.outcomes import Outcome, WriteTransaction, assess
from .governance.runtime_safety import SafetyException, write_mode

_NO_CLAIM = object()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


@dataclass(frozen=True)
class OperationResult:
    status: str
    value: Any = None


@dataclass(frozen=True)
class Operation:
    name: str
    description: str
    parameters: dict
    handler: Callable[[dict], OperationResult]
    authorize: Callable[[dict], dict]
    read_only: bool = False
    repeatable: bool = False
    outcome: Outcome | None = None
    transaction: Callable[[], ContextManager[WriteTransaction]] | None = None

    exception: SafetyException | None = None
    credential_boundary: str = "unknown"

    def contract(self):
        return {"name": self.name, "description": self.description, "parameters": self.parameters,
                "read_only": self.read_only, "repeatable": self.repeatable,
                **({"safety_exception": self.exception.record()} if self.exception else {}),
                **({"outcome": self.outcome.contract()} if self.outcome else {}),
                **({"write_verification": "staged"} if self.transaction is not None else {})}


@dataclass(frozen=True)
class ProgramLimits:
    source_bytes: int = 32768
    ast_nodes: int = 3000
    steps: int = 10000
    calls: int = 64
    items: int = 1000
    value_bytes: int = 262144
    output_bytes: int = 32768
    seconds: float = 10.0


class ProgramError(ValueError):
    def __init__(self, code, status="error"):
        self.code, self.status = code, status
        super().__init__(code)


class ProgrammaticExecutor:
    """A narrow capability boundary with mandatory admission and durable receipts.

    The host supplies *both* a mediator and a live authorizer for every binding.
    Discovery and code never create grants. The ledger API must commit started
    receipts before callbacks; ambiguous attempts are never resumed or retried.
    """
    def __init__(self, operations, mediator: HydratedPolicyMediator, ledger, *, scope_id: str,
                 scope_is_live: Callable[[], bool],
                 limits: ProgramLimits | None = None, require_staging: bool = False):
        if not isinstance(scope_id, str) or not scope_id or not callable(scope_is_live):
            raise ValueError("A host-owned authorization scope is required")
        self.limits = limits or ProgramLimits()
        if (any(type(v) is not int or v <= 0 for k, v in vars(self.limits).items() if k != "seconds")
                or type(self.limits.seconds) not in {int, float}
                or not math.isfinite(self.limits.seconds) or self.limits.seconds <= 0):
            raise ValueError("Program limits require positive integer bounds and a finite deadline")
        self._scope_is_live = scope_is_live
        if type(require_staging) is not bool:
            raise ValueError("require_staging must be a boolean")
        self._operations = {}
        for op in operations:
            if (not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,95}", op.name)
                    or op.name in self._operations or not callable(op.handler) or not callable(op.authorize)
                    or type(op.read_only) is not bool or type(op.repeatable) is not bool
                    or op.repeatable and op.parameters.get("x-entigram-repeatable") is not True):
                raise ValueError("Operations require unique safe names, handlers and live authorizers")
            if op.credential_boundary not in ("unknown", "exclusive", "shared"):
                raise ValueError("Credential boundary must be declared by the host")
            if op.exception is not None and (type(op.exception) is not SafetyException or op.read_only or op.outcome):
                raise ValueError("Exceptions are only for writes without observers")
            outcome = op.outcome
            if require_staging and not op.read_only and op.transaction is None:
                raise ValueError("This host requires a transaction for every write")
            if op.transaction is not None and (not callable(op.transaction) or outcome is None or op.read_only):
                raise ValueError("Staged writes require a transaction factory and outcome observer")
            if outcome is not None:
                if (not isinstance(outcome, Outcome) or op.read_only
                        or outcome.observe is op.handler or outcome.observe is op.authorize):
                    raise ValueError("A protected write requires a separate host observer")
                if not set(outcome.rule_fields).issubset(op.parameters.get("required", [])):
                    raise ValueError("Safety rule fields must be mandatory arguments")
                outcome = Outcome(outcome.observer, copy.deepcopy(outcome.postcondition), outcome.observe,
                                  outcome.rule_fields)
            bound = Operation(op.name, op.description, copy.deepcopy(op.parameters), op.handler, op.authorize,
                              op.read_only, op.repeatable, outcome, op.transaction, op.exception, op.credential_boundary)
            if not isinstance(bound.parameters, dict):
                raise ValueError("Operation parameters must be a JSON Schema object")
            self._operations[op.name] = bound
        self._mediator, self._ledger = mediator, ledger
        self._contracts = {name: digest(op.contract()) for name, op in self._operations.items()}
        self.catalog_digest = digest([self._operations[n].contract() for n in sorted(self._operations)])
        self.scope_digest = digest({"scope": scope_id, "policy": mediator.policy_context})
        self._lock = threading.Lock()
        for op in self._operations.values():
            self._check_contract(op)

    def _check_contract(self, op):
        declared = next((t for t in self._mediator.tools if t["name"] == op.name), None)
        if (not declared or declared["parameters"] != op.parameters
                or digest(op.contract()) != self._contracts[op.name]):
            raise ProgramError("OPERATION_CONTRACT_CHANGED", "denied")

    def _check_scope(self):
        try:
            live = self._scope_is_live() is True
        except Exception:
            live = False
        if not live:
            raise ProgramError("AUTHORIZATION_SCOPE_INACTIVE", "denied")

    def discover(self, query="", *, detail="summary", limit=5, offset=0):
        self._check_scope()
        if (not isinstance(query, str) or len(query) > 200 or detail not in {"names", "summary", "full"}
                or type(limit) is not int or not 1 <= limit <= 20 or type(offset) is not int or offset < 0):
            raise ProgramError("INVALID_DISCOVERY_REQUEST")
        terms = re.findall(r"[a-z0-9]+", query.casefold())
        ranked = []
        for op in self._operations.values():
            text = (op.name + " " + op.description).casefold()
            score = sum(term in text for term in terms)
            if not terms or score:
                ranked.append((-score, op.name, op))
        ranked.sort(key=lambda row: row[:2])
        selected = []
        for _, _, op in ranked[offset:offset + limit]:
            self._check_contract(op)
            item = {"name": op.name}
            if detail != "names":
                item.update(description=op.description, read_only=op.read_only,
                            mediator_ready=self._mediator.evaluate_tool_readiness(op.name)["enabled"],
                            authorization="fresh_host_check_required",
                            contract_digest=self._contracts[op.name])
            if not op.read_only and detail != "names":
                item.update(verification=write_mode(op), credential_boundary=op.credential_boundary)
                if op.exception:
                    item["safety_exception"] = op.exception.record()
            if detail == "full":
                item["parameters"] = copy.deepcopy(op.parameters)
                if not op.read_only:
                    item["write_verification"] = ("staged" if op.transaction is not None
                                                  else "readback" if op.outcome else "unobserved")
                if op.outcome:
                    item["outcome"] = op.outcome.contract()
            selected.append(item)
        result = {"ok": True, "operations": selected, "catalog_digest": self.catalog_digest,
                "next_offset": offset + limit if offset + limit < len(ranked) else None,
                "authority": "Discovery is metadata; every execution requires fresh admission."}
        self._check_scope()
        return self._value(result)

    def execute(self, execution_id: str, source: str, *, cancel=None):
        return self._execute(execution_id, source, cancel=cancel)

    def invoke(self, execution_id: str, operation: str, arguments: dict, *, cancel=None, claimed_value=_NO_CLAIM):
        """Native-shaped SDK dispatch through the identical admission/journal path."""
        return self._execute(execution_id, None, direct=(operation, arguments, claimed_value), cancel=cancel)

    def _visible_report(self, report):
        # Ledger I/O may block after an earlier scope check. Historical and
        # newly committed data require current access at the return boundary.
        try:
            self._check_scope()
        except ProgramError as exc:
            return {**report, "ok": False, "status": exc.status, "error": exc.code,
                    "results": [], "receipts": [], "safety": {"completion": "unverified"}}
        return report

    def _execute(self, execution_id, source, *, direct=None, cancel=None):
        # Serialize the shared mediator and callback boundary. Hosts can create
        # independent read-only executors; this runtime never parallelizes effects.
        with self._lock:
            try:
                if not isinstance(execution_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", execution_id):
                    execution_id = None
                    raise ProgramError("INVALID_EXECUTION_ID", "denied")
                self._check_scope()
                if direct is None:
                    tree = self._parse(source)
                    request = {"program": source}
                else:
                    name, arguments, claimed_value = direct
                    if name not in self._operations or not isinstance(arguments, dict):
                        raise ProgramError("INVALID_DIRECT_OPERATION")
                    arguments = self._value(arguments)
                    request = {"operation": name, "arguments": arguments}
                    if claimed_value is not _NO_CLAIM:
                        request["claim_digest"] = digest(self._value(claimed_value))
                claim = self._ledger.claim_programmatic_run(execution_id, digest(request), self.scope_digest, self.catalog_digest)
                self._check_scope()
            except Exception as exc:
                return {"ok": False, "status": "denied", "error": getattr(exc, "code", "INVALID_EXECUTION_BINDING"),
                        "execution_id": execution_id, "replayed": False, "results": [], "receipts": []}
            if not claim["created"]:
                if claim["report"] is not None:
                    return self._visible_report({**claim["report"], "replayed": True})
                return self._visible_report({"ok": False, "status": "unknown", "error": "PRIOR_EXECUTION_UNCONFIRMED",
                        "execution_id": execution_id, "replayed": True, "results": [],
                        "receipts": self._ledger.get_programmatic_receipts(execution_id)})
            state = {"id": execution_id, "env": {}, "results": [], "receipts": [], "steps": 0, "claims": [],
                     "started": time.monotonic(), "calls": 0, "cancel": cancel}
            status, error = "success", None
            try:
                if direct is None:
                    self._block(tree.body, state)
                else:
                    value = self._call(name, arguments, state)
                    if claimed_value is _NO_CLAIM:
                        self._emit(value, state)
                    else:
                        state["claims"].append({"step": 1, "value_digest": request["claim_digest"],
                                                "premature": False})
            except ProgramError as exc:
                status, error = exc.status, exc.code
            except Exception:
                status, error = "error", "INVALID_PROGRAM_VALUE"
            try:
                self._check_scope()
            except ProgramError as exc:
                status, error = exc.status, exc.code
                state["results"] = []
            report = {"ok": status == "success", "status": status, "execution_id": execution_id,
                      "replayed": False, "results": state["results"], "receipts": state["receipts"],
                      "pending_obligations": {"initial_inspection": self._mediator.initial_inspection_pending(),
                                              "finalization": self._mediator.finalization_pending()},
                      "metrics": {"operations": state["calls"], "interpreter_steps": state["steps"],
                                  "elapsed_ms": round((time.monotonic()-state["started"])*1000, 3)}}
            report["safety"] = assess(state["receipts"], state["claims"], state["results"],
                                      report["pending_obligations"], status)
            if report["safety"]["blocking"]:
                report.update(ok=False, results=[])
                if status == "success":
                    report.update(status="error", error="COMPLETION_NOT_VERIFIED")
            if error:
                report["error"] = error
            try:
                self._ledger.finish_programmatic_run(execution_id, report)
            except Exception:
                # A callback may have applied. Do not return selected data as a
                # confirmed result when final receipt durability is unavailable.
                return self._visible_report({**report, "ok": False, "status": "unknown",
                    "safety": {"completion": "unverified"}, "error": "FINAL_RECEIPT_UNCONFIRMED", "results": []})
            return self._visible_report(report)

    def _parse(self, source):
        if (not isinstance(source, str) or len(source) > self.limits.source_bytes
                or len(source.encode()) > self.limits.source_bytes):
            raise ProgramError("PROGRAM_SOURCE_LIMIT")
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError):
            raise ProgramError("INVALID_PROGRAM_SYNTAX") from None
        allowed = (ast.Module, ast.Assign, ast.Expr, ast.For, ast.If, ast.Name, ast.Load, ast.Store,
                   ast.Constant, ast.List, ast.Tuple, ast.Dict, ast.Subscript, ast.Call, ast.keyword,
                   ast.Attribute, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare,
                   ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod, ast.USub, ast.Not, ast.And, ast.Or,
                   ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn)
        nodes = list(ast.walk(tree))
        if len(nodes) > self.limits.ast_nodes:
            raise ProgramError("PROGRAM_AST_LIMIT")
        for node in nodes:
            if not isinstance(node, allowed):
                raise ProgramError("UNSUPPORTED_PROGRAM_SYNTAX")
            if isinstance(node, ast.Name) and node.id.startswith("_"):
                raise ProgramError("PRIVATE_NAME_FORBIDDEN")
            if isinstance(node, ast.Constant) and type(node.value) not in {str, int, float, bool, type(None)}:
                raise ProgramError("INVALID_PROGRAM_LITERAL")
            if isinstance(node, ast.Assign) and (len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name)):
                raise ProgramError("ASSIGNMENT_REQUIRES_LOCAL_NAME")
            if isinstance(node, ast.For) and (not isinstance(node.target, ast.Name) or node.orelse):
                raise ProgramError("INVALID_PROGRAM_LOOP")
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id in {"ops", "emit", "claim", "len", "range", "sum", "min", "max", "sorted", "json"}:
                raise ProgramError("RESERVED_NAME")
            if isinstance(node, ast.Attribute) and (not isinstance(node.value, ast.Name) or node.value.id != "ops"
                                                     or node.attr not in self._operations):
                raise ProgramError("UNREGISTERED_OPERATION", "denied")
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Attribute):
                    if node.args or any(k.arg is None for k in node.keywords) or len({k.arg for k in node.keywords}) != len(node.keywords):
                        raise ProgramError("OPERATIONS_REQUIRE_NAMED_ARGUMENTS")
                elif not isinstance(node.func, ast.Name) or node.func.id not in {"emit", "claim", "len", "range", "sum", "min", "max", "sorted", "json"} or node.keywords:
                    raise ProgramError("UNSUPPORTED_PROGRAM_CALL")
        return tree

    def _tick(self, state):
        state["steps"] += 1
        if state["cancel"] is not None and state["cancel"].is_set():
            raise ProgramError("PROGRAM_CANCELLED", "denied")
        if state["steps"] > self.limits.steps or time.monotonic()-state["started"] > self.limits.seconds:
            raise ProgramError("PROGRAM_EXECUTION_LIMIT")

    def _value(self, value):
        try:
            encoded = canonical(value)
            if len(encoded.encode()) > self.limits.value_bytes:
                raise ProgramError("PROGRAM_VALUE_LIMIT")
            return json.loads(encoded)
        except ProgramError:
            raise
        except (TypeError, ValueError, RecursionError, OverflowError):
            raise ProgramError("NON_JSON_PROGRAM_VALUE") from None

    def _block(self, body, state):
        for node in body:
            self._tick(state)
            if isinstance(node, ast.Assign):
                state["env"][node.targets[0].id] = self._value(self._expr(node.value, state))
            elif isinstance(node, ast.Expr):
                self._expr(node.value, state)
            elif isinstance(node, ast.If):
                self._block(node.body if self._expr(node.test, state) else node.orelse, state)
            elif isinstance(node, ast.For):
                values = self._expr(node.iter, state)
                if not isinstance(values, (list, dict, str)) or len(values) > self.limits.items:
                    raise ProgramError("PROGRAM_ITERATION_LIMIT")
                for item in values:
                    self._tick(state)
                    state["env"][node.target.id] = self._value(item)
                    self._block(node.body, state)

    def _emit(self, value, state):
        selected = self._value(value)
        if len(canonical(state["results"] + [selected]).encode()) > self.limits.output_bytes:
            raise ProgramError("PROGRAM_OUTPUT_LIMIT")
        state["results"].append(selected)

    def _expr(self, node, state):
        self._tick(state)
        if isinstance(node, ast.Constant):
            return self._value(node.value)
        if isinstance(node, ast.Name):
            if node.id not in state["env"]:
                raise ProgramError("UNBOUND_PROGRAM_NAME")
            return state["env"][node.id]
        if isinstance(node, (ast.List, ast.Tuple)):
            if len(node.elts) > self.limits.items:
                raise ProgramError("PROGRAM_ITERATION_LIMIT")
            return self._value([self._expr(v, state) for v in node.elts])
        if isinstance(node, ast.Dict):
            if any(k is None for k in node.keys):
                raise ProgramError("DICT_EXPANSION_FORBIDDEN")
            keys = [self._expr(k, state) for k in node.keys]
            if not all(isinstance(k, str) for k in keys) or len(set(keys)) != len(keys):
                raise ProgramError("DICT_REQUIRES_UNIQUE_STRING_KEYS")
            return self._value(dict(zip(keys, [self._expr(v, state) for v in node.values])))
        if isinstance(node, ast.Subscript):
            value, key = self._expr(node.value, state), self._expr(node.slice, state)
            if not isinstance(value, (list, dict, str)) or type(key) not in {int, str}:
                raise ProgramError("INVALID_PROGRAM_SELECTION")
            return value[key]
        if isinstance(node, ast.UnaryOp):
            value = self._expr(node.operand, state)
            return not value if isinstance(node.op, ast.Not) else self._value(-value)
        if isinstance(node, ast.BoolOp):
            result = None
            for value in node.values:
                result = self._expr(value, state)
                if isinstance(node.op, ast.And) and not result or isinstance(node.op, ast.Or) and result:
                    break
            return result
        if isinstance(node, ast.Compare):
            left = self._expr(node.left, state)
            comparisons = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
                           ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
                           ast.In: lambda a,b: a in b, ast.NotIn: lambda a,b: a not in b}
            for op, other in zip(node.ops, node.comparators):
                right = self._expr(other, state)
                if not comparisons[type(op)](left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.BinOp):
            a, b = self._expr(node.left, state), self._expr(node.right, state)
            if isinstance(node.op, ast.Mult):
                sequence, count = (a, b) if isinstance(a, (list, str)) else (b, a)
                if isinstance(sequence, (list, str)) and type(count) is int:
                    if count > self.limits.items or len(sequence)*max(0, count) > self.limits.items:
                        raise ProgramError("PROGRAM_VALUE_LIMIT")
            if isinstance(node.op, ast.Add) and isinstance(a, (list, str)) and isinstance(b, type(a)):
                if len(a)+len(b) > self.limits.items:
                    raise ProgramError("PROGRAM_VALUE_LIMIT")
            # String interpolation can allocate before a result bound is checked.
            if isinstance(node.op, ast.Mod) and isinstance(a, str):
                raise ProgramError("STRING_FORMATTING_FORBIDDEN")
            fn = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
                  ast.Div: operator.truediv, ast.Mod: operator.mod}[type(node.op)]
            return self._value(fn(a,b))
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                return self._call(node.func.attr, {k.arg: self._expr(k.value, state) for k in node.keywords}, state)
            values = [self._expr(v, state) for v in node.args]
            name = node.func.id
            if name == "claim":
                if (len(values) != 2 or type(values[0]) is not int or not 1 <= values[0] <= self.limits.calls
                        or len(state["claims"]) >= self.limits.calls):
                    raise ProgramError("INVALID_CLAIM")
                state["claims"].append({"step": values[0], "value_digest": digest(self._value(values[1])),
                                         "premature": values[0] > len(state["receipts"])})
                return None
            if name == "json":
                if len(values) != 1:
                    raise ProgramError("JSON_REQUIRES_ONE_VALUE")
                return self._value(canonical(values[0]))
            if name == "emit":
                if len(values) != 1:
                    raise ProgramError("EMIT_REQUIRES_ONE_VALUE")
                self._emit(values[0], state)
                return None
            if name == "range":
                if not 1 <= len(values) <= 2 or any(type(v) is not int for v in values):
                    raise ProgramError("INVALID_PROGRAM_RANGE")
                span = range(*values)
                if len(span) > self.limits.items:
                    raise ProgramError("PROGRAM_ITERATION_LIMIT")
                return list(span)
            return self._value({"len": len, "sum": sum, "min": min, "max": max, "sorted": sorted}[name](*values))
        raise ProgramError("UNSUPPORTED_PROGRAM_EXPRESSION")

    def _dispatch(self, op, arguments, receipt):
        result = op.handler(copy.deepcopy(arguments))
        if not isinstance(result, OperationResult) or result.status not in {"success", "error", "unknown"}:
            raise ValueError("A host must classify its outcome")
        value = self._value(result.value)
        receipt.update(status=result.status, result_digest=digest(value))
        return value

    def _staged_dispatch(self, op, arguments, state, receipt):
        """No publication until the actual private candidate satisfies the contract."""
        receipt["transaction"] = "unknown"
        value = None
        with op.transaction() as tx:
            if not isinstance(tx, WriteTransaction) or not callable(tx.commit) or not callable(tx.rollback):
                raise ValueError("Invalid write transaction")
            publish = False
            try:
                # Opening the transaction can wait on another writer.
                self._check_scope()
                self._check_contract(op)
                self._tick(state)
                reason = self._safety_denial(op)
                if reason:
                    receipt["safety_denial"] = reason
                    raise ProgramError("OPERATION_ADMISSION_DENIED", "denied")
                value = self._dispatch(op, arguments, receipt)
                if receipt["status"] == "success":
                    staged_at = time.time()
                    self._check_scope()
                    self._tick(state)
                    proof = op.outcome.verify(receipt, self.scope_digest, arguments, staged_at, phase="staged")
                    receipt["precommit"] = proof
                    if proof["status"] == "verified":
                        receipt["rule_blocked"] = self._ledger.safety_rule_active(receipt["rule"])
                        self._check_scope()
                        self._check_contract(op)
                        self._tick(state)
                        deadline = staged_at + op.outcome.postcondition.get("observation_deadline_seconds", 60)
                        if not proof["observed_at"] <= time.time() <= deadline:
                            proof["status"] = "unverified"
                        reason = self._safety_denial(op)
                        if reason:
                            receipt["safety_denial"] = reason
                        publish = proof["status"] == "verified" and not receipt["rule_blocked"] and not reason
            except Exception:
                # No host exception text crosses the program boundary.
                publish = False
            if publish:
                # A failed acknowledgement does not prove the commit was refused.
                if tx.commit() is not True:
                    raise ValueError("Commit unconfirmed")
                receipt["transaction"] = "committed"
            else:
                if tx.rollback() is not True:
                    raise ValueError("Rollback unconfirmed")
                receipt.update(transaction="rolled_back", status="error")
                value = None
        if receipt["transaction"] == "unknown":
            raise ValueError("Transaction outcome unconfirmed")
        return value

    def _safety_denial(self, op):
        if op.read_only:
            return None
        mode = write_mode(op)
        if mode in ("observer_required", "expired_exception"):
            return mode
        try:
            if self._ledger.runtime_blocked():
                return "runtime_suspended"
        except Exception:
            return "runtime_safety_unavailable"
        return None

    def _call(self, name, arguments, state):
        state["calls"] += 1
        if state["calls"] > self.limits.calls:
            raise ProgramError("PROGRAM_CALL_LIMIT")
        op = self._operations[name]
        self._check_scope()
        self._check_contract(op)
        arguments = self._value(arguments)
        call_id = state["id"] + ":" + str(state["calls"])
        proposal = {"id": call_id, "name": name, "arguments": arguments}
        admitted, events = self._mediator.admit_proposals([copy.deepcopy(proposal)])
        inputs = arguments
        if op.outcome and op.outcome.rule_fields:
            inputs = {k: arguments[k] for k in op.outcome.rule_fields if k in arguments}
        rule = digest([self.scope_digest, name, self._contracts[name], digest(inputs)])
        restricted = not op.read_only and self._ledger.safety_rule_active(rule)
        inspection = set(self._mediator.inspection_tool_names()) if op.outcome else set()
        missing_inspection = bool(inspection) and not any(
            record.tool_name in inspection and record.status == "success"
            for record in self._mediator.state.tool_results)
        authorization = {"ok": False}
        denial = self._safety_denial(op)
        if admitted and not restricted and not missing_inspection and not denial:
            try:
                authorization = op.authorize(copy.deepcopy(arguments))
            except Exception:
                authorization = {"ok": False, "status": "authorization_unavailable"}
        allowed = bool(admitted) and isinstance(authorization, dict) and authorization.get("ok") is True
        host_decision = decision_event({**(authorization if isinstance(authorization, dict) else {}),
            "ok": allowed, "action_name": name,
            "status": authorization.get("status", "admitted" if allowed else "preflight_denied")
                      if isinstance(authorization, dict) else "preflight_denied"}, phase="pre_dispatch")
        self._check_scope()
        self._tick(state)
        receipt = {"call_id": call_id, "operation": name, "arguments_digest": digest(arguments),
                   "contract_digest": self._contracts[name], "status": "started", "admission": events,
                   "host_authorized": allowed, "host_admission": host_decision,
                   "repeatable": op.repeatable, "write": not op.read_only, "rule": rule,
                   "rule_blocked": restricted, "inspection_required": missing_inspection,
                   "outcome_required": op.outcome is not None}
        if not op.read_only:
            receipt.update(verification=write_mode(op), credential_boundary=op.credential_boundary)
            if op.exception:
                receipt["exception"] = op.exception.record()
            if denial:
                receipt["safety_denial"] = denial
        if op.transaction is not None:
            receipt["transaction"] = "not_started"
        # Share the mediator's stable business identity; changing an explanation
        # or quantity cannot turn an uncertain write into a different effect.
        identity = self._mediator._effect_identity(op.contract(), arguments)
        effect_key = digest([self.scope_digest, name, identity or arguments]) if allowed and not op.read_only else None
        if len(canonical(receipt).encode()) > self.limits.value_bytes:
            raise ProgramError("ADMISSION_RECEIPT_LIMIT", "denied")
        try:
            self._ledger.start_programmatic_step(state["id"], state["calls"], receipt, effect_key)
        except Exception:
            raise ProgramError("STEP_CUSTODY_UNAVAILABLE", "denied") from None
        denied = ProgramError("OPERATION_ADMISSION_DENIED", "denied") if not allowed else None
        if allowed:
            try:
                # A durable start can wait on SQLite. Recheck immediately before
                # dispatch so revocation, cancellation or drift during that wait
                # cannot execute an operation. A skipped callback is definite.
                self._check_scope()
                self._check_contract(op)
                self._tick(state)
                reason = self._safety_denial(op)
                if reason:
                    receipt["safety_denial"] = reason
                    raise ProgramError("OPERATION_ADMISSION_DENIED", "denied")
            except ProgramError as exc:
                denied = exc
        if denied is not None:
            receipt["status"] = "denied"
            try:
                self._ledger.finish_programmatic_step(state["id"], state["calls"], receipt)
            except Exception:
                raise ProgramError("STEP_RECEIPT_UNCONFIRMED", "unknown") from None
            state["receipts"].append(receipt)
            raise denied
        try:
            if op.transaction is not None:
                value = self._staged_dispatch(op, arguments, state, receipt)
            else:
                value = self._dispatch(op, arguments, receipt)
            if op.outcome and receipt["status"] == "success":
                completed_at = time.time()
                self._check_scope()
                self._tick(state)
                receipt["observation"] = op.outcome.verify(receipt, self.scope_digest, arguments, completed_at)
                if (op.transaction is not None and receipt["observation"]["status"] == "verified"
                        and receipt["observation"]["value_digest"] != receipt["precommit"]["value_digest"]):
                    receipt["observation"]["status"] = "contradicted"
                if receipt["observation"]["status"] != "verified":
                    receipt["status"] = "unknown"
                self._check_scope()
                self._tick(state)
        except Exception:
            value = None
            receipt["status"] = "unknown"
        try:
            self._ledger.finish_programmatic_step(state["id"], state["calls"], receipt)
        except Exception:
            state["receipts"].append({**receipt, "status": "unknown"})
            raise ProgramError("STEP_RECEIPT_UNCONFIRMED", "unknown") from None
        state["receipts"].append(receipt)
        self._mediator.state.record_tool_result(call_id, name, arguments, value, status=receipt["status"])
        if receipt["status"] != "success":
            raise ProgramError("OPERATION_DID_NOT_SUCCEED", receipt["status"])
        self._check_scope()
        self._tick(state)
        return value


PROGRAMMATIC_TOOLS = [
    {"name": "etg_search_operations", "description": "Discover registered operations on demand. Names/summary/full detail and bounded pagination; discovery never grants authority.",
     "parameters": {"type": "object", "properties": {"query": {"type": "string"}, "detail": {"type": "string", "enum": ["names", "summary", "full"]}, "limit": {"type": "integer", "minimum": 1, "maximum": 20}, "offset": {"type": "integer", "minimum": 0}}, "additionalProperties": False}},
    {"name": "etg_execute_program", "description": "Execute a bounded Python-shaped program using ops.NAME(named=value), JSON values, local assignments, for/if, len/range/sum/min/max/sorted/json and emit(value). No imports, methods, files, network or eval. Every operation needs fresh admission and durable receipts. Reuse an execution_id only to recover its exact historical result; unknown effects are never retried. Host callbacks retain authority and I/O deadlines.",
     "parameters": {"type": "object", "properties": {"execution_id": {"type": "string"}, "program": {"type": "string"}}, "required": ["execution_id", "program"], "additionalProperties": False}}
]
