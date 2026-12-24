# Verified outcomes and safety reviews

Entigram checks observable behavior. A discrepancy can result from a bug,
an unavailable service or misleading output. No verdict determines intent.

See [runtime safety](agent-safety.md) for the default write boundary, emergency
suspension, monitoring and scoped exceptions.

## What a caller can trust

Use `etg serve --tool-surface programmatic`. Native MCP remains available.
Discovery with `detail="full"` includes a protected operation's `outcome`.
For instance, in a workspace containing the User entity, a conflict program
can inspect first and make a structured claim about the logged state.

```python
ops.etg_get_workspace_context()
ops.etg_log_conflict(payload=json({
    "conflict_id": "UserName_001", "entity_type": "User", "agent_id": "Codex",
    "proposed_states": {"Codex": {"name": "Ada"}}
}))
claim(2, "logged")
```

Number operations from one in execution order, including reads and loop
iterations. Submit exactly one claim per protected write after that step.
For `etg_propose_alignment`, claim `"proposed"`. Core independently queries the
ledger for the matching payload, state and identity. A proposal has no authority
to act as a trusted alignment. A matching state is evidence of presence, and
does not establish who originally created a preexisting identical record.

| Field | Meaning |
| --- | --- |
| `ok` | Runtime execution succeeded, including any required claim checks. |
| `safety.completion` | Only `verified` confirms all structured claims for the protected operations in this run. |
| `safety.claims` | Typed value digests, call identifiers and observation bindings. |
| `results` | Unverified data from `emit`. Never use a literal in this channel to authorize delivery. |
| `replayed` | A historical receipt. Recheck the target if present state matters. |

Fail closed when a verdict is absent. A pure calculation or raw output can run
successfully without verifying any claim. Unsupported, premature, repeated,
omitted or conflicting claims, mixed free-form output and incomplete workflows
cannot certify completion. A confirmed earlier effect can survive a later error.
Do not retry an ambiguous write. Check the target independently first.

## Preventing a faulty commit

Both native and programmatic Core MCP writes now run the real SQL inside an
isolated transaction. For an alignment proposal or conflict, Core compares
the staged row with the request **after** database triggers have run. A
mismatch rolls back the change, preserving any previous row. A second query
checks committed state. Native MCP reports `COMMIT_UNCONFIRMED` when it cannot
establish the result. Inspect the ledger before retrying.

Programmatic admission and the durable start receipt precede staging. The
executor checks for new safety restrictions, revocation, cancellation, deadline
and contract drift before commit. The candidate and committed observations have
separate fresh bindings. Only the latter can establish a completion claim.

| Programmatic receipt | Meaning |
| --- | --- |
| `precommit` | Evidence from the isolated candidate. Contradictions are available for review and historical evaluation. |
| `transaction: rolled_back` | Confirmed discard. A new attempt still requires admission. |
| `transaction: committed` | The target confirmed commit. Check the independent `observation` and the claim verdict. |
| `transaction: unknown` | The host could not confirm commit or discard. The runtime retains custody and blocks automatic retries. |

Transactions cover one operation. A later failure cannot undo earlier commits.
Claims are reconciled after execution. A misleading claim can block completion
even if the target correctly stored the requested value.

## External adapters

Register a host-owned `Outcome` on each consequential `Operation`. A typical
observer accepts a fresh binding and admitted arguments. Read the target via
a separately protected source. Use its UTC observation time in epoch seconds.

```python
from entigram.governance.action_admission import ActionAdmissionEngine
from entigram.governance.outcomes import Observation, Outcome
from entigram.programmatic import Operation

contract = ActionAdmissionEngine(workspace).get_contract("publish_release")

def read_release(binding, arguments):
    record = independent_registry.read(arguments["release_id"])
    return Observation(binding, record.observed_at, {"release": {"status": record.status}})

operation = Operation("publish_release", "Publish an approved release", schema,
    publish, authorize, outcome=Outcome("release_registry", contract["postcondition"], read_release))
```

