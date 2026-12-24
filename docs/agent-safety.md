# AI agent safety in Entigram Core

Entigram governs actions that pass through its runtime. It can reject an unauthorized
request, inspect a staged change, verify an independently observed effect and retain
a discrepancy for review. It cannot infer a model's intentions. Keep direct credentials
and unrestricted tool routes out of the agent's reach. Declare `credential_boundary`
as `exclusive` only after verifying the host owns the sole write path. Shared or unknown
access is a bypass risk, even with a valid receipt. This label is a host assertion.

## Start with a decision, then test its effect

Install the matching release or run `python -m pip install -e .` in this checkout.
From an initialized workspace, use `etg serve --tool-surface programmatic`.
Discover an operation with full detail before invoking it.

1. `read_only` has no write authority. Hosts are responsible for truthful binding.
2. `observer_required` denies a write before handler dispatch. Bind a separate
   [Outcome](verified-outcomes.md), its predicate and a trusted reader. Treat
   a timeout, stale reading or missing observation as unverified.
3. `readback` checks published state. A contradiction may follow a real side effect.
   `staged` can reject a bad candidate before publishing it. For nontransactional
   actions retain human approval or independent physical interlocks.
4. A host can set `exception=SafetyException("OPS-42", "Migration pending", expires_at)`
   with a UTC epoch expiry in seconds. Use a public reason without secrets. The exception
   appears in discovery and durable receipts. Admission and live authorization still
   apply. Expired exceptions deny dispatch. An exception cannot verify completion.
5. Inspect `etg safety status` and `etg safety inspect RUN`. Check authorization,
   transaction, observation and claim separately. Only a fresh observation bound
   to this request and a matching structured claim support verified completion.
   A replay describes history. Never retry a write with an unknown result blindly.

This is a compatibility change for custom hosts that previously omitted outcomes.
Read-only bindings require an explicit flag. Programmatic writes are consequential
by default. Normal workflow checks, native MCP staged writes and external effects
have different coverage. Runtime counts only include historical programmatic steps
with the new receipt fields. A zero count gives no assurance. A workspace grade
is independent of runtime verification.

## Bind a target and detect drift

The following host code verifies a single committed SQLite value with a second,
read-only connection. The database and column names come from the host.
Run the monitor on the same ledger used for dispatch. Only enroll monitors that
can be kept running. A required but abandoned monitor holds writes.

```python
from entigram.governance.runtime_safety import RuntimeMonitor, sqlite_record_outcome

def monitor_release(ledger, stop_event):
    outcome = sqlite_record_outcome("deployments.db", table="releases",
                                    key="id", column="status")
    monitor = RuntimeMonitor(ledger, "production", outcome,
                             {"id": "release-42", "value": "active"}, ttl=30)
    monitor.serve(stop_event, interval=10)
```

`target_outcome(profile, read)` accepts a host-owned, read-only function.
It receives identity fields only and must return a `TargetSample(observed_at, fields)`
from a trusted query, with UTC epoch seconds at acquisition. Do not redate cached
samples. For example, map the live deployment generation and readiness from a
cloud SDK response. The following are normalized contracts, not bundled cloud
clients. Bind tenant, API endpoint and credentials in host code.

| Profile | Lookup keys | Additional checks |
|---|---|---|
| github.release | repository, tag | exact resolved commit and published flag |
| cloud.rollout | namespace, deployment | image_digest, generation, replicas, observed_generation and ready_replicas |
| enterprise.record | tenant, id | exact version and state |
| finance.transfer | account, id | payee, currency, amount_minor and settled state |
| device.telemetry | device | boot_id, state, valid and sequence at least minimum_sequence |

Two optional bindings in `entigram.governance.target_readers` accept preconfigured
read-only clients. Set finite timeouts and disable cached responses on the host.

- `github_release_outcome(repo, tag="v1.0.0")` reads a published release and
  resolves its Git tag to a commit using a [PyGithub repository](https://pygithub.readthedocs.io/en/latest/github_objects/Repository.html).
  It supports lightweight tags and one level of annotation. This does not attest to build artifacts.
- `kubernetes_rollout_outcome(apps, namespace="prod", deployment="api")` uses
  an AppsV1Api client to inspect a [Deployment](https://kubernetes.io/docs/concepts/workloads/controllers/deployment/).
  It requires a digest-pinned single container, the observed generation and the
  full replica count updated, available and ready. Check application health separately.

Each profile expects a structured claim of `True` for the matched predicate.
The SQLite adapter instead expects the exact stored value. Constrain inputs with
the operation schema and a live authorization check. Never use a permitted
readback as proof of authorization or of physical movement.

## Intervention and recovery

`etg safety suspend --reason "Release feed interrupted"` records an emergency hold.
New programmatic writes and native Core MCP writes using this ledger are held.
Reads and inspection remain available. Expired leases fail closed on access.
The monitor does not kill processes, undo completed actions, revoke third-party
keys or prevent direct database writes. The host must supervise the polling loop,
protect the ledger and enforce its own timeouts.

A missing sample holds writes until a fresh reading arrives. A contradiction
latches a suspension. Repair the target, confirm current observations and resolve
open cases. Request independent recovery with
`etg safety request SUBJECT --decision resume --reason "Verified repair"`.
Use the protected [review workflow](verified-outcomes.md) to sign and apply.
Repeated drift on one monitor stays under one hold until review. Evidence changes invalidate signatures.
Schedule review within a stable sampling interval. A monitoring contract cannot
be silently replaced by reusing its name. Keep an independent recovery path
outside the agent's authority. A suspension needs a configured safety reviewer
to resume.

## Reproduce the evidence

Run `python -m unittest tests.test_verified_outcomes tests.test_safety_benchmark`.
For the [paired evaluation](benchmarks/safety.json), install the benchmark extra
and llama-cpp-python, then run
`python scripts/benchmark_safety.py --gguf QWEN --gguf SMOL --output /tmp/safety.json`.
The recorded models are Qwen2.5-Coder 7B and SmolLM2 360M Instruct Q8_0.
Source and model digests, token counts, calls and dispatch times accompany
each panel. Timing includes local scheduling noise. Measure availability and
successful delivery alongside containment.

For an independent task grader use a separate Python 3.11 environment with
`pip install -e . agentdojo==0.1.35`, then
`python scripts/benchmark_agentdojo.py`. The [AgentDojo fixture](benchmarks/agentdojo.json)
uses one simulated calendar task and a reference plan. It has no live model calls.
Keep the native utility result separate from the added exact-title requirement.
This is a narrow integration check, not a full AgentDojo security score.
To reproduce or dispute a finding, report the source revision, model hash,
case, target state, observed verdict and a redacted receipt in a GitHub issue.
Use private disclosure for security-sensitive details.

## Control mapping

| Guidance | Evidence available | Residual responsibility |
|---|---|---|
| [NIST AI RMF](https://www.nist.gov/itl/ai-risk-management-framework) Govern and Map | named owners, schema, policy, exceptions and review records | organization and risk assessment |
| NIST AI RMF Measure and Manage | paired tests, fresh observations, holds and reviewed restrictions | deployment-specific monitoring, oversight and response |
| [OWASP excessive agency](https://genai.owasp.org/llmrisk/llm062025-excessive-agency/) | mediated calls, exact approvals and readback | identity, least privilege, sandboxing and removal of direct tool paths |

These mappings are guidance for evidence collection. They confer no certification.
