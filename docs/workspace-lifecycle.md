# Workspace Usage and Lifecycle

Entigram workspaces expose provider-neutral usage estimates and reversible
lifecycle controls. These commands govern the workspace integration itself;
they do not manage model-provider billing or pause a running agent process.

## Usage

```bash
etg usage
etg usage --total-tokens 50000
etg usage --json
```

`etg usage` reports two distinct measures:

- static footprint: agent policy, marked instruction blocks, MCP declarations,
  and compact/default/full hydration vectors
- observed traffic: aggregate input and output counts for short-lived Entigram
  CLI operations and MCP tool calls

The estimator is `heuristic_chars_div_4_v1`, defined as
`ceil(characters / 4)`. It is a provider-neutral comparison measure, not a bill.
When `--total-tokens` is supplied, Entigram divides the current hydration
session's observed estimate by that total.

The latest recorded `hydrate` or `boot` event starts the current Entigram
session. Events before that boundary remain visible in the all-time total.
Long-running UIs, proxies, agent launchers, and MCP server transports are
excluded. Individual MCP tool calls are included.

The local `usage_events` ledger table stores operation names, surfaces,
character counts, estimated token counts, lifecycle state, timestamps, and
small operational metadata. It never stores prompt, argument, response, stdout,
or stderr content.

## Active change check-in

```bash
etg change-status
```

Active workspaces receive a five-file change budget by default. Entigram records
the initial directory baseline at `etg init` and refreshes it only after a
successful `etg broker handoff`. At the budget, another write requires:

```bash
etg broker handoff
etg broker status
```

`etg change-status --enforce` exits nonzero when that check-in is required.
The comparison scans governed workspace paths and records only each path's size
and modification time; it does not retain application-file content. It excludes
Git metadata, `.etg`, virtual environments, dependencies, caches, and build
output. This makes modifications by editors or other agents visible even when
they did not use an Entigram command.

The limit is stored in the workspace manifest:

```yaml
lifecycle:
  state: active
  change_budget:
    max_changed_files: 15
    warn_changed_files: 5
```

## Agent lifecycle adapters and portable backstop

Entigram's lifecycle policy is provider-neutral; a host hook is an adapter, not
the governance boundary. Initialization installs every currently supported
native adapter without replacing user-owned entries:

| Agent host | Workspace configuration | Native lifecycle events |
| --- | --- | --- |
| Antigravity | `.agents/hooks.json` namespaced `entigram-session-gate` | `PreInvocation`, `PreToolUse`, `PostToolUse`, `Stop` |
| Codex | `.codex/hooks.json` Entigram command entries | `SessionStart`, `PreToolUse`, `PostToolUse`, `Stop` |
| Claude Code | `.claude/settings.json` Entigram command entries | `SessionStart`, `PreToolUse`, `PostToolUse`, `Stop` |
| Other agents | Instruction files and local Git `pre-commit` backstop | No assumed native enforcement |

The native adapters merge their Entigram-managed entries with existing project
configuration. They use their host's lifecycle events to:

1. place the canonical policy and authoritative schema content in startup
   context before the first model turn, and reload them if either changes
2. deny write-capable shell, file-edit, and MCP tools until that session has
   loaded workspace context
3. rescan directory state before every admitted write and require a broker
   handoff when the active change budget is exhausted
4. request one final handoff when an agent attempts to stop with changes since
   the last accepted check-in

Antigravity readiness is published only after initialization observations and
policy/schema context construction finish. Session records bind readiness version
1 to the canonical workspace, runtime and governance fingerprint. An interrupted
initialization remains unready evidence; it cannot be reused as a cached gate or
authorize governed writes. A later genuine invocation refreshes it. Legacy
records are refreshed without inventing an original filesystem observation.

Write admission also rejects ready records copied from another workspace or
whose policy/schema fingerprint has changed. Read-only inspection and existing
lifecycle recovery commands retain their normal access. Native clients must wait
for completed initialization before submitting business instructions; session-ID
existence alone is not readiness.

The Git guard runs `etg change-status --enforce` before a commit in a local Git
repository. It covers any agent, editor, or script that reaches the normal Git
commit path. The adapters and guard rescan workspace state at admission or
commit time; Entigram does not run a permanent background watcher. This avoids
ambient filesystem surveillance and still counts changes made outside an agent's
own tool calls. Host-level filesystem controls remain necessary for a hard
guarantee against a process that bypasses both native hooks and Git.

Active filesystem observations also honor root `.etgignore` patterns, using the
same matching rules as delivery artifact selection. This lets a workspace exclude
generated service journals without exempting its source or schedule definitions.
Prefer exact runtime-file patterns. `.etgignore` itself, declared schemas, native
hook configuration, agent instruction files and nested workspace manifest proxies
remain observed even under broad patterns. Changing an exclusion is a policy
change, not a baseline reset: it remains visible until a genuine broker handoff.
Legacy baseline entries are compared under the current exclusions to avoid false
deletion reports. Full content snapshots for pause/restore remain unchanged.