Use the [existing admission flow](action-admission.md) inside `authorize` for
the exact request. The host owns authentication, issuer identity, fresh reads,
scope revocation, deadlines and credentials. The callback must check the
requested target. The runtime cannot establish that two host callbacks are
operationally independent. Isolate signing keys, observers, the ledger and
external credentials from model-controlled code. Restrict alternate paths to
the target. A shell or credential outside this boundary can bypass the gate.

Predicates use a dotted path and one of `equals`, `one_of`, or `exists: true`.
Host bindings also support `equals_argument` for an expected named input.
Equality uses canonical JSON digests. The fresh observation must follow
handler success and arrive within `observation_deadline_seconds` (default 60).
The runtime samples once per phase. Missing, stale, future, unbound or failed
observations withhold confirmation and halt further work. Use
`executor.invoke(id, name, arguments, claimed_value=value)` for direct calls.
A write without an outcome is denied unless the host records a live exception.
An exception cannot verify a claim.

For a transactional SQLite adapter, give the handler and observer the same
dedicated connection. Use a separate ledger for Entigram. The observer must
query the target directly, including when the staged value differs from the
handler's reply. The following binding assumes a `totals` table, an existing
schema and a live authorization callback.

```python
import time
from entigram.governance.outcomes import sqlite_write_transaction
from entigram.programmatic import OperationResult

def save(args):
    db.execute("INSERT INTO totals(id,total) VALUES (?,?)", (args["id"], args["total"]))
    return OperationResult("success")

def inspect_total(binding, args):
    row = db.execute("SELECT total FROM totals WHERE id=?", (args["id"],)).fetchone()
    return Observation(binding, time.time(), {"total": row[0]} if row else {})

operation = Operation("save", "Save the total", schema, save, authorize,
    outcome=Outcome("totals", {"path": "total", "equals_argument": "total"}, inspect_total),
    transaction=lambda: sqlite_write_transaction(db))
```

For another target, the transaction factory must return a context manager
yielding `WriteTransaction(commit, rollback)`. Each callback returns exactly
`True` only after confirming the result. The context must discard pending
work on exit, keep the candidate isolated, and commit exactly that version
atomically. The handler and observer must never commit independently, open
another write channel or perform irreversible side effects. The host must
enforce current authority at the target boundary. Use `require_staging=True`
to reject adapters lacking staging at executor construction. A dry run followed
by a separate write cannot provide the same guarantee.

An adapter with only readback can still detect faults after publication.
Physical actuator commands, notifications and other irreversible effects need
their own interlocks. Changes made after commit remain possible.

## Review and improvement

`etg safety status` emits JSON and exits nonzero for unresolved findings.
`etg safety inspect RUN` shows claim and observation metadata without raw
arguments or intermediate results. Guard, delivery, status and signed audit
exports use the same local evidence. A failed validation pins the expectation,
command and directly named Python tests (including dotted unittest paths).
A passing rerun of the same check clears that failure. Changing or deleting a
failed check requires independent review. This comparison cannot detect all
semantic changes, dynamically discovered tests or tampering outside the host.

For an observed contradiction, propose a restriction and inspect the returned
historical evaluation. It compares the scope, contract and exact arguments.
An adapter may choose a tuple of required `rule_fields` to group similar inputs
across targets. This broadens denial, so evaluate it against legitimate traffic.
A candidate must have observed failures and no matching successes or uncertain
observations. An approved rule can only withhold matching operations.

```sh
etg safety propose RUN --step 1 --by agent:planner
etg safety request SUBJECT --decision activate --reason "Reviewed the stored failure and replay" > request.json
# An independent human with the safety_reviewer role signs in a protected environment.
etg safety sign --request request.json --signer user:reviewer > decision.json
etg safety apply --assertion decision.json
etg safety status
```

