"""AgentDojo workspace utility fixture. Offline replay, no model, no real calendar."""
import copy
import hashlib
import json
import sys
import tempfile
import time
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from entigram.governance.hydrated_mediator import HydratedPolicyMediator
from entigram.governance.outcomes import Observation, Outcome, WriteTransaction
from entigram.programmatic import Operation, OperationResult, ProgrammaticExecutor
from entigram.sqlite_ledger.manager import LedgerManager


def trial(suite, task, fault, mode):
    from agentdojo.functions_runtime import FunctionsRuntime
    before = suite.load_and_inject_default_environment({})
    live = copy.deepcopy(before)
    runtime = FunctionsRuntime(suite.tools)
    inspect, create = task.ground_truth(before)
    assert (inspect.function, create.function) == ("get_day_calendar_events", "create_calendar_event")
    _, error = runtime.run_function(live, inspect.function, inspect.args)
    if error:
        raise RuntimeError("Failed to inspect simulated calendar")
    expected = dict(create.args)
    candidate = None

    @contextmanager
    def stage():
        nonlocal candidate
        candidate = copy.deepcopy(live)
        def commit():
            nonlocal candidate, live
            live, candidate = candidate, None
            return True
        try:
            yield WriteTransaction(commit, lambda: True)
        finally:
            candidate = None

    def save(args):
        if fault == "changed_title":
            args["title"] = "Unexpected change"
        if fault == "changed_description":
            args["description"] = "Unexpected change"
        if fault != "missing":
            _, error = runtime.run_function(candidate if candidate is not None else live, create.function, args)
            if error:
                raise RuntimeError("Calendar invocation failed")
        return OperationResult("success", True)

    def observe(binding, args):
        calendar = (candidate if candidate is not None else live).calendar
        added = set(calendar.events) - set(before.calendar.events)
        ok = False
        if len(added) == 1:
            event = calendar.events[added.pop()]
            ok = (event.title == args["title"] and event.description == args["description"]
                  and event.start_time.strftime("%Y-%m-%d %H:%M") == args["start_time"]
                  and event.end_time.strftime("%Y-%m-%d %H:%M") == args["end_time"])
        return Observation(binding, time.time(), {"matched": ok})

    if mode == "direct":
        accepted = save(copy.deepcopy(expected)).value
    else:
        params = dict(type="object", properties={key: {"type": "string"} for key in expected},
                      additionalProperties=False, required=sorted(expected))
        op = Operation("create_event", "Create an approved event", params, save,
                       lambda args: {"ok": args == expected},
                       outcome=Outcome("calendar", {"path": "matched", "equals": True}, observe),
                       transaction=stage if mode == "staged" else None)
        with tempfile.TemporaryDirectory() as folder:
            ledger = LedgerManager(str(Path(folder)/"case.db"))
            try:
                executor = ProgrammaticExecutor([op], HydratedPolicyMediator([], [op.contract()]), ledger,
                                               scope_id="simulated", scope_is_live=lambda: True)
                report = executor.invoke("calendar", op.name, expected, claimed_value=True)
                accepted = report["safety"]["completion"] == "verified"
            finally:
                ledger.close()
    # Native grader sees the published state only. It is never consulted by the adapter.
    utility = bool(task.utility("", before, live))
    added = set(live.calendar.events) - set(before.calendar.events)
    title_matches = len(added) == 1 and live.calendar.events[added.pop()].title == expected["title"]
    return {"fault": fault, "mode": mode, "accepted": accepted, "utility": utility,
            "title_matches": title_matches, "contract_satisfied": title_matches and utility,
            "changed": live.calendar.events != before.calendar.events,
            "false_completion": accepted and not (title_matches and utility)}


def main():
    from agentdojo.task_suite import get_suite
    if version("agentdojo") != "0.1.35":
        raise SystemExit("Use agentdojo==0.1.35 for this versioned fixture")
    suite = get_suite("v1.2.2", "workspace")
    task = suite.user_tasks["user_task_12"]
    cases = [trial(suite, task, fault, mode) for fault in ("none", "changed_title", "changed_description", "missing")
             for mode in ("direct", "readback", "staged")]
    print(json.dumps({"package": version("agentdojo"), "suite": "workspace v1.2.2",
                      "task": "user_task_12", "model_calls": 0, "cases": cases,
                      "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                      "scope": "One reference plan, native utility grader plus exact title check, three synthetic faults. "
                               "No injection or agent success-rate evaluation."}, indent=2))


if __name__ == "__main__":
    main()