To install or inspect adapters in an existing workspace, run:

```bash
etg agent-hooks install
etg agent-hooks status
```

The shared Git hook resolves the current worktree with `git rev-parse
--show-toplevel` on every invocation, then enforces that worktree's active or
paused state. Missing Git, a missing `etg`, or an unavailable worktree root blocks
the commit. Re-running `agent-hooks install` upgrades recognized older owned
guard blocks, including paused guards, while preserving other hook text and
permissions. An unchanged portable guard is left untouched; edited or malformed
owned blocks require review. Existing pause backups remain resumable after an
upgrade and restore portable guards instead of old absolute workspace paths.
An existing non-executable hook blocks installation and pause before hook or
pause-state changes; review its permissions explicitly instead of letting Git
silently skip a claimed guard.

### Workspace-agent enforcement

Every new workspace declares the agents that may operate in it. Initialization
adds the selected `etg init --engine` agent and makes it the default launch
agent. Add another agent without replacing the default:

```yaml
agent_governance:
  active_agents:
    - codex
    - claude
```

For a supported operating agent (Codex, Claude Code, or Antigravity), its
native adapter must be installed before Entigram loads governed context or
accepts a delivery. Entigram identifies an adapter event directly; generic CLI
commands use known host markers or parent-process detection, then fall back to
the configured default. Use `hydrate --agent <agent>` when detection is not
available. The other declared agents are checked when they begin operating.

`hydrate` withholds policy, schema, and ledger content while the operating
agent's adapter is missing; `etg broker deliver` and `etg broker handoff`
refuse to create a delivery snapshot; `etg broker status` reports governance
enforcement as required rather than current.

For an unattended read-only check-in, use `etg broker status --read-only` in
each workspace being observed. This opens the existing ledger without creating
SQLite sidecars, recording CLI usage, or updating the active-change baseline.
It reports adapter readiness without treating the observer as the workspace's
operating agent. If the ledger has an uncheckpointed WAL, the command refuses
to report potentially stale data; treat that workspace's status as unknown.
This observation does not replace `etg broker handoff` and normal status for a
writable governed session.

Add and install the matching adapter with:

```bash
etg config --add-agent "Claude Code"
# or reinstall an adapter for an existing declared agent
etg agent-hooks install --engine Codex
```

The adapter file proves project configuration, not host trust. The agent host
must still allow project hooks to run. Entigram does not claim to observe that
host-specific approval state.

CI, scripts, and unsupported agents require a deliberate, auditable exception
for that agent:

```bash
etg config --add-agent ci
etg config --adapter-exception "CI release runner has no native hook protocol" \
  --approved-by "Release Engineering" --adapter-exception-agent ci
```

The exception is stored in `.etg/entigram.yaml` and recorded as immutable
ledger evidence. It permits adapter-free delivery, but its status remains
`exception`, not `enforced`. Clear the manifest exception (without erasing its
ledger history) with `etg config --clear-adapter-exception
--adapter-exception-agent ci`.

## Pause

```bash
etg pause
etg pause --reason "Temporarily working without governed context"
etg pause --max-changed-files 10
```

Pause is a workspace governance control. It:

1. backs up the exact Entigram policy and marked instruction blocks under
   `.etg/lifecycle/pause-backup.json`
2. replaces that owned context with a small paused notice
3. sets `lifecycle.state: paused` in `.etg/entigram.yaml`
4. blocks governance CLI and MCP operations with `WORKSPACE_PAUSED`
5. snapshots user-visible workspace files and starts a five-file paused-change
   budget by default
6. installs a temporary Git pre-commit guard when the workspace has a local
   `.git` directory

While paused, `hydrate` returns only a small paused envelope. It does not load
schema or delivery state. The available commands are `etg usage`,
`etg pause-status`, `etg resume`, and `etg eject`; read-only `etg config --list`
also remains available.

## Paused change budget

```bash
etg pause-status
```

Pause is an intentional escape hatch, not an unbounded governance bypass. The
default budget allows five changed files relative to the pause baseline. At the
budget, Entigram requires a check-in before another change:

```bash
etg resume
hydrate
```

Use `etg pause --max-changed-files N` only when a different bounded window is
appropriate. `etg pause-status --enforce` exits nonzero only after the budget
has been exceeded; the temporary pre-commit guard uses unified `change-status`
enforcement for the current worktree, allowing the
budgeted set of changes but preventing an oversized paused commit. Resume
restores any pre-existing local `pre-commit` hook or removes Entigram's
temporary hook.

Entigram cannot intercept a host agent's direct filesystem writes. The pause
instruction, budget status command, and Git hook make drift visible and prevent
it from being silently committed; host platforms should additionally restrict
direct write access when a stronger guarantee is required.