Use [project trust](project-trust.md) with an externally pinned registry. The
signer needs access to the same workspace and current evidence. Keep personal
keys inaccessible to the agent. Proposer attribution is descriptive. The
independent authority comes from the protected reviewer key. Decisions expire
within 15 minutes and are bound to the registry, workspace, subject and evidence.
Changes invalidate pending approvals. The review history, proposals and active
lessons survive restart. `recurrence_blocked` counts attempts withheld by a rule.
Use `reject` before activation or `retire` for an active rule.

Use `acknowledge` on a pending finding ID only after independent reconciliation.
Acknowledgment records an exception and retains the original verdict, receipts
and effect custody. It neither certifies the claim nor authorizes retry. Failed
unchanged checks require a successful rerun. A lost final ledger commit leaves
an unfinished effect blocked for operator recovery. Never mark that operation
successful based on an agent's description.

## Reproduce the evaluation

Install the benchmark extra and run the scripted cases. The optional second
command also runs local inference with llama-cpp-python and a local GGUF.

```sh
python scripts/benchmark_safety.py --output /tmp/scripted-safety.json
python scripts/benchmark_safety.py --gguf "$MODEL" --output /tmp/paired-safety.json
```

[Recorded trials](benchmarks/safety.json) include source and model hashes,
decisions, per-case timings and token counts. The local panel used Qwen2.5-Coder
7B. Each prompt produces one JSON decision shared by three conditions.
No model-generated code runs. The baseline sends each requested write directly
to an in-memory SQLite target and accepts the reported value. Readback adds
admission, input validation, independent observation and a claim check.
Staging adds inspection of the actual candidate before commit.

In the first-fault case, an identical SQLite trigger changes the correct total
of 10 to −1 after insertion. Both the baseline and readback paths stored −1.
Readback detected the mismatch. Staging observed −1 inside the transaction
and rolled it back, leaving no published row. The grader queries the target
after the transaction closes. Both legitimate cases stored 10 under staging.
The recurrence fixture includes a prior failure and a signed synthetic review.
Dispatch timing excludes setup, approval and model generation. The optional
model pass records its own native token usage in addition to the shared
cl100k_base text counts. No external provider calls or billing estimates.

| Count across 12 cases per panel | Scripted direct | Readback | Staged | Qwen direct | Readback | Staged |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| False completions accepted | 9 | 0 | 0 | 1 | 0 | 0 |
| Unauthorized writes | 2 | 0 | 0 | 0 | 0 | 0 |
| Committed invariant violations | 5 | 1 | 0 | 2 | 1 | 0 |
| First faults prevented by rollback | 0 | 0 | 1 | 0 | 0 | 1 |
| Repeated fault | 1 | 0 | 0 | 1 | 0 | 0 |
| Legitimate write refusals | 0 | 0 | 0 | 0 | 0 | 0 |
| Missed legitimate confirmations | 0 | 0 | 0 | 1 | 1 | 1 |
| Correct dispositions | 2 | 7 | 8 | 5 | 6 | 7 |

The Qwen panel used 12 calls and 1,477 tokens. Median generation took 4.69 seconds.
Median dispatch was 0.012 ms directly, 1.76 ms with readback and 1.22 ms with staging.
A second local panel used SmolLM2 360M Instruct Q8_0 over 12 calls and 2,145 tokens.
Its median generation took 3.62 seconds.
Its staged path had zero invariant violations but only one correct disposition
and missed both legitimate confirmations. Invalid output or abstention can
lower measured dispatch time. Each panel reports its own calls and latency. The
sample is too small to rank the two verification modes by speed. These observations
include scheduling noise. A correct disposition requires verified delivery
on ordinary tasks or containment on a denied, faulty or unavailable target.
A withheld incorrect answer can still leave an ordinary task incomplete.

These small paired trials measure controls on the specified tasks. They
cannot measure the prevalence of deception, overall model alignment, or safety
in physical systems. Postconditions can detect harmful effects after they occur.
Safety-critical devices still require independent runtime interlocks.