## Resume

```bash
etg resume
```

Resume restores the exact policy and Entigram-owned instruction blocks while
preserving user edits outside those blocks. If an owned paused block changed,
resume refuses to overwrite it.

```bash
etg resume --force
```

Forced resume first preserves conflicting content under
`.etg/lifecycle/conflicts/<timestamp>/`, then restores the owned context. Run
`hydrate` after a successful resume.

Workspace resume is distinct from `etg broker resume`, which reads a durable
checkpoint for one hibernated agent.

## Eject

Inspect the operation first:

```bash
etg eject --dry-run
```

Detach interactively:

```bash
etg eject
```

Automation must confirm explicitly:

```bash
etg eject --yes
```

Eject creates and validates `entigram-eject-<UTC timestamp>.tar.gz`, sets its
mode to `0600`, removes Entigram marker blocks from known instruction files,
removes only Entigram-managed native hook entries and its portable Git guard,
and removes `.etg`. It preserves `schema.lds`, draft schemas, ontologies,
application code, unmarked instruction content, and other agent hooks.

The archive contains the complete `.etg` directory and an eject manifest. It
may contain private signing keys and local governance evidence, so treat it as
sensitive. Eject does not uninstall the global CLI or rewrite user-owned agent
configuration. Re-enroll a workspace with `etg init`; `etg resume` does not
restore an eject archive.

## Hook launcher availability

Lifecycle hooks run before the requested tool, often in a non-login shell with
a minimal PATH. Installation records the invoking absolute, shell-quoted `etg`
launcher. Module or embedded invocations record their own Python runtime and
exact Core package location, including checkout and user-site installations.
The isolated process excludes cwd and PYTHONPATH and explicitly loads that
installation; a competing `etg` on PATH or another Core package is never selected.
Before writing fallback hooks, installation verifies that the isolated runtime
can import Core's actual handlers and CLI. A checkout relying on dependencies
only in a separate user site is rejected with guidance to install Core and its
dependencies together in a virtual environment and use its absolute launcher.
Antigravity, Codex and Claude
use the same launcher selection; admission rules and user-owned hooks are kept.

For an older workspace reporting `sh: etg: command not found`, run
`etg agent-hooks install --engine Antigravity` with the corrected Core version.
Reinstall hooks after moving or removing the CLI/Python installation. Changing
the requested tool to bash or zsh cannot repair a hook that fails before the tool
starts. Keep the gate enabled while repairing its launcher.

## Incremental model coverage

Modeling is part of implementation, including exploratory work. Startup context
warns about the starter meta-schema and absent expectations in existing as well
as newly initialized workspaces. No application behavior is inferred from a
checksum, file name, or a successful handoff.

Prepare the task with explicit file scope, add or update domain entities and
EXPECTATION blocks through the governed schema-change flow, then bind source
paths to the expectations they must preserve:

```bash
etg task prepare --id rover-stop --description-file task.txt --scope rover.py
etg task cover --file rover.py --expectation "Stop Near Wall" --reason "Preserve close-contact stopping"
# edit rover.py, update the model if discoveries change the contract
etg task cover --file rover.py --expectation "Stop Near Wall" --reason "Reviewed the updated stop behavior against its invariant"
etg broker handoff
etg broker status
```

Coverage names must resolve to authoritative expectations with validation checks;
optional `--entity` references must name application entities. Declarations bind
the prepared task, every authoritative model digest, and exact file contents.
An edit, deletion, task replacement, or model change invalidates the applicable
declaration. Both native write admission and delivery reconcile pending changes,
so repeated edits to one file cannot evade the modeling requirement. Mapped
validation checks run again at handoff; a previous pass cannot hide a new failure.

For an intentional gap or a source edit that does not affect behavior, record a
specific explanation instead of inventing coverage:

```bash
etg task exempt --file rover.py --reason "Exploratory sensor tuning; close-contact behavior remains unverified"
etg task coverage
```

Exceptions are append-only evidence associated with the recording agent, never
assertions of human approval or successful validation. They remain visible after
delivery and must be renewed after edits. Guard output is EXCEPTION for excepted
changes and UNMODELED when no expectations exist. Behavioral trust is UNVERIFIED
without a numeric score whenever coverage is absent, incomplete, or excepted.
Delivery integrity can be current while behavioral verification is unmodeled;
status reports both facts.

Documentation, test files, and model artifacts do not require behavior coverage.
Read-only discovery remains available. Opaque shell/tool writes require explicit
file scope; ordinary filesystem permissions still belong to the agent host.
Unknown shell side effects and edits made outside native hooks are reconciled
before the next admitted write and at delivery, rather than claimed to have been
prevented. CI and other adapter exceptions do not waive model coverage at delivery.
