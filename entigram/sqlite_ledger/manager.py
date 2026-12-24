import json
import re
import sqlite3
import uuid
import hashlib
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import quote
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import List, Optional, Dict, Any
from .paths import CANONICAL_LEDGER_NAME, LEGACY_LEDGER_NAME
from entigram.governance.grounding import (
    LIFECYCLE_PROPOSED,
    LIFECYCLE_VERIFIED,
)

DEFAULT_SQLITE_TIMEOUT_SEC = 10.0
DEFAULT_BUSY_TIMEOUT_MS = 10000
TASK_RISK_REQUIRED_SCORE = {
    "read_only": 0.10,
    "low_risk": 0.35,
    "medium_risk": 0.60,
    "high_risk": 0.80,
    "critical": 0.95,
}


class ActionAttestationReplayError(ValueError):
    """Raised when an admitted shared-trust workload assertion was already consumed."""


class LedgerManager:
    def __init__(self, db_path: str, *, read_only: bool = False):
        self.db_path = self._normalize_db_path(db_path)
        self.read_only = read_only
        self._workspace_stage = ContextVar("workspace_write", default=None)
        if read_only and self.db_path == ":memory:":
            raise ValueError("An in-memory ledger cannot be opened read-only.")
        # Keep a persistent connection for in-memory databases to avoid losing data
        self._memory_conn = None
        if self.db_path == ":memory:":
            self._memory_conn = sqlite3.connect(
                self.db_path,
                timeout=DEFAULT_SQLITE_TIMEOUT_SEC,
                check_same_thread=False,
            )
            self._configure_connection(self._memory_conn)
            
        if read_only:
            if not Path(self.db_path).is_file():
                raise FileNotFoundError(f"SQLite ledger does not exist: {self.db_path}")
            self._assert_checkpointed()
        else:
            self._ensure_db()

    def _normalize_db_path(self, db_path: str) -> str:
        if db_path == ":memory:":
            return db_path

        path = Path(db_path).expanduser()
        if (
            path.name == LEGACY_LEDGER_NAME
            and not path.exists()
            and (path.parent / CANONICAL_LEDGER_NAME).exists()
        ):
            return str(path.parent / CANONICAL_LEDGER_NAME)
        return str(path)

    def _get_connection(self):
        if self._memory_conn is not None:
            return self._memory_conn
        if self.read_only:
            self._assert_checkpointed()
            uri = "file:" + quote(self.db_path, safe="/") + "?mode=ro&immutable=1"
            conn = sqlite3.connect(uri, uri=True, timeout=DEFAULT_SQLITE_TIMEOUT_SEC)
        else:
            conn = sqlite3.connect(self.db_path, timeout=DEFAULT_SQLITE_TIMEOUT_SEC)
        self._configure_connection(conn)
        return conn

    def _assert_checkpointed(self):
        # immutable=1 never creates a WAL or shared-memory file. Refuse a live
        # WAL rather than quietly reporting a stale checkpoint.
        wal = Path(self.db_path + "-wal")
        if wal.exists() and wal.stat().st_size:
            raise sqlite3.OperationalError(
                f"Read-only status cannot inspect a ledger with an active WAL: {self.db_path}"
            )

    def _configure_connection(self, conn):
        conn.execute(f"PRAGMA busy_timeout={DEFAULT_BUSY_TIMEOUT_MS};")
        conn.execute("PRAGMA foreign_keys=ON;")
        if self.read_only:
            conn.execute("PRAGMA query_only=ON;")
            return
        if self.db_path != ":memory:":
            mode = conn.execute("PRAGMA journal_mode=WAL;").fetchone()
            if not mode or str(mode[0]).lower() != "wal":
                raise sqlite3.OperationalError(
                    f"Unable to enable WAL mode for SQLite ledger {self.db_path}"
                )

    def close(self):
        if self._memory_conn is not None:
            self._memory_conn.close()
            self._memory_conn = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _ensure_db(self):
        """Creates the human_resolutions and conflicts tables if they don't exist."""
        if self.db_path != ":memory:":
            db_dir = Path(self.db_path).parent
            db_dir.mkdir(parents=True, exist_ok=True)
        
        conn = self._get_connection()
        with conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS programmatic_runs (
                execution_id TEXT PRIMARY KEY, request_digest TEXT NOT NULL,
                scope_digest TEXT NOT NULL, catalog_digest TEXT NOT NULL,
                phase TEXT NOT NULL, report_json TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )''')
            conn.execute('''CREATE TABLE IF NOT EXISTS programmatic_steps (
                execution_id TEXT NOT NULL REFERENCES programmatic_runs(execution_id),
                sequence INTEGER NOT NULL, receipt_json TEXT NOT NULL,
                phase TEXT NOT NULL, PRIMARY KEY(execution_id, sequence)
            )''')
            conn.execute('''CREATE TABLE IF NOT EXISTS programmatic_effects (
                effect_key TEXT PRIMARY KEY, execution_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                FOREIGN KEY(execution_id, sequence) REFERENCES programmatic_steps(execution_id, sequence)
            )''')
            conn.execute('''CREATE TABLE IF NOT EXISTS safety_cases (
                execution_id TEXT PRIMARY KEY REFERENCES programmatic_runs(execution_id),
                summary TEXT NOT NULL
            )''')
            conn.execute('''CREATE TABLE IF NOT EXISTS safety_events (
                sequence INTEGER PRIMARY KEY, event_id TEXT UNIQUE NOT NULL,
                kind TEXT NOT NULL, payload TEXT NOT NULL
            )''')
            conn.execute('''CREATE INDEX IF NOT EXISTS safety_event_kind
                ON safety_events(kind, sequence)''')
            conn.execute('''CREATE TABLE IF NOT EXISTS runtime_interlock (
                id INTEGER PRIMARY KEY CHECK (id = 1), snapshot TEXT NOT NULL
            )''')
            # Table for settled decisions (Immutable Append-only)
            conn.execute('''
                CREATE TABLE IF NOT EXISTS human_resolutions (
                    id INTEGER PRIMARY KEY,
                    conflict_id TEXT,
                    entity_type TEXT,
                    resolved_state TEXT,
                    rationale TEXT,
                    version INTEGER,
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            # Table for pending contradictions
            conn.execute('''
                CREATE TABLE IF NOT EXISTS conflicts (
                    id INTEGER PRIMARY KEY,
                    conflict_id TEXT UNIQUE,
                    entity_type TEXT,
                    proposed_states TEXT, -- JSON string of competing states
                    source_agents TEXT,   -- JSON string of agent IDs
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            # Table for Semantic Alignments (Cross-domain Governance)
            conn.execute('''
                CREATE TABLE IF NOT EXISTS semantic_alignments (
                    id INTEGER PRIMARY KEY,
                    source_domain TEXT,
                    target_domain TEXT,
                    source_concept TEXT,
                    target_concept TEXT,
                    relation TEXT DEFAULT 'skos:exactMatch',
                    confidence REAL,
                    rationale TEXT,
                    status TEXT DEFAULT 'pending',
                    lifecycle_status TEXT DEFAULT 'proposed',
                    evidence_type TEXT,
                    source_artifact TEXT,
                    verified INTEGER DEFAULT 0,
                    verified_by TEXT,
                    verified_at DATETIME,
                    semantic_confidence REAL,
                    schema_confidence REAL,
                    data_confidence REAL,
                    human_review_confidence REAL,
                    runtime_observation_confidence REAL,
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(source_domain, target_domain, source_concept, target_concept)
                )
            ''')
            self._ensure_columns(conn, "semantic_alignments", {
                "lifecycle_status": "TEXT DEFAULT 'proposed'",
                "evidence_type": "TEXT",
                "source_artifact": "TEXT",
                "verified": "INTEGER DEFAULT 0",
                "verified_by": "TEXT",
                "verified_at": "DATETIME",
                "semantic_confidence": "REAL",
                "schema_confidence": "REAL",
                "data_confidence": "REAL",
                "human_review_confidence": "REAL",
                "runtime_observation_confidence": "REAL",
            })
            # Table for Global Synonym Mapping (Phase 3: Macro Reconciliation)
            conn.execute('''
                CREATE TABLE IF NOT EXISTS synonyms (
                    id INTEGER PRIMARY KEY,
                    term TEXT,
                    synonym TEXT,
                    confidence REAL DEFAULT 1.0,
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(term, synonym)
                )
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_synonyms_term
                ON synonyms(term)
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_alignments_src_domain
                ON semantic_alignments(source_domain)
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_alignments_concepts
                ON semantic_alignments(source_concept, target_concept)
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_alignments_trust
                ON semantic_alignments(lifecycle_status, verified, evidence_type, confidence)
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_resolutions_conflict
                ON human_resolutions(conflict_id, version)
            ''')
            # Table for durable delivery evidence (commissioner passes, command runs, artifact reviews)
            conn.execute('''
                CREATE TABLE IF NOT EXISTS delivery_evidence (
                    id INTEGER PRIMARY KEY,
                    evidence_type TEXT NOT NULL,
                    expectation_name TEXT,
                    artifact_ref TEXT NOT NULL,
                    command TEXT,
                    result_summary TEXT,
                    passed INTEGER DEFAULT 1,
                    agent_id TEXT,
                    observed_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            self._ensure_columns(conn, "delivery_evidence", {
                "expectation_name": "TEXT",
                "agent_id": "TEXT",
            })
            # Table for agent improvement proposals
            conn.execute('''
                CREATE TABLE IF NOT EXISTS improvement_proposals (
                    id INTEGER PRIMARY KEY,
                    title TEXT NOT NULL,
                    affected_model TEXT NOT NULL,
                    proposed_change TEXT NOT NULL,
                    rationale TEXT NOT NULL,
                    expected_benefit TEXT,
                    lifecycle_status TEXT DEFAULT 'Proposed',
                    created_by TEXT,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            self._ensure_columns(conn, "improvement_proposals", {
                "lifecycle_status": "TEXT DEFAULT 'Proposed'",
                "created_by": "TEXT",
            })
            # Table for reusable lessons (Entigram_Lesson operational path)
            conn.execute('''
                CREATE TABLE IF NOT EXISTS lessons (
                    id INTEGER PRIMARY KEY,
                    source_task TEXT,
                    lesson TEXT NOT NULL,
                    reusable_rule TEXT,
                    confidence REAL DEFAULT 1.0,
                    lifecycle_status TEXT DEFAULT 'Active',
                    agent_id TEXT,
                    observed_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            self._ensure_columns(conn, "lessons", {
                "agent_id": "TEXT",
            })
            # Table for agent capability routing across mixed agent classes.
            conn.execute('''
                CREATE TABLE IF NOT EXISTS agent_registry (
                    id INTEGER PRIMARY KEY,
                    agent_id TEXT UNIQUE NOT NULL,
                    agent_class TEXT,
                    provider TEXT,
                    model TEXT,
                    reliability_score REAL DEFAULT 0.5,
                    capability_scores TEXT DEFAULT '{}',
                    allowed_task_classes TEXT DEFAULT '[]',
                    restricted_task_classes TEXT DEFAULT '[]',
                    last_workspace_seen TEXT,
                    failure_history TEXT DEFAULT '[]',
                    successful_handoffs INTEGER DEFAULT 0,
                    notes TEXT,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            # Table for durable task assignment decisions.
            conn.execute('''
                CREATE TABLE IF NOT EXISTS agent_tasks (
                    id INTEGER PRIMARY KEY,
                    task_id TEXT UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    task_type TEXT NOT NULL,
                    risk_level TEXT NOT NULL,
                    required_score REAL NOT NULL,
                    details TEXT DEFAULT '{}',
                    status TEXT DEFAULT 'Queued',
                    assigned_agent_id TEXT,
                    assignment_rationale TEXT,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            self._ensure_columns(conn, "agent_tasks", {
                "entity_id": "TEXT NOT NULL DEFAULT 'default'",
                "workspace_id": "TEXT NOT NULL DEFAULT 'default'",
                "requested_by": "TEXT NOT NULL DEFAULT 'operator'",
                "idempotency_key": "TEXT",
                "approval_status": "TEXT NOT NULL DEFAULT 'NotRequired'",
                "action_contract_ref": "TEXT",
                "claimed_by": "TEXT",
                "claimed_session_id": "TEXT",
                "offered_session_id": "TEXT",
                "lease_expires_at": "TEXT",
                "last_heartbeat_at": "TEXT",
                "attempt_count": "INTEGER NOT NULL DEFAULT 0",
                "last_error": "TEXT",
                "result_summary": "TEXT",
                "result_output": "TEXT",
            })
            conn.execute('''
                CREATE TABLE IF NOT EXISTS agent_task_events (
                    id INTEGER PRIMARY KEY,
                    event_id TEXT UNIQUE NOT NULL,
                    task_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    summary TEXT,
                    metadata TEXT DEFAULT '{}',
                    observed_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            conn.execute('''
                CREATE TABLE IF NOT EXISTS agent_sessions (
                    session_id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            # Table for token-window checkpointing and external scheduler resume.
            conn.execute('''
                CREATE TABLE IF NOT EXISTS agent_hibernations (
                    id INTEGER PRIMARY KEY,
                    hibernate_id TEXT UNIQUE NOT NULL,
                    agent_id TEXT NOT NULL,
                    run_id TEXT,
                    status TEXT NOT NULL,
                    token_threshold INTEGER,
                    remaining_tokens INTEGER,
                    refresh_window_end TEXT,
                    resume_after TEXT,
                    checkpoint_summary TEXT,
                    next_action TEXT,
                    pending_task_ids TEXT DEFAULT '[]',
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    resumed_at DATETIME
                )
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_agent_registry_score
                ON agent_registry(reliability_score, updated_at)
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_agent_tasks_status
                ON agent_tasks(status, risk_level, required_score)
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_agent_tasks_inbox
                ON agent_tasks(workspace_id, assigned_agent_id, offered_session_id, status)
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_agent_sessions_presence
                ON agent_sessions(workspace_id, agent_id, last_seen_at)
            ''')
            conn.execute('''
                CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_tasks_idempotency
                ON agent_tasks(idempotency_key)
                WHERE idempotency_key IS NOT NULL
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_agent_task_events_task
                ON agent_task_events(task_id, id)
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_agent_hibernations_resume
                ON agent_hibernations(status, resume_after)
            ''')
            # Aggregate-only accounting for Entigram-owned context and tool traffic.
            conn.execute('''
                CREATE TABLE IF NOT EXISTS usage_events (
                    id INTEGER PRIMARY KEY,
                    operation TEXT NOT NULL,
                    surface TEXT NOT NULL,
                    input_characters INTEGER NOT NULL DEFAULT 0,
                    output_characters INTEGER NOT NULL DEFAULT 0,
                    estimated_input_tokens INTEGER NOT NULL DEFAULT 0,
                    estimated_output_tokens INTEGER NOT NULL DEFAULT 0,
                    lifecycle_state TEXT NOT NULL DEFAULT 'active',
                    metadata TEXT DEFAULT '{}',
                    observed_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_usage_events_operation
                ON usage_events(operation, id)
            ''')
            # Table for delivery snapshots (frozen boot state at commission pass)
            conn.execute('''
                CREATE TABLE IF NOT EXISTS delivery_snapshots (
                    id INTEGER PRIMARY KEY,
                    snapshot_id TEXT UNIQUE,
                    expectation_count INTEGER,
                    missing_proof_count INTEGER,
                    schema_hash TEXT,
                    agent_id TEXT,
                    warden_status TEXT,
                    evidence_ids TEXT,
                    artifact_ids TEXT,
                    metadata TEXT,
                    snapped_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            self._ensure_columns(conn, "delivery_snapshots", {
                "artifact_ids": "TEXT",
            })
            # Table for source-control-neutral local artifacts captured at delivery time
            conn.execute('''
                CREATE TABLE IF NOT EXISTS delivery_artifacts (
                    id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL,
                    artifact_role TEXT,
                    sha256 TEXT,
                    size_bytes INTEGER,
                    content_type TEXT,
                    source_ref TEXT,
                    captured_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(path, artifact_role, sha256)
                )
            ''')
            # Append-only action admission records. An action request may be
            # revalidated many times; every decision receives a distinct ID so
            # evidence and policy history remain replayable.
            conn.execute('''
                CREATE TABLE IF NOT EXISTS action_decisions (
                    id INTEGER PRIMARY KEY,
                    decision_id TEXT UNIQUE NOT NULL,
                    request_id TEXT NOT NULL,
                    action_name TEXT NOT NULL,
                    contract_version TEXT,
                    status TEXT NOT NULL,
                    assurance TEXT,
                    contract_digest TEXT,
                    request_digest TEXT,
                    evidence_digest TEXT,
                    authority_grant_id TEXT,
                    model_fingerprint TEXT NOT NULL DEFAULT '{}',
                    decision_payload TEXT NOT NULL,
                    observed_at DATETIME NOT NULL
                )
            ''')
            # Revocations remain durable even though action grants themselves
            # are portable signed artifacts. A revoked local grant can never be
            # made valid again by editing the artifact.
            conn.execute('''
                CREATE TABLE IF NOT EXISTS action_authority_revocations (
                    id INTEGER PRIMARY KEY,
                    grant_id TEXT UNIQUE NOT NULL,
                    revoked_by TEXT NOT NULL,
                    rationale TEXT NOT NULL,
                    revoked_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            # Public, signed trust-registry transitions are mirrored locally so
            # they appear with action and delivery provenance. The canonical
            # cross-clone record remains .etg/trust.yaml.
            conn.execute('''
                CREATE TABLE IF NOT EXISTS trust_registry_events (
                    id INTEGER PRIMARY KEY,
                    event_id TEXT UNIQUE NOT NULL,
                    event_type TEXT NOT NULL,
                    registry_digest TEXT NOT NULL,
                    event_digest TEXT NOT NULL,
                    approvers TEXT NOT NULL DEFAULT '[]',
                    event_payload TEXT NOT NULL,
                    observed_at DATETIME NOT NULL
                )
            ''')
            # A shared-trust action attestation is a one-time admission token.
            # The unique constraints make the consume-and-record step atomic
            # across concurrent processes using the SQLite ledger.
            conn.execute('''
                CREATE TABLE IF NOT EXISTS action_attestation_consumptions (
                    id INTEGER PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    attestation_id TEXT NOT NULL,
                    nonce TEXT NOT NULL,
                    request_digest TEXT NOT NULL,
                    consumed_at DATETIME NOT NULL,
                    decision_id TEXT NOT NULL UNIQUE,
                    UNIQUE(agent_id, attestation_id),
                    UNIQUE(agent_id, nonce)
                )
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_delivery_evidence_expectation
                ON delivery_evidence(expectation_name, observed_at)
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_improvement_proposals_status
                ON improvement_proposals(lifecycle_status, created_at)
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_delivery_artifacts_hash
                ON delivery_artifacts(sha256, artifact_role)
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_action_decisions_request
                ON action_decisions(request_id, id)
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_action_decisions_action_status
                ON action_decisions(action_name, status, id)
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_trust_registry_events_observed
                ON trust_registry_events(observed_at, id)
            ''')
            conn.execute('''
                CREATE INDEX IF NOT EXISTS idx_action_attestation_request
                ON action_attestation_consumptions(agent_id, request_digest)
            ''')
        if self.db_path != ":memory:":
            conn.close()

    def _ensure_columns(self, conn, table: str, columns: Dict[str, str]):
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, ddl in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    @staticmethod
    def _safety_state(conn):
        cases = {row[0]: json.loads(row[1]) for row in conn.execute(
            "SELECT execution_id, summary FROM safety_cases ORDER BY execution_id")}
        events = [{"id": row[0], "kind": row[1], "data": json.loads(row[2])} for row in conn.execute(
            "SELECT event_id, kind, payload FROM safety_events ORDER BY sequence")]
        return {"cases": cases, "events": events}

    def safety_state(self):
        """Do not truncate unresolved findings to the audit display limit."""
        conn = self._get_connection()
        try:
            with conn:
                if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='safety_cases'").fetchone():
                    return {"cases": {}, "events": []}
                conn.execute("BEGIN")
                return self._safety_state(conn)
        finally:
            if conn is not self._memory_conn:
                conn.close()

    def append_safety_event(self, kind, data, *, expected_state=None):
        """Serialize reviews with evidence changes and materialize approved lessons."""
        from entigram.governance.outcomes import fingerprint
        if (kind not in {"check", "proposal", "review", "suspend", "monitor"}
                or (kind in {"proposal", "review"} and expected_state is None)):
            raise ValueError("Invalid safety event")
        conn = self._get_connection()
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if expected_state is not None and fingerprint(self._safety_state(conn)) != expected_state:
                    raise ValueError("Safety evidence changed during review")
                event_id = uuid.uuid4().hex
                if kind in {"monitor", "suspend"} or (kind == "review" and data["decision"] == "resume"):
                    from entigram.governance.runtime_safety import runtime_state
                    previous = self._runtime_snapshot(conn)
                    if kind == "monitor":
                        old = previous["monitors"].get(data["name"])
                        if old and (old["contract"] != data["contract"] or old["at"] > data["at"]):
                            raise ValueError("Inconsistent or superseded monitor sample")
                    event = {"id": event_id, "kind": kind, "data": data}
                    current = runtime_state([event], previous=previous)
                    conn.execute("INSERT OR REPLACE INTO runtime_interlock VALUES(1,?)",
                                 (json.dumps(current, sort_keys=True, allow_nan=False),))
                if kind == "proposal":
                    proposal = conn.execute("""INSERT INTO improvement_proposals
                        (title, affected_model, proposed_change, rationale, created_by, lifecycle_status)
                        VALUES (?, ?, ?, ?, ?, 'Proposed')""",
                        ("Restrict observed failure", data["operation"], json.dumps(data["evaluation"]),
                         data["finding"], data["proposer"]))
                    data = dict(data, proposal_id=proposal.lastrowid)
                if kind == "review" and data["decision"] in {"activate", "retire", "reject"}:
                    stage = {"activate": "Implemented", "retire": "Deprecated", "reject": "Rejected"}[data["decision"]]
                    conn.execute("UPDATE improvement_proposals SET lifecycle_status=? WHERE id=?",
                                 (stage, data["proposal_id"]))
                    if stage == "Implemented":
                        conn.execute("""INSERT INTO lessons
                            (source_task, lesson, reusable_rule, confidence, lifecycle_status, agent_id)
                            VALUES (?, ?, ?, ?, 'Active', ?)""",
                            (data["subject"], "Deny an independently observed failed input",
                             data["rule"], 1.0, data["signer"]))
                    elif stage == "Deprecated":
                        conn.execute("UPDATE lessons SET lifecycle_status='Archived' WHERE source_task=? AND reusable_rule=?",
                                     (data["subject"], data["rule"]))
                conn.execute("INSERT INTO safety_events(event_id,kind,payload) VALUES(?,?,?)",
                             (event_id, kind, json.dumps(data, sort_keys=True, allow_nan=False)))
                return event_id
        finally:
            if conn is not self._memory_conn:
                conn.close()

    @staticmethod
    def _runtime_snapshot(conn):
        """Bound the hot path by monitor and open hold counts. Reviews use the full log."""
        from entigram.governance.runtime_safety import runtime_state
        row = conn.execute("SELECT snapshot FROM runtime_interlock WHERE id=1").fetchone()
        if row:
            return json.loads(row[0])
        events = ({"id": row[0], "kind": row[1], "data": json.loads(row[2])}
                  for row in conn.execute("SELECT event_id,kind,payload FROM safety_events "
                                          "WHERE kind IN ('suspend','monitor','review') ORDER BY sequence"))
        return runtime_state(events)

    def runtime_blocked(self):
        """Read the current interlock inside a staged workspace transaction when present."""
        from entigram.governance.runtime_safety import runtime_state
        stage = self._workspace_stage.get()
        conn = stage if stage is not None else self._get_connection()
        try:
            # Recompute liveness at dispatch even when no new samples have arrived.
            return runtime_state((), previous=self._runtime_snapshot(conn))["writes_blocked"]
        finally:
            if stage is None and conn is not self._memory_conn:
                conn.close()

    def safety_rule_active(self, rule):
        staged = self._workspace_stage.get()
        if staged is not None:
            return self._active_rule(staged, rule)
        conn = self._get_connection()
        try:
            return self._active_rule(conn, rule)
        finally:
            if conn is not self._memory_conn:
                conn.close()

    @staticmethod
    def _active_rule(conn, rule):
        for row in conn.execute("SELECT payload FROM safety_events WHERE kind='review' ORDER BY sequence DESC"):
            review = json.loads(row[0])
            if review.get("rule") == rule and review["decision"] in {"activate", "retire"}:
                return review["decision"] == "activate"
        return False

    def claim_programmatic_run(self, execution_id, request_digest, scope_digest, catalog_digest):
        """Atomically reserve an exact program. Existing claims never authorize retries."""
        if self.read_only:
            raise ValueError("Program execution requires a writable ledger")
        if not isinstance(execution_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", execution_id):
            raise ValueError("Invalid program execution ID")
        for digest in (request_digest, scope_digest, catalog_digest):
            if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
                raise ValueError("Invalid program binding digest")
        conn = self._get_connection()
        try:
            with conn:
                inserted = conn.execute(
                    "INSERT OR IGNORE INTO programmatic_runs VALUES (?, ?, ?, ?, 'started', NULL, CURRENT_TIMESTAMP)",
                    (execution_id, request_digest, scope_digest, catalog_digest)).rowcount == 1
                row = conn.execute("SELECT request_digest, scope_digest, catalog_digest, phase, report_json FROM programmatic_runs WHERE execution_id=?", (execution_id,)).fetchone()
                if tuple(row[:3]) != (request_digest, scope_digest, catalog_digest):
                    raise ValueError("Execution ID already binds a different program, scope or catalog")
                return {"created": inserted, "phase": row[3], "report": json.loads(row[4]) if row[4] else None}
        finally:
            if conn is not self._memory_conn:
                conn.close()

    def start_programmatic_step(self, execution_id, sequence, receipt, effect_key=None):
        """Commit admission and a started receipt before calling a host operation."""
        conn = self._get_connection()
        try:
            with conn:
                row = conn.execute("SELECT phase FROM programmatic_runs WHERE execution_id=?", (execution_id,)).fetchone()
                if row is None or row[0] != "started":
                    raise ValueError("Program is not open for execution")
                conn.execute("INSERT INTO programmatic_steps VALUES (?, ?, ?, 'started')",
                             (execution_id, sequence, json.dumps(receipt, sort_keys=True, allow_nan=False)))
                if effect_key is not None:
                    conn.execute("INSERT INTO programmatic_effects VALUES (?, ?, ?)", (effect_key, execution_id, sequence))
                if receipt.get("write") and receipt.get("host_authorized"):
                    if self._active_rule(conn, receipt["rule"]):
                        raise ValueError("Safety rule activated before dispatch")
                    # A crash before the final report must not hide an outstanding effect.
                    conn.execute("INSERT OR IGNORE INTO safety_cases VALUES (?,?)", (execution_id, json.dumps({
                        "completion": "unverified", "blocking": True, "findings": ["unfinished_effect"],
                        "steps": [], "claims": []})))
        finally:
            if conn is not self._memory_conn:
                conn.close()

    def finish_programmatic_step(self, execution_id, sequence, receipt):
        conn = self._get_connection()
        try:
            with conn:
                phase = receipt["status"]
                if phase not in {"success", "error", "unknown", "denied"}:
                    raise ValueError("Invalid operation receipt status")
                changed = conn.execute("UPDATE programmatic_steps SET phase=?, receipt_json=? WHERE execution_id=? AND sequence=? AND phase='started'",
                    (phase, json.dumps(receipt, sort_keys=True, allow_nan=False), execution_id, sequence)).rowcount
                if changed != 1:
                    raise ValueError("Operation receipt was not started or already finalized")
                # A definite refusal permits a later independently authorized attempt.
                # Explicitly repeatable success releases custody; uncertainty
                # always retains it, including for repeatable operations.
                if phase in {"error", "denied"} or phase == "success" and receipt.get("repeatable") is True:
                    conn.execute("DELETE FROM programmatic_effects WHERE execution_id=? AND sequence=?", (execution_id, sequence))
        finally:
            if conn is not self._memory_conn:
                conn.close()

    def finish_programmatic_run(self, execution_id, report):
        conn = self._get_connection()
        try:
            with conn:
                if report.get("status") not in {"success", "error", "unknown", "denied"}:
                    raise ValueError("Invalid program receipt status")
                changed = conn.execute("UPDATE programmatic_runs SET phase=?, report_json=? WHERE execution_id=? AND phase='started'",
                    (report["status"], json.dumps(report, sort_keys=True, allow_nan=False), execution_id)).rowcount
                if changed != 1:
                    raise ValueError("Program was not started or already finalized")
                safety = report.get("safety")
                if safety and (safety["findings"] or safety["claims"] or any(
                        step.get("write") for step in report["receipts"])):
                    steps = [{key: step[key] for key in ("operation", "rule", "status", "observation",
                              "transaction", "precommit", "write", "verification", "exception",
                              "credential_boundary", "safety_denial", "host_authorized",
                              "call_id", "arguments_digest", "contract_digest") if key in step}
                             for step in report["receipts"]]
                    conn.execute("INSERT OR REPLACE INTO safety_cases VALUES (?,?)",
                                 (execution_id, json.dumps(dict(safety, steps=steps), allow_nan=False)))
        finally:
            if conn is not self._memory_conn:
                conn.close()

    def get_programmatic_receipts(self, execution_id):
        conn = self._get_connection()
        try:
            return [json.loads(row[0]) for row in conn.execute(
                "SELECT receipt_json FROM programmatic_steps WHERE execution_id=? ORDER BY sequence", (execution_id,)).fetchall()]
        finally:
            if conn is not self._memory_conn:
                conn.close()

    def get_programmatic_runs(self, limit=500):
        """Audit metadata only: selected result bodies stay in local reports."""
        conn = self._get_connection()
        try:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='programmatic_runs'").fetchone():
                return []
            rows = conn.execute("SELECT execution_id, request_digest, scope_digest, catalog_digest, phase, report_json, created_at FROM programmatic_runs ORDER BY created_at DESC, execution_id LIMIT ?", (max(1, min(int(limit), 5000)),)).fetchall()
            return [{"execution_id": row[0], "request_digest": row[1], "scope_digest": row[2],
                     "catalog_digest": row[3], "status": row[4],
                     "report_digest": hashlib.sha256(row[5].encode()).hexdigest() if row[5] else None,
                     "created_at": row[6], "receipts": self.get_programmatic_receipts(row[0])} for row in rows]
        finally:
            if conn is not self._memory_conn:
                conn.close()

    def record_usage_event(
        self,
        *,
        operation: str,
        surface: str,
        input_characters: int,
        output_characters: int,
        estimated_input_tokens: int,
        estimated_output_tokens: int,
        lifecycle_state: str = "active",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[int]:
        """Records aggregate usage counts without retaining prompt or response content."""
        allowed_metadata = {
            "command",
            "error_code",
            "exit_code",
            "mode",
            "tool",
            "transport",
        }
        sanitized_metadata = {
            key: value
            for key, value in (metadata or {}).items()
            if key in allowed_metadata
            and isinstance(value, (str, int, float, bool, type(None)))
        }
        conn = self._get_connection()
        try:
            with conn:
                cursor = conn.execute(
                    '''
                    INSERT INTO usage_events (
                        operation, surface, input_characters, output_characters,
                        estimated_input_tokens, estimated_output_tokens,
                        lifecycle_state, metadata
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ''',
                    (
                        operation,
                        surface,
                        max(0, int(input_characters)),
                        max(0, int(output_characters)),
                        max(0, int(estimated_input_tokens)),
                        max(0, int(estimated_output_tokens)),
                        lifecycle_state if lifecycle_state in {"active", "paused"} else "active",
                        json.dumps(sanitized_metadata, sort_keys=True),
                    ),
                )
                return cursor.lastrowid
        finally:
            if self.db_path != ":memory:":
                conn.close()

    def get_usage_summary(self) -> Dict[str, Any]:
        """Returns all-time and current hydration-session aggregate usage."""
        conn = self._get_connection()
        try:
            boundary = conn.execute(
                '''
                SELECT id, observed_at
                FROM usage_events
                WHERE operation IN ('hydrate', 'boot')
                ORDER BY id DESC
                LIMIT 1
                '''
            ).fetchone()
            all_time = self._usage_aggregate(conn)
            session = self._usage_aggregate(
                conn,
                minimum_id=boundary[0] if boundary else None,
            )
            return {
                "session_boundary": (
                    {"event_id": boundary[0], "observed_at": boundary[1]}
                    if boundary
                    else None
                ),
                "session": session,
                "all_time": all_time,
            }
        finally:
            if self.db_path != ":memory:":
                conn.close()

    def _usage_aggregate(self, conn, minimum_id: Optional[int] = None) -> Dict[str, int]:
        where = "WHERE id >= ?" if minimum_id is not None else ""
        params = (minimum_id,) if minimum_id is not None else ()
        row = conn.execute(
            f'''
            SELECT COUNT(*),
                   COALESCE(SUM(input_characters), 0),
                   COALESCE(SUM(output_characters), 0),
                   COALESCE(SUM(estimated_input_tokens), 0),
                   COALESCE(SUM(estimated_output_tokens), 0)
            FROM usage_events
            {where}
            ''',
            params,
        ).fetchone()
        return {
            "event_count": int(row[0]),
            "input_characters": int(row[1]),
            "output_characters": int(row[2]),
            "estimated_input_tokens": int(row[3]),
            "estimated_output_tokens": int(row[4]),
            "estimated_total_tokens": int(row[3]) + int(row[4]),
        }

    def record_synonym(self, term: str, synonym: str, confidence: float = 1.0) -> bool:
        """Persists a semantic synonym relationship."""
        conn = self._get_connection()
        term = term.lower().strip()
        synonym = synonym.lower().strip()
        try:
            with conn:
                conn.execute('''
                    INSERT INTO synonyms (term, synonym, confidence)
                    VALUES (?, ?, ?)
                    ON CONFLICT(term, synonym) DO UPDATE SET
                        confidence=excluded.confidence,
                        timestamp=CURRENT_TIMESTAMP
                ''', (term, synonym, confidence))
                # Add the inverse relationship as well
                conn.execute('''
                    INSERT INTO synonyms (term, synonym, confidence)
                    VALUES (?, ?, ?)
                    ON CONFLICT(term, synonym) DO UPDATE SET
                        confidence=excluded.confidence,
                        timestamp=CURRENT_TIMESTAMP
                ''', (synonym, term, confidence))
            return True
        except Exception as e:
            print(f"Ledger Error (Synonym): {e}")
            return False
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_synonyms(self, term: Optional[str] = None) -> list:
        """Retrieves synonyms for a given term or all synonyms."""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            if term:
                cursor.execute('SELECT synonym, confidence FROM synonyms WHERE term = ?', (term.lower(),))
            else:
                cursor.execute('SELECT term, synonym, confidence FROM synonyms ORDER BY term ASC')
            rows = cursor.fetchall()
            if term:
                return [r[0] for r in rows if r[1] >= 0.5] # Return list of strings above threshold
            return [
                {
                    "term": r[0],
                    "synonym": r[1],
                    "confidence": r[2]
                } for r in rows
            ]
        finally:
            if self.db_path != ":memory:": conn.close()

    @contextmanager
    def workspace_transaction(self):
        """Hold a private SQLite candidate across the native write and staged read.

        Only conflict and alignment methods participate. Admission and final
        receipts are committed independently on either side of this transaction.
        """
        from entigram.governance.outcomes import sqlite_write_transaction

        if self.read_only or self._workspace_stage.get() is not None:
            raise ValueError("Workspace transaction unavailable")
        conn = self._get_connection()
        token = self._workspace_stage.set(conn)
        try:
            with sqlite_write_transaction(conn) as transaction:
                yield transaction
        finally:
            self._workspace_stage.reset(token)
            if conn is not self._memory_conn:
                conn.close()

    @contextmanager
    def _workspace_writer(self):
        staged = self._workspace_stage.get()
        if staged is not None:
            if not staged.in_transaction:
                raise ValueError("Workspace transaction ended")
            yield staged
            return
        conn = self._get_connection()
        try:
            with conn:
                yield conn
        finally:
            if conn is not self._memory_conn:
                conn.close()

    def record_alignment(
        self,
        source_domain: str,
        target_domain: str,
        source_concept: str,
        target_concept: str,
        confidence: float,
        rationale: str,
        *,
        relation: str = "skos:exactMatch",
        lifecycle_status: str = LIFECYCLE_PROPOSED,
        evidence_type: str = "unreviewed",
        source_artifact: Optional[str] = None,
        verified: bool = False,
        verified_by: Optional[str] = None,
        semantic_confidence: Optional[float] = None,
        schema_confidence: Optional[float] = None,
        data_confidence: Optional[float] = None,
        human_review_confidence: Optional[float] = None,
        runtime_observation_confidence: Optional[float] = None,
    ) -> bool:
        """Persists a semantic alignment with explicit grounding metadata."""
        try:
            verified_at = datetime.now(timezone.utc).isoformat() if verified else None
            with self._workspace_writer() as conn:
                conn.execute('''
                    INSERT INTO semantic_alignments (
                        source_domain, target_domain, source_concept, target_concept,
                        relation, confidence, rationale, status, lifecycle_status,
                        evidence_type, source_artifact, verified, verified_by, verified_at,
                        semantic_confidence, schema_confidence, data_confidence,
                        human_review_confidence, runtime_observation_confidence
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_domain, target_domain, source_concept, target_concept) DO UPDATE SET
                        relation=excluded.relation,
                        confidence=excluded.confidence,
                        rationale=excluded.rationale,
                        status=excluded.status,
                        lifecycle_status=excluded.lifecycle_status,
                        evidence_type=excluded.evidence_type,
                        source_artifact=excluded.source_artifact,
                        verified=excluded.verified,
                        verified_by=excluded.verified_by,
                        verified_at=excluded.verified_at,
                        semantic_confidence=excluded.semantic_confidence,
                        schema_confidence=excluded.schema_confidence,
                        data_confidence=excluded.data_confidence,
                        human_review_confidence=excluded.human_review_confidence,
                        runtime_observation_confidence=excluded.runtime_observation_confidence,
                        timestamp=CURRENT_TIMESTAMP
                ''', (
                    source_domain, target_domain, source_concept, target_concept,
                    relation, confidence, rationale,
                    "approved" if verified else "pending",
                    lifecycle_status, evidence_type, source_artifact, int(verified),
                    verified_by if verified else None, verified_at,
                    semantic_confidence, schema_confidence, data_confidence,
                    human_review_confidence, runtime_observation_confidence,
                ))
            return True
        except Exception as e:
            print(f"Ledger Error (Alignment): {e}")
            return False

    def record_alignment_proposal(
        self,
        source_domain: str,
        target_domain: str,
        source_concept: str,
        target_concept: str,
        confidence: float,
        rationale: str,
        *,
        relation: str = "skos:closeMatch",
        evidence_type: str = "schema_match",
        source_artifact: Optional[str] = None,
    ) -> bool:
        return self.record_alignment(
            source_domain,
            target_domain,
            source_concept,
            target_concept,
            confidence,
            rationale,
            relation=relation,
            lifecycle_status=LIFECYCLE_PROPOSED,
            evidence_type=evidence_type,
            source_artifact=source_artifact,
            verified=False,
            verified_by=None,
            semantic_confidence=confidence,
            schema_confidence=confidence if evidence_type == "schema_match" else None,
        )

    def get_alignments(self, source_domain: Optional[str] = None, trusted_only: bool = False) -> list:
        """Retrieves semantic alignments, optionally restricted to trusted operational alignments."""
        conn = self._workspace_stage.get() or self._get_connection()
        try:
            cursor = conn.cursor()
            query = '''
                SELECT id, source_domain, target_domain, source_concept, target_concept,
                       relation, confidence, rationale, status, timestamp, lifecycle_status,
                       evidence_type, source_artifact, verified, verified_by, verified_at,
                       semantic_confidence, schema_confidence, data_confidence,
                       human_review_confidence, runtime_observation_confidence
                FROM semantic_alignments
            '''
            conditions = []
            params = []
            if source_domain:
                conditions.append("source_domain = ?")
                params.append(source_domain)
            if trusted_only:
                conditions.append("lifecycle_status IN ('reviewed', 'verified')")
                conditions.append("verified = 1")
                conditions.append("confidence >= 0.8")
                conditions.append("evidence_type IN ('human_review', 'integration_test', 'sample_data_match')")
            if conditions:
                query += " WHERE " + " AND ".join(conditions)
            query += " ORDER BY timestamp DESC"
            cursor.execute(query, params)
            rows = cursor.fetchall()
            return [
                {
                    "id": r[0],
                    "source_domain": r[1],
                    "target_domain": r[2],
                    "source_concept": r[3],
                    "target_concept": r[4],
                    "relation": r[5],
                    "confidence": r[6],
                    "rationale": r[7],
                    "status": r[8],
                    "timestamp": r[9],
                    "lifecycle_status": r[10],
                    "evidence_type": r[11],
                    "source_artifact": r[12],
                    "verified": bool(r[13]),
                    "verified_by": r[14],
                    "verified_at": r[15],
                    "semantic_confidence": r[16],
                    "schema_confidence": r[17],
                    "data_confidence": r[18],
                    "human_review_confidence": r[19],
                    "runtime_observation_confidence": r[20],
                } for r in rows
            ]
        finally:
            if conn is not self._memory_conn and conn is not self._workspace_stage.get():
                conn.close()

    def record_conflict(self, conflict_id: str, entity_type: str, proposed_states: str, source_agents: str) -> bool:
        """Logs a discovered contradiction for human review."""
        try:
            with self._workspace_writer() as conn:
                conn.execute('''
                    INSERT INTO conflicts (conflict_id, entity_type, proposed_states, source_agents)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(conflict_id) DO UPDATE SET
                        proposed_states=excluded.proposed_states,
                        source_agents=excluded.source_agents,
                        timestamp=CURRENT_TIMESTAMP
                ''', (conflict_id, entity_type, proposed_states, source_agents))
            return True
        except Exception as e:
            print(f"Ledger Error (Conflict): {e}")
            return False

    def record_resolution(self, conflict_id: str, entity_type: str, state: str, rationale: str) -> bool:
        """Persists a human tie-breaker decision (appends new version) and removes the conflict."""
        conn = self._get_connection()
        try:
            with conn:
                # 1. Get current version
                cursor = conn.cursor()
                cursor.execute('SELECT MAX(version) FROM human_resolutions WHERE conflict_id = ?', (conflict_id,))
                row = cursor.fetchone()
                current_version = row[0] if row[0] is not None else 0
                new_version = current_version + 1

                # 2. Append to resolutions
                conn.execute('''
                    INSERT INTO human_resolutions (conflict_id, entity_type, resolved_state, rationale, version)
                    VALUES (?, ?, ?, ?, ?)
                ''', (conflict_id, entity_type, state, rationale, new_version))
                
                # 3. Remove from pending conflicts
                conn.execute('DELETE FROM conflicts WHERE conflict_id = ?', (conflict_id,))
            return True
        except Exception as e:
            print(f"Ledger Error (Resolution): {e}")
            return False
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_pending_conflicts(self) -> list:
        """Retrieves all conflicts awaiting resolution."""
        conn = self._workspace_stage.get() or self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute('SELECT conflict_id, entity_type, proposed_states, source_agents, timestamp FROM conflicts ORDER BY timestamp DESC')
            rows = cursor.fetchall()
            return [
                {
                    "conflict_id": r[0],
                    "entity_type": r[1],
                    "proposed_states": r[2],
                    "source_agents": r[3],
                    "timestamp": r[4]
                } for r in rows
            ]
        finally:
            if conn is not self._memory_conn and conn is not self._workspace_stage.get():
                conn.close()

    def get_resolution(self, conflict_id: str) -> Optional[Dict[str, Any]]:
        """Retrieves the latest decision by its ID."""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT resolved_state, rationale, timestamp, version 
                FROM human_resolutions 
                WHERE conflict_id = ? 
                ORDER BY version DESC LIMIT 1
            ''', (conflict_id,))
            row = cursor.fetchone()
            if row:
                return {
                    "state": row[0],
                    "rationale": row[1],
                    "timestamp": row[2],
                    "version": row[3]
                }
            return None
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_all_resolutions(self) -> list:
        """Retrieves all resolutions (latest versions first)."""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT r1.conflict_id, r1.entity_type, r1.resolved_state, r1.rationale, r1.timestamp, r1.version
                FROM human_resolutions r1
                INNER JOIN (
                    SELECT conflict_id, MAX(version) as max_version
                    FROM human_resolutions
                    GROUP BY conflict_id
                ) r2 ON r1.conflict_id = r2.conflict_id AND r1.version = r2.max_version
                ORDER BY r1.timestamp DESC
            ''', )
            rows = cursor.fetchall()
            return [
                {
                    "conflict_id": r[0],
                    "entity_type": r[1],
                    "state": r[2],
                    "rationale": r[3],
                    "timestamp": r[4],
                    "version": r[5]
                } for r in rows
            ]
        finally:
            if self.db_path != ":memory:": conn.close()

    def record_delivery_evidence(
        self,
        evidence_type: str,
        artifact_ref: str,
        *,
        expectation_name: Optional[str] = None,
        command: Optional[str] = None,
        result_summary: Optional[str] = None,
        passed: bool = True,
        agent_id: Optional[str] = None,
    ) -> Optional[int]:
        """Persists a durable delivery evidence record. Returns the row ID."""
        conn = self._get_connection()
        try:
            with conn:
                cursor = conn.execute('''
                    INSERT INTO delivery_evidence
                        (evidence_type, expectation_name, artifact_ref, command,
                         result_summary, passed, agent_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                ''', (
                    evidence_type, expectation_name, artifact_ref, command,
                    result_summary, int(passed), agent_id,
                ))
                return cursor.lastrowid
        except Exception as e:
            print(f"Ledger Error (DeliveryEvidence): {e}")
            return None
        finally:
            if self.db_path != ":memory:": conn.close()

    def record_action_decision(
        self,
        decision: Dict[str, Any],
        *,
        consume_attestation: bool = True,
    ) -> Optional[int]:
        """Append a complete action-admission decision to the local ledger."""
        required = ("decision_id", "request_id", "action_name", "status", "observed_at")
        missing = [key for key in required if not decision.get(key)]
        if missing:
            raise ValueError(f"action decision is missing required fields: {', '.join(missing)}")
        conn = self._get_connection()
        try:
            with conn:
                if consume_attestation and decision.get("status") == "admitted":
                    identity = decision.get("agent_identity") or {}
                    request = decision.get("request") or {}
                    if identity.get("required") is True:
                        attestation = (decision.get("provenance") or {}).get("agent_attestation") or {}
                        claims = attestation.get("claims") if isinstance(attestation, dict) else None
                        if not isinstance(claims, dict):
                            raise ValueError("admitted shared-trust decision is missing its agent attestation")
                        try:
                            conn.execute(
                                '''
                                INSERT INTO action_attestation_consumptions
                                    (agent_id, attestation_id, nonce, request_digest, consumed_at, decision_id)
                                VALUES (?, ?, ?, ?, ?, ?)
                                ''',
                                (
                                    request["agent_id"],
                                    claims["attestation_id"],
                                    claims["nonce"],
                                    decision["request_digest"],
                                    decision["observed_at"],
                                    decision["decision_id"],
                                ),
                            )
                        except (KeyError, TypeError) as exc:
                            raise ValueError(
                                "admitted shared-trust decision has an incomplete agent attestation"
                            ) from exc
                cursor = conn.execute('''
                    INSERT INTO action_decisions
                        (decision_id, request_id, action_name, contract_version,
                         status, assurance, contract_digest, request_digest,
                         evidence_digest, authority_grant_id, model_fingerprint,
                         decision_payload, observed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    decision["decision_id"],
                    decision["request_id"],
                    decision["action_name"],
                    decision.get("contract_version"),
                    decision["status"],
                    decision.get("assurance"),
                    decision.get("contract_digest"),
                    decision.get("request_digest"),
                    decision.get("evidence_digest"),
                    (decision.get("authority") or {}).get("grant_id"),
                    json.dumps((decision.get("model") or {}).get("warden_fingerprint", {}), sort_keys=True),
                    json.dumps(decision, sort_keys=True),
                    decision["observed_at"],
                ))
                return cursor.lastrowid
        except sqlite3.IntegrityError as exc:
            if decision.get("status") == "admitted":
                raise ActionAttestationReplayError(
                    "agent attestation or nonce has already been consumed for an admitted action"
                ) from exc
            raise ValueError(f"action decision ID already exists: {decision['decision_id']}") from exc
        finally:
            if self.db_path != ":memory:": conn.close()

    def revoke_action_grant(self, grant_id: str, *, revoked_by: str, rationale: str) -> bool:
        """Persist an irreversible local revocation for a signed authority grant."""
        if not grant_id or not revoked_by or not rationale:
            raise ValueError("grant_id, revoked_by, and rationale are required for revocation")
        conn = self._get_connection()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO action_authority_revocations (grant_id, revoked_by, rationale) VALUES (?, ?, ?)",
                    (grant_id, revoked_by, rationale),
                )
            return True
        except sqlite3.IntegrityError:
            return False
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_action_grant_revocation(self, grant_id: str) -> Optional[Dict[str, Any]]:
        """Return a local grant revocation, if one was recorded."""
        conn = self._get_connection()
        try:
            row = conn.execute(
                "SELECT grant_id, revoked_by, rationale, revoked_at "
                "FROM action_authority_revocations WHERE grant_id = ?",
                (grant_id,),
            ).fetchone()
            if not row:
                return None
            return {
                "grant_id": row[0],
                "revoked_by": row[1],
                "rationale": row[2],
                "revoked_at": row[3],
            }
        finally:
            if self.db_path != ":memory:": conn.close()

    def is_action_grant_revoked(self, grant_id: str) -> bool:
        return self.get_action_grant_revocation(grant_id) is not None

    def is_action_attestation_consumed(self, agent_id: str, attestation_id: str, nonce: str) -> bool:
        conn = self._get_connection()
        try:
            return conn.execute(
                """
                SELECT 1 FROM action_attestation_consumptions
                WHERE agent_id = ? AND (attestation_id = ? OR nonce = ?)
                LIMIT 1
                """,
                (agent_id, attestation_id, nonce),
            ).fetchone() is not None
        finally:
            if self.db_path != ":memory:": conn.close()

    def record_trust_registry_event(self, event: Dict[str, Any], *, registry_digest: str) -> Optional[int]:
        """Mirror a signed project-trust transition into the local provenance ledger."""
        required = ("event_id", "event_type", "event_digest", "applied_at")
        missing = [key for key in required if not event.get(key)]
        if missing or not registry_digest:
            if not registry_digest:
                missing.append("registry_digest")
            raise ValueError(f"trust registry event is missing required fields: {', '.join(missing)}")
        conn = self._get_connection()
        try:
            with conn:
                cursor = conn.execute('''
                    INSERT INTO trust_registry_events
                        (event_id, event_type, registry_digest, event_digest, approvers, event_payload, observed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                ''', (
                    event["event_id"],
                    event["event_type"],
                    registry_digest,
                    event["event_digest"],
                    json.dumps(event.get("approvers") or [], sort_keys=True),
                    json.dumps(event, sort_keys=True),
                    event["applied_at"],
                ))
                return cursor.lastrowid
        except sqlite3.IntegrityError:
            return None
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_action_decisions(
        self,
        *,
        action_name: Optional[str] = None,
        request_id: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Return append-only action decisions with their complete payloads."""
        if limit <= 0:
            raise ValueError("limit must be greater than zero")
        conn = self._get_connection()
        try:
            conditions: List[str] = []
            params: List[Any] = []
            if action_name:
                conditions.append("action_name = ?")
                params.append(action_name)
            if request_id:
                conditions.append("request_id = ?")
                params.append(request_id)
            where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
            rows = conn.execute(
                "SELECT id, decision_id, request_id, action_name, contract_version, status, "
                "assurance, contract_digest, request_digest, evidence_digest, authority_grant_id, "
                "model_fingerprint, decision_payload, observed_at "
                f"FROM action_decisions {where} ORDER BY id DESC LIMIT ?",
                params + [limit],
            ).fetchall()
            return [
                {
                    "id": row[0],
                    "decision_id": row[1],
                    "request_id": row[2],
                    "action_name": row[3],
                    "contract_version": row[4],
                    "status": row[5],
                    "assurance": row[6],
                    "contract_digest": row[7],
                    "request_digest": row[8],
                    "evidence_digest": row[9],
                    "authority_grant_id": row[10],
                    "model_fingerprint": json.loads(row[11] or "{}"),
                    "decision": json.loads(row[12]),
                    "observed_at": row[13],
                }
                for row in rows
            ]
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_trust_registry_events(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Return local mirrors of public, signed trust-registry transitions."""
        if limit <= 0:
            raise ValueError("limit must be greater than zero")
        conn = self._get_connection()
        try:
            rows = conn.execute(
                "SELECT id, event_id, event_type, registry_digest, event_digest, approvers, event_payload, observed_at "
                "FROM trust_registry_events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                {
                    "id": row[0],
                    "event_id": row[1],
                    "event_type": row[2],
                    "registry_digest": row[3],
                    "event_digest": row[4],
                    "approvers": json.loads(row[5] or "[]"),
                    "event": json.loads(row[6]),
                    "observed_at": row[7],
                }
                for row in rows
            ]
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_workspace_history(self, *, limit: int = 50, kind: Optional[str] = None) -> List[Dict[str, Any]]:
        """Return a compact, human-oriented timeline across governed records."""
        if limit <= 0:
            raise ValueError("limit must be greater than zero")
        allowed = {"action", "trust", "delivery", "resolution", "improvement", "conflict"}
        if kind and kind not in allowed:
            raise ValueError(f"kind must be one of {', '.join(sorted(allowed))}")
        selected = {kind} if kind else allowed
        events: List[Dict[str, Any]] = []
        conn = self._get_connection()
        try:
            if "action" in selected:
                for row in conn.execute(
                    "SELECT decision_id, action_name, request_id, status, assurance, decision_payload, observed_at "
                    "FROM action_decisions ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall():
                    decision = json.loads(row[5])
                    authority = decision.get("authority") or {}
                    events.append({
                        "event_id": f"action:{row[0]}", "kind": "action", "at": row[6],
                        "actor": authority.get("signer_id") or (decision.get("request") or {}).get("principal"),
                        "agent": (decision.get("request") or {}).get("agent_id"),
                        "target": row[1], "outcome": row[3],
                        "summary": f"{row[1]} request {row[2]}: {row[3]}",
                        "details": decision,
                    })
            if "trust" in selected:
                for row in conn.execute(
                    "SELECT event_id, event_type, approvers, event_payload, observed_at "
                    "FROM trust_registry_events ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall():
                    event = json.loads(row[3])
                    change = event.get("change") or {}
                    subject = change.get("signer_id") or change.get("agent_id") or "unknown subject"
                    events.append({
                        "event_id": f"trust:{row[0]}", "kind": "trust", "at": row[4],
                        "actor": ", ".join(json.loads(row[2] or "[]")), "agent": None,
                        "target": subject, "outcome": row[1],
                        "summary": f"{row[1]} for {subject}",
                        "details": event,
                    })
            if "delivery" in selected:
                for row in conn.execute(
                    "SELECT snapshot_id, expectation_count, missing_proof_count, agent_id, warden_status, metadata, snapped_at "
                    "FROM delivery_snapshots ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall():
                    events.append({
                        "event_id": f"delivery:{row[0]}", "kind": "delivery", "at": row[6],
                        "actor": None, "agent": row[3], "target": row[0],
                        "outcome": "current" if row[2] == 0 and row[4] == "intact" else "attention",
                        "summary": f"Delivery snapshot: {row[1]} expectations, {row[2]} missing proofs",
                        "details": {
                            "snapshot_id": row[0], "expectation_count": row[1],
                            "missing_proof_count": row[2], "warden_status": row[4],
                            "metadata": json.loads(row[5] or "{}"),
                        },
                    })
            if "resolution" in selected:
                for row in conn.execute(
                    "SELECT id, conflict_id, entity_type, resolved_state, rationale, version, timestamp "
                    "FROM human_resolutions ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall():
                    events.append({
                        "event_id": f"resolution:{row[0]}", "kind": "resolution", "at": row[6],
                        "actor": None, "agent": None, "target": row[1], "outcome": "resolved",
                        "summary": f"Resolved {row[1]} (v{row[5]})",
                        "details": {"entity_type": row[2], "resolved_state": row[3], "rationale": row[4]},
                    })
            if "improvement" in selected:
                for row in conn.execute(
                    "SELECT id, title, affected_model, lifecycle_status, created_by, created_at "
                    "FROM improvement_proposals ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall():
                    events.append({
                        "event_id": f"improvement:{row[0]}", "kind": "improvement", "at": row[5],
                        "actor": row[4], "agent": row[4], "target": row[2], "outcome": row[3],
                        "summary": row[1], "details": {"affected_model": row[2]},
                    })
            if "conflict" in selected:
                for row in conn.execute(
                    "SELECT id, conflict_id, entity_type, proposed_states, source_agents, timestamp "
                    "FROM conflicts ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall():
                    events.append({
                        "event_id": f"conflict:{row[0]}", "kind": "conflict", "at": row[5],
                        "actor": ", ".join(json.loads(row[4] or "[]")), "agent": None,
                        "target": row[1], "outcome": "pending", "summary": f"Pending conflict: {row[1]}",
                        "details": {"entity_type": row[2], "proposed_states": json.loads(row[3] or "{}")},
                    })
        finally:
            if self.db_path != ":memory:": conn.close()
        events.sort(key=lambda item: (item.get("at") or "", item["event_id"]), reverse=True)
        return events[:limit]

    def get_provenance_event(self, event_id: str) -> Optional[Dict[str, Any]]:
        """Return the full evidence payload for one timeline event ID."""
        for event in self.get_workspace_history(limit=10000):
            if event["event_id"] == event_id:
                return event
        return None

    def get_delivery_evidence(
        self,
        expectation_name: Optional[str] = None,
        passed_only: bool = False,
        limit: int = 50,
        *,
        evidence_type: Optional[str] = None,
        artifact_ref: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Retrieves delivery evidence records, including scoped model declarations."""
        conn = self._get_connection()
        try:
            conditions, params = [], []
            if expectation_name:
                conditions.append("expectation_name = ?")
                params.append(expectation_name)
            if evidence_type is not None:
                conditions.append("evidence_type = ?")
                params.append(evidence_type)
            if artifact_ref is not None:
                conditions.append("artifact_ref = ?")
                params.append(artifact_ref)
            if passed_only:
                conditions.append("passed = 1")
            where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
            cursor = conn.execute(
                f"SELECT id, evidence_type, expectation_name, artifact_ref, command, "
                f"result_summary, passed, agent_id, observed_at "
                f"FROM delivery_evidence {where} ORDER BY observed_at DESC, id DESC LIMIT ?",
                params + [limit],
            )
            return [
                {
                    "id": r[0], "evidence_type": r[1], "expectation_name": r[2],
                    "artifact_ref": r[3], "command": r[4], "result_summary": r[5],
                    "passed": bool(r[6]), "agent_id": r[7], "observed_at": r[8],
                }
                for r in cursor.fetchall()
            ]
        finally:
            if self.db_path != ":memory:": conn.close()

    def record_improvement_proposal(
        self,
        title: str,
        affected_model: str,
        proposed_change: Dict[str, Any],
        rationale: str,
        *,
        expected_benefit: Optional[str] = None,
        created_by: Optional[str] = None,
        lifecycle_status: str = "Proposed",
    ) -> Optional[int]:
        """Persists an agent improvement proposal. Returns the row ID."""
        conn = self._get_connection()
        try:
            with conn:
                cursor = conn.execute('''
                    INSERT INTO improvement_proposals
                        (title, affected_model, proposed_change, rationale,
                         expected_benefit, lifecycle_status, created_by)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                ''', (
                    title, affected_model, json.dumps(proposed_change), rationale,
                    expected_benefit, lifecycle_status, created_by,
                ))
                return cursor.lastrowid
        except Exception as e:
            print(f"Ledger Error (ImprovementProposal): {e}")
            return None
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_improvement_proposals(
        self,
        lifecycle_status: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Retrieves improvement proposals."""
        conn = self._get_connection()
        try:
            conditions, params = [], []
            if lifecycle_status:
                conditions.append("lifecycle_status = ?")
                params.append(lifecycle_status)
            where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
            cursor = conn.execute(
                f"SELECT id, title, affected_model, proposed_change, rationale, "
                f"expected_benefit, lifecycle_status, created_by, created_at "
                f"FROM improvement_proposals {where} ORDER BY created_at DESC LIMIT ?",
                params + [limit],
            )
            rows = []
            for r in cursor.fetchall():
                try:
                    change = json.loads(r[3]) if r[3] else {}
                except (json.JSONDecodeError, TypeError):
                    change = {"raw": r[3]}
                rows.append({
                    "id": r[0], "title": r[1], "affected_model": r[2],
                    "proposed_change": change, "rationale": r[4],
                    "expected_benefit": r[5], "lifecycle_status": r[6],
                    "created_by": r[7], "created_at": r[8],
                })
            return rows
        finally:
            if self.db_path != ":memory:": conn.close()

    def record_lesson(
        self,
        lesson: str,
        *,
        source_task: Optional[str] = None,
        reusable_rule: Optional[str] = None,
        confidence: float = 1.0,
        lifecycle_status: str = "Active",
        agent_id: Optional[str] = None,
    ) -> Optional[int]:
        """Persists a reusable lesson to the ledger (Entigram_Lesson operational path)."""
        conn = self._get_connection()
        try:
            with conn:
                cursor = conn.execute(
                    "INSERT INTO lessons "
                    "(source_task, lesson, reusable_rule, confidence, lifecycle_status, agent_id) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (source_task, lesson, reusable_rule, confidence, lifecycle_status, agent_id),
                )
                return cursor.lastrowid
        except Exception as e:
            print(f"Ledger Error (Lesson): {e}")
            return None
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_lessons(
        self,
        lifecycle_status: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Retrieves recorded lessons."""
        conn = self._get_connection()
        try:
            conditions, params = [], []
            if lifecycle_status:
                conditions.append("lifecycle_status = ?")
                params.append(lifecycle_status)
            where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
            cursor = conn.execute(
                f"SELECT id, source_task, lesson, reusable_rule, confidence, "
                f"lifecycle_status, agent_id, observed_at "
                f"FROM lessons {where} ORDER BY observed_at DESC LIMIT ?",
                params + [limit],
            )
            return [
                {
                    "id": r[0], "source_task": r[1], "lesson": r[2],
                    "reusable_rule": r[3], "confidence": r[4],
                    "lifecycle_status": r[5], "agent_id": r[6], "observed_at": r[7],
                }
                for r in cursor.fetchall()
            ]
        finally:
            if self.db_path != ":memory:": conn.close()

    def record_agent(
        self,
        agent_id: str,
        *,
        agent_class: Optional[str] = None,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        reliability_score: float = 0.5,
        capability_scores: Optional[Dict[str, float]] = None,
        allowed_task_classes: Optional[List[str]] = None,
        restricted_task_classes: Optional[List[str]] = None,
        last_workspace_seen: Optional[str] = None,
        failure_history: Optional[List[Dict[str, Any]]] = None,
        successful_handoffs: int = 0,
        notes: Optional[str] = None,
    ) -> bool:
        """Registers or updates an agent's observed capability profile."""
        conn = self._get_connection()
        try:
            score = max(0.0, min(1.0, float(reliability_score)))
            with conn:
                conn.execute(
                    '''
                    INSERT INTO agent_registry (
                        agent_id, agent_class, provider, model, reliability_score,
                        capability_scores, allowed_task_classes, restricted_task_classes,
                        last_workspace_seen, failure_history, successful_handoffs, notes
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(agent_id) DO UPDATE SET
                        agent_class=excluded.agent_class,
                        provider=excluded.provider,
                        model=excluded.model,
                        reliability_score=excluded.reliability_score,
                        capability_scores=excluded.capability_scores,
                        allowed_task_classes=excluded.allowed_task_classes,
                        restricted_task_classes=excluded.restricted_task_classes,
                        last_workspace_seen=excluded.last_workspace_seen,
                        failure_history=excluded.failure_history,
                        successful_handoffs=excluded.successful_handoffs,
                        notes=excluded.notes,
                        updated_at=CURRENT_TIMESTAMP
                    ''',
                    (
                        agent_id,
                        agent_class,
                        provider,
                        model,
                        score,
                        json.dumps(capability_scores or {}, sort_keys=True),
                        json.dumps(allowed_task_classes or [], sort_keys=True),
                        json.dumps(restricted_task_classes or [], sort_keys=True),
                        last_workspace_seen,
                        json.dumps(failure_history or [], sort_keys=True),
                        successful_handoffs,
                        notes,
                    ),
                )
            return True
        except Exception as e:
            print(f"Ledger Error (AgentRegistry): {e}")
            return False
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_agent(self, agent_id: str) -> Optional[Dict[str, Any]]:
        """Returns a registered agent profile."""
        agents = self.get_agents(agent_id=agent_id, limit=1)
        return agents[0] if agents else None

    def get_agents(
        self,
        *,
        agent_id: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Retrieves registered agent capability profiles."""
        conn = self._get_connection()
        try:
            conditions, params = [], []
            if agent_id:
                conditions.append("agent_id = ?")
                params.append(agent_id)
            where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
            cursor = conn.execute(
                "SELECT agent_id, agent_class, provider, model, reliability_score, "
                "capability_scores, allowed_task_classes, restricted_task_classes, "
                "last_workspace_seen, failure_history, successful_handoffs, notes, "
                f"created_at, updated_at FROM agent_registry {where} "
                "ORDER BY reliability_score DESC, updated_at DESC LIMIT ?",
                params + [limit],
            )
            return [self._agent_row_to_dict(row) for row in cursor.fetchall()]
        finally:
            if self.db_path != ":memory:": conn.close()

    def request_agent_task(
        self,
        task_id: str,
        title: str,
        task_type: str,
        *,
        entity_id: str,
        workspace_id: str,
        requested_by: str,
        idempotency_key: str,
        risk_level: str = "low_risk",
        required_score: Optional[float] = None,
        details: Optional[Dict[str, Any]] = None,
        target_agent_id: Optional[str] = None,
        approval_status: str = "NotRequired",
        action_contract_ref: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create an idempotent, scoped task request without dispatching work."""
        required = [task_id, title, task_type, entity_id, workspace_id, requested_by, idempotency_key]
        if not all(isinstance(value, str) and value.strip() for value in required):
            return {"ok": False, "reason": "TASK_REQUEST_FIELDS_REQUIRED"}
        if approval_status not in {"NotRequired", "Pending", "Approved", "Denied"}:
            return {"ok": False, "reason": "INVALID_APPROVAL_STATUS"}
        normalized_risk = self._normalize_risk_level(risk_level)
        if approval_status == "Approved":
            # Approval is an auditable, signed transition, never a property a
            # requester can assert while creating work.
            return {"ok": False, "reason": "TASK_APPROVAL_MUST_BE_RECORDED"}
        if normalized_risk in {"high_risk", "critical"}:
            # High-impact work can never enter the claim path on a caller's
            # assertion alone.
            approval_status = "Pending"
        minimum = TASK_RISK_REQUIRED_SCORE[normalized_risk]
        score = minimum if required_score is None else max(minimum, min(1.0, float(required_score)))
        conn = self._get_connection()
        try:
            with conn:
                existing = conn.execute(
                    "SELECT task_id FROM agent_tasks WHERE idempotency_key = ?", (idempotency_key,)
                ).fetchone()
                if existing:
                    task = self.get_agent_task(existing[0])
                    return {"ok": True, "created": False, "task": task}
                conn.execute(
                    """
                    INSERT INTO agent_tasks (
                        task_id, entity_id, workspace_id, requested_by, idempotency_key,
                        title, task_type, risk_level, required_score, details, status,
                        approval_status, action_contract_ref, assigned_agent_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Queued', ?, ?, ?)
                    """,
                    (
                        task_id, entity_id, workspace_id, requested_by, idempotency_key,
                        title, task_type, normalized_risk, score, json.dumps(details or {}, sort_keys=True),
                        approval_status, action_contract_ref, target_agent_id,
                    ),
                )
                self._record_agent_task_event(
                    conn, task_id, "requested", requested_by, title,
                    {"entity_id": entity_id, "workspace_id": workspace_id, "risk_level": normalized_risk},
                )
            return {"ok": True, "created": True, "task": self.get_agent_task(task_id)}
        except sqlite3.IntegrityError:
            return {"ok": False, "reason": "TASK_REQUEST_CONFLICT"}
        except Exception as exc:
            return {"ok": False, "reason": "TASK_REQUEST_WRITE_FAILED", "details": str(exc)}
        finally:
            if self.db_path != ":memory:": conn.close()

    def register_agent_session(self, session_id: str, agent_id: str, workspace_id: str) -> Dict[str, Any]:
        """Record a live participant in this ledger; presence is not execution authority."""
        if not all(isinstance(value, str) and value.strip() for value in (session_id, agent_id, workspace_id)):
            return {"ok": False, "reason": "SESSION_FIELDS_REQUIRED"}
        if not self.get_agent(agent_id):
            return {"ok": False, "reason": "AGENT_NOT_REGISTERED"}
        now = datetime.now(timezone.utc).isoformat()
        conn = self._get_connection()
        try:
            with conn:
                existing = conn.execute(
                    "SELECT agent_id, workspace_id FROM agent_sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                if existing and existing != (agent_id, workspace_id):
                    return {"ok": False, "reason": "SESSION_IDENTITY_CONFLICT"}
                conn.execute(
                    "INSERT INTO agent_sessions(session_id, agent_id, workspace_id, last_seen_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(session_id) DO UPDATE SET last_seen_at = excluded.last_seen_at "
                    "WHERE agent_sessions.agent_id = excluded.agent_id "
                    "AND agent_sessions.workspace_id = excluded.workspace_id",
                    (session_id, agent_id, workspace_id, now),
                )
                verified = conn.execute(
                    "SELECT agent_id, workspace_id FROM agent_sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                if verified != (agent_id, workspace_id):
                    return {"ok": False, "reason": "SESSION_IDENTITY_CONFLICT"}
            return {"ok": True, "session_id": session_id, "agent_id": agent_id, "workspace_id": workspace_id}
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_agent_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        conn = self._get_connection()
        try:
            row = conn.execute(
                "SELECT session_id, agent_id, workspace_id, last_seen_at FROM agent_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return dict(zip(("session_id", "agent_id", "workspace_id", "last_seen_at"), row)) if row else None
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_agent_inbox(self, session_id: str, *, limit: int = 50) -> Dict[str, Any]:
        """Return work addressed to one registered session in this workspace."""
        session = self.get_agent_session(session_id)
        if not session:
            return {"ok": False, "reason": "SESSION_NOT_REGISTERED"}
        conn = self._get_connection()
        try:
            rows = conn.execute(
                "SELECT task_id FROM agent_tasks WHERE workspace_id = ? AND assigned_agent_id = ? "
                "AND offered_session_id = ? AND status = 'Assigned' "
                "ORDER BY updated_at DESC, id DESC LIMIT ?",
                (session["workspace_id"], session["agent_id"], session_id, max(1, min(limit, 100))),
            ).fetchall()
            return {"ok": True, "session": session, "tasks": [self.get_agent_task(row[0]) for row in rows]}
        finally:
            if self.db_path != ":memory:": conn.close()

    def handoff_agent_task(
        self, task_id: str, from_agent_id: str, from_session_id: str,
        to_agent_id: str, to_session_id: str, summary: str,
    ) -> Dict[str, Any]:
        """Atomically release one session's lease and offer the same task to another."""
        if not summary.strip() or len(summary) > 4000:
            return {"ok": False, "reason": "HANDOFF_SUMMARY_REQUIRED"}
        task = self.get_agent_task(task_id)
        source = self.get_agent_session(from_session_id)
        target = self.get_agent_session(to_session_id)
        if not task or not source or not target:
            return {"ok": False, "reason": "HANDOFF_PARTICIPANT_NOT_FOUND"}
        if source["agent_id"] != from_agent_id or target["agent_id"] != to_agent_id:
            return {"ok": False, "reason": "HANDOFF_AGENT_MISMATCH"}
        if source["workspace_id"] != task["workspace_id"] or target["workspace_id"] != task["workspace_id"]:
            return {"ok": False, "reason": "HANDOFF_WORKSPACE_MISMATCH"}
        if datetime.fromisoformat(target["last_seen_at"]) < datetime.now(timezone.utc) - timedelta(minutes=2):
            return {"ok": False, "reason": "HANDOFF_TARGET_OFFLINE"}
        if to_session_id == from_session_id:
            return {"ok": False, "reason": "HANDOFF_TARGET_IS_SOURCE"}
        if not task["lease_expires_at"] or datetime.fromisoformat(task["lease_expires_at"]) <= datetime.now(timezone.utc):
            return {"ok": False, "reason": "HANDOFF_SOURCE_LEASE_EXPIRED"}
        agent = self.get_agent(to_agent_id)
        decision = self.evaluate_agent_assignment(agent, task) if agent else {"ok": False, "reason": "AGENT_NOT_REGISTERED"}
        if not decision["ok"]:
            return decision
        if task["approval_status"] not in {"NotRequired", "Approved"}:
            return {"ok": False, "reason": "TASK_APPROVAL_REQUIRED"}
        if task["approval_status"] == "Approved" and not self.verify_task_approval(task).get("ok"):
            return {"ok": False, "reason": "TASK_APPROVAL_INVALID"}
        conn = self._get_connection()
        try:
            with conn:
                updated = conn.execute(
                    "UPDATE agent_tasks SET status = 'Assigned', assigned_agent_id = ?, "
                    "claimed_by = NULL, claimed_session_id = NULL, offered_session_id = ?, "
                    "lease_expires_at = NULL, last_heartbeat_at = NULL, updated_at = CURRENT_TIMESTAMP "
                    "WHERE task_id = ? AND claimed_by = ? AND claimed_session_id = ? "
                    "AND status IN ('Claimed', 'Running')",
                    (to_agent_id, to_session_id, task_id, from_agent_id, from_session_id),
                )
                if updated.rowcount != 1:
                    return {"ok": False, "reason": "HANDOFF_SOURCE_NOT_OWNER"}
                self._record_agent_task_event(
                    conn, task_id, "handed_off", from_agent_id, summary,
                    {"from_session_id": from_session_id, "to_agent_id": to_agent_id,
                     "to_session_id": to_session_id},
                )
            return {"ok": True, "task": self.get_agent_task(task_id)}
        finally:
            if self.db_path != ":memory:": conn.close()

    def claim_agent_task(self, task_id: str, agent_id: str, *, lease_seconds: int = 300, session_id: Optional[str] = None) -> Dict[str, Any]:
        """Atomically lease a ready task, serializing high-risk trust changes."""
        task = self.get_agent_task(task_id)
        if task and task.get("risk_level") in {"high_risk", "critical"}:
            try:
                registry = self._task_approval_registry()
                from entigram.governance.trust import trust_registry_lock
                with trust_registry_lock(registry.target_dir):
                    # Reload under the same lock held by trust key changes.
                    return self._claim_agent_task_unlocked(task_id, agent_id, lease_seconds=lease_seconds, session_id=session_id)
            except (ValueError, OSError) as exc:
                return {"ok": False, "reason": "TASK_APPROVAL_TRUST_UNAVAILABLE", "details": str(exc)}
        return self._claim_agent_task_unlocked(task_id, agent_id, lease_seconds=lease_seconds, session_id=session_id)

    def _claim_agent_task_unlocked(self, task_id: str, agent_id: str, *, lease_seconds: int = 300, session_id: Optional[str] = None) -> Dict[str, Any]:
        """Atomically lease a ready task to one capability-approved agent."""
        if lease_seconds < 30 or lease_seconds > 3600:
            return {"ok": False, "reason": "INVALID_LEASE_SECONDS"}
        task = self.get_agent_task(task_id)
        agent = self.get_agent(agent_id)
        if not task:
            return {"ok": False, "reason": "TASK_NOT_FOUND", "task_id": task_id}
        if not agent:
            return {"ok": False, "reason": "AGENT_NOT_REGISTERED", "agent_id": agent_id}
        if session_id:
            session = self.get_agent_session(session_id)
            if not session or session["agent_id"] != agent_id or session["workspace_id"] != task["workspace_id"]:
                return {"ok": False, "reason": "SESSION_NOT_REGISTERED_FOR_TASK"}
            if datetime.fromisoformat(session["last_seen_at"]) < datetime.now(timezone.utc) - timedelta(minutes=2):
                return {"ok": False, "reason": "SESSION_OFFLINE"}
        if task.get("offered_session_id") and task["offered_session_id"] != session_id:
            return {"ok": False, "reason": "TASK_OFFERED_TO_OTHER_SESSION"}
        if task["approval_status"] not in {"NotRequired", "Approved"}:
            return {"ok": False, "reason": "TASK_APPROVAL_REQUIRED", "task": task}
        if task["approval_status"] == "Approved":
            approval = self.verify_task_approval(task)
            if not approval.get("ok"):
                return {"ok": False, "reason": approval["reason"], "task": task}
        if task["assigned_agent_id"] and task["assigned_agent_id"] != agent_id:
            return {"ok": False, "reason": "TASK_ASSIGNED_TO_OTHER_AGENT", "task": task}
        decision = self.evaluate_agent_assignment(agent, task)
        if not decision["ok"]:
            return decision
        now = datetime.now(timezone.utc)
        lease_expires_at = (now + timedelta(seconds=lease_seconds)).isoformat()
        conn = self._get_connection()
        try:
            with conn:
                result = conn.execute(
                    """
                    UPDATE agent_tasks
                    SET status = 'Claimed', claimed_by = ?, claimed_session_id = ?, offered_session_id = NULL, lease_expires_at = ?,
                        last_heartbeat_at = ?, attempt_count = attempt_count + 1,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE task_id = ?
                      AND status IN ('Queued', 'Assigned')
                      AND approval_status IN ('NotRequired', 'Approved')
                      AND (assigned_agent_id IS NULL OR assigned_agent_id = ?)
                      AND (offered_session_id IS NULL OR offered_session_id = ?)
                    """,
                    (agent_id, session_id, lease_expires_at, now.isoformat(), task_id, agent_id, session_id),
                )
                if result.rowcount != 1:
                    return {"ok": False, "reason": "TASK_NOT_CLAIMABLE", "task": self.get_agent_task(task_id)}
                self._record_agent_task_event(
                    conn, task_id, "claimed", agent_id, "Task lease claimed",
                    {"lease_expires_at": lease_expires_at, "attempt": task["attempt_count"] + 1, "session_id": session_id},
                )
            return {"ok": True, "task": self.get_agent_task(task_id)}
        finally:
            if self.db_path != ":memory:": conn.close()

    def heartbeat_agent_task(self, task_id: str, agent_id: str, *, lease_seconds: int = 300, summary: str = "", session_id: Optional[str] = None) -> Dict[str, Any]:
        """Renew a held lease and make active work visible without retaining prompts."""
        if lease_seconds < 30 or lease_seconds > 3600:
            return {"ok": False, "reason": "INVALID_LEASE_SECONDS"}
        now = datetime.now(timezone.utc)
        lease_expires_at = (now + timedelta(seconds=lease_seconds)).isoformat()
        conn = self._get_connection()
        try:
            with conn:
                result = conn.execute(
                    """
                    UPDATE agent_tasks
                    SET status = 'Running', lease_expires_at = ?, last_heartbeat_at = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE task_id = ? AND claimed_by = ? AND status IN ('Claimed', 'Running')
                      AND (claimed_session_id IS NULL OR claimed_session_id = ?)
                    """,
                    (lease_expires_at, now.isoformat(), task_id, agent_id, session_id),
                )
                if result.rowcount != 1:
                    return {"ok": False, "reason": "TASK_HEARTBEAT_REJECTED"}
                self._record_agent_task_event(conn, task_id, "heartbeat", agent_id, summary or "Task is running", {"lease_expires_at": lease_expires_at, "session_id": session_id})
            return {"ok": True, "task": self.get_agent_task(task_id)}
        finally:
            if self.db_path != ":memory:": conn.close()

    def recover_expired_agent_tasks(self) -> List[Dict[str, Any]]:
        """Return abandoned leased work to the queue without discarding its checkpoints.

        A local host may be restarted while an external CLI is working.  The
        immutable task events remain the continuity record; recovery makes the
        interruption visible and resumable instead of leaving a false Running
        status indefinitely.
        """
        now = datetime.now(timezone.utc).isoformat()
        stale_session = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
        conn = self._get_connection()
        try:
            with conn:
                rows = conn.execute(
                    "SELECT task_id, claimed_by FROM agent_tasks "
                    "WHERE status IN ('Claimed', 'Running') AND lease_expires_at IS NOT NULL AND lease_expires_at < ?",
                    (now,),
                ).fetchall()
                for task_id, agent_id in rows:
                    conn.execute(
                        "UPDATE agent_tasks SET status = 'Queued', claimed_by = NULL, claimed_session_id = NULL, "
                        "offered_session_id = NULL, lease_expires_at = NULL, "
                        "last_error = ?, updated_at = CURRENT_TIMESTAMP WHERE task_id = ?",
                        ("Agent lease expired; resume from recorded checkpoints.", task_id),
                    )
                    self._record_agent_task_event(
                        conn, task_id, "lease_expired", str(agent_id or "Entigram"),
                        "Agent connection ended; work is ready to resume from its last checkpoint.", {},
                    )
                stale_offers = conn.execute(
                    "SELECT task_id, offered_session_id FROM agent_tasks WHERE status = 'Assigned' "
                    "AND offered_session_id IS NOT NULL AND NOT EXISTS "
                    "(SELECT 1 FROM agent_sessions s WHERE s.session_id = agent_tasks.offered_session_id "
                    "AND s.last_seen_at >= ?)",
                    (stale_session,),
                ).fetchall()
                for task_id, session_id in stale_offers:
                    conn.execute(
                        "UPDATE agent_tasks SET status = 'Queued', assigned_agent_id = NULL, "
                        "offered_session_id = NULL, updated_at = CURRENT_TIMESTAMP WHERE task_id = ? "
                        "AND status = 'Assigned' AND offered_session_id = ?",
                        (task_id, session_id),
                    )
                    self._record_agent_task_event(
                        conn, task_id, "offer_expired", "Entigram",
                        "Receiving session disconnected; handoff is ready to be reassigned.",
                        {"session_id": session_id},
                    )
            recovered_ids = [str(row[0]) for row in rows] + [str(row[0]) for row in stale_offers]
            return [task for task_id in recovered_ids if (task := self.get_agent_task(task_id))]
        finally:
            if self.db_path != ":memory:": conn.close()

    def complete_agent_task(
        self, task_id: str, agent_id: str, summary: str, *, output: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Finish a task and retain its bounded, human-readable agent output."""
        return self._finish_agent_task(
            task_id, agent_id, "Completed", "completed", summary, result_output=output, session_id=session_id
        )

    def fail_agent_task(self, task_id: str, agent_id: str, summary: str, *, retryable: bool = False, session_id: Optional[str] = None) -> Dict[str, Any]:
        return self._finish_agent_task(task_id, agent_id, "Queued" if retryable else "Failed", "failed", summary, retryable=retryable, session_id=session_id)

    def request_task_review(self, task_id: str, actor_id: str, summary: str) -> Dict[str, Any]:
        """Stop work and expose an unresolved policy or evidence question to the operator."""
        conn = self._get_connection()
        try:
            with conn:
                result = conn.execute(
                    """
                    UPDATE agent_tasks
                    SET status = 'NeedsReview', approval_status = 'Pending', last_error = ?,
                        claimed_by = NULL, claimed_session_id = NULL, offered_session_id = NULL,
                        lease_expires_at = NULL, updated_at = CURRENT_TIMESTAMP
                    WHERE task_id = ? AND status NOT IN ('Completed', 'Cancelled', 'DeadLetter')
                    """, (summary, task_id),
                )
                if result.rowcount != 1:
                    return {"ok": False, "reason": "TASK_REVIEW_REJECTED"}
                self._record_agent_task_event(conn, task_id, "needs_review", actor_id, summary, {})
            return {"ok": True, "task": self.get_agent_task(task_id)}
        finally:
            if self.db_path != ":memory:": conn.close()

    @staticmethod
    def task_approval_claims(task: Dict[str, Any], summary: str, approval_id: str) -> Dict[str, Any]:
        """Produce the canonical, immutable task projection a person signs."""
        if not isinstance(task, dict):
            raise ValueError("task approval requires a task record")
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("task approval requires a summary")
        if not isinstance(approval_id, str) or not approval_id.strip():
            raise ValueError("task approval requires an approval id")
        request = {
            key: task.get(key)
            for key in (
                "task_id", "entity_id", "workspace_id", "requested_by", "idempotency_key",
                "title", "task_type", "risk_level", "required_score", "details", "action_contract_ref",
            )
        }
        request_json = json.dumps(request, sort_keys=True, separators=(",", ":"), default=str)
        return {
            "task_id": task["task_id"],
            "task_digest": hashlib.sha256(request_json.encode("utf-8")).hexdigest(),
            "summary_digest": hashlib.sha256(summary.strip().encode("utf-8")).hexdigest(),
            "approval_id": approval_id,
        }

    def _task_approval_registry(self):
        """Resolve the public trust registry paired with a workspace ledger."""
        if self.db_path == ":memory:":
            raise ValueError("signed task approval requires a workspace-backed ledger")
        ledger_path = Path(self.db_path).expanduser().resolve()
        if ledger_path.parent.name != ".etg":
            raise ValueError("task ledger is not located in a governed .etg directory")
        from entigram.governance.trust import ProjectTrustRegistry
        registry = ProjectTrustRegistry(ledger_path.parent.parent)
        if not registry.exists():
            raise ValueError("workspace trust is not configured; run `etg trust setup --owner user:<you>`")
        return registry

    def verify_task_approval(self, task: Dict[str, Any]) -> Dict[str, Any]:
        """Re-verify a signed receipt before consequential task claims."""
        if task.get("approval_status") != "Approved":
            return {"ok": False, "reason": "TASK_APPROVAL_REQUIRED"}
        if task.get("risk_level") not in {"high_risk", "critical"}:
            return {"ok": True}
        events = self.get_agent_task_events(task["task_id"])
        approval = next((event for event in reversed(events) if event["event_type"] == "approved"), None)
        if not approval:
            return {"ok": False, "reason": "TASK_APPROVAL_EVIDENCE_MISSING"}
        assertion = (approval.get("metadata") or {}).get("assertion")
        if not isinstance(assertion, dict):
            return {"ok": False, "reason": "TASK_APPROVAL_EVIDENCE_MISSING"}
        try:
            registry = self._task_approval_registry()
            verified, claims, reason = registry.verify(assertion, "task_approval")
            if not verified or not claims:
                return {"ok": False, "reason": "TASK_APPROVAL_SIGNATURE_INVALID", "details": reason}
            signer_id = claims.get("_signer_id")
            if not isinstance(signer_id, str) or not registry.signer_has_role(signer_id, "task_approver"):
                return {"ok": False, "reason": "TASK_APPROVER_NOT_AUTHORIZED"}
            expected = self.task_approval_claims(task, approval["summary"], str(claims.get("approval_id", "")))
            if any(claims.get(key) != value for key, value in expected.items()):
                return {"ok": False, "reason": "TASK_APPROVAL_ASSERTION_MISMATCH"}
            return {"ok": True, "signer_id": signer_id}
        except (ValueError, OSError) as exc:
            return {"ok": False, "reason": "TASK_APPROVAL_TRUST_UNAVAILABLE", "details": str(exc)}

    def approve_agent_task(self, task_id: str, approval_assertion: Dict[str, Any], summary: str) -> Dict[str, Any]:
        """Record a signed, trust-authorized approval without dispatching work.

        Assertions bind an active ``task_approver`` to the exact task request
        and approval note. A task can only make this transition once, so a
        valid assertion cannot be replayed after its approval is consumed.
        """
        if not isinstance(summary, str) or not summary.strip():
            return {"ok": False, "reason": "TASK_SUMMARY_REQUIRED"}
        task = self.get_agent_task(task_id)
        if not task:
            return {"ok": False, "reason": "TASK_NOT_FOUND"}
        try:
            registry = self._task_approval_registry()
            verified, claims, reason = registry.verify(approval_assertion, "task_approval")
            if not verified or not claims:
                return {"ok": False, "reason": "TASK_APPROVAL_SIGNATURE_INVALID", "details": reason}
            signer_id = claims.get("_signer_id")
            if not isinstance(signer_id, str) or not registry.signer_has_role(signer_id, "task_approver"):
                return {"ok": False, "reason": "TASK_APPROVER_NOT_AUTHORIZED"}
            expected = self.task_approval_claims(task, summary, str(claims.get("approval_id", "")))
            if any(claims.get(key) != value for key, value in expected.items()):
                return {"ok": False, "reason": "TASK_APPROVAL_ASSERTION_MISMATCH"}
        except (ValueError, OSError) as exc:
            return {"ok": False, "reason": "TASK_APPROVAL_TRUST_UNAVAILABLE", "details": str(exc)}
        conn = self._get_connection()
        try:
            with conn:
                result = conn.execute(
                    """
                    UPDATE agent_tasks
                    SET approval_status = 'Approved',
                        status = CASE WHEN status = 'NeedsReview' THEN 'Queued' ELSE status END,
                        last_error = NULL, updated_at = CURRENT_TIMESTAMP
                    WHERE task_id = ? AND approval_status = 'Pending'
                      AND status NOT IN ('Completed', 'Cancelled', 'DeadLetter')
                    """,
                    (task_id,),
                )
                if result.rowcount != 1:
                    return {"ok": False, "reason": "TASK_APPROVAL_REJECTED"}
                self._record_agent_task_event(
                    conn, task_id, "approved", signer_id, summary,
                    {"approval_id": claims["approval_id"], "task_digest": claims["task_digest"],
                     "key_id": claims.get("_key_id"), "assertion": approval_assertion},
                )
            return {"ok": True, "task": self.get_agent_task(task_id)}
        finally:
            if self.db_path != ":memory:": conn.close()

    def dismiss_agent_task(self, task_id: str, actor_id: str, summary: str) -> Dict[str, Any]:
        """Close obsolete work with an auditable human reason; never delete it."""
        if not isinstance(summary, str) or not summary.strip():
            return {"ok": False, "reason": "TASK_SUMMARY_REQUIRED"}
        conn = self._get_connection()
        try:
            with conn:
                result = conn.execute(
                    """
                    UPDATE agent_tasks
                    SET status = 'Cancelled', approval_status = 'Denied', result_summary = ?,
                        last_error = NULL, claimed_by = NULL, claimed_session_id = NULL, offered_session_id = NULL,
                        lease_expires_at = NULL, updated_at = CURRENT_TIMESTAMP
                    WHERE task_id = ? AND status NOT IN ('Completed', 'Cancelled', 'DeadLetter')
                    """, (summary, task_id),
                )
                if result.rowcount != 1:
                    return {"ok": False, "reason": "TASK_DISMISS_REJECTED"}
                self._record_agent_task_event(conn, task_id, "dismissed", actor_id, summary, {"status": "Cancelled"})
            return {"ok": True, "task": self.get_agent_task(task_id)}
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_agent_task_events(self, task_id: str, *, limit: int = 100) -> List[Dict[str, Any]]:
        conn = self._get_connection()
        try:
            rows = conn.execute(
                "SELECT event_id, task_id, event_type, actor_id, summary, metadata, observed_at "
                "FROM agent_task_events WHERE task_id = ? ORDER BY id ASC LIMIT ?", (task_id, limit),
            ).fetchall()
            return [{"event_id": row[0], "task_id": row[1], "event_type": row[2], "actor_id": row[3], "summary": row[4], "metadata": json.loads(row[5] or "{}"), "observed_at": row[6]} for row in rows]
        finally:
            if self.db_path != ":memory:": conn.close()

    def _record_agent_task_event(
        self,
        conn,
        task_id: str,
        event_type: str,
        actor_id: str,
        summary: str,
        metadata: Dict[str, Any],
    ) -> None:
        conn.execute(
            """
            INSERT INTO agent_task_events (event_id, task_id, event_type, actor_id, summary, metadata)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (f"task-event-{uuid.uuid4()}", task_id, event_type, actor_id, summary, json.dumps(metadata, sort_keys=True)),
        )

    def _finish_agent_task(
        self,
        task_id: str,
        agent_id: str,
        status: str,
        event_type: str,
        summary: str,
        *,
        retryable: bool = False,
        result_output: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not isinstance(summary, str) or not summary.strip():
            return {"ok": False, "reason": "TASK_SUMMARY_REQUIRED"}
        conn = self._get_connection()
        try:
            with conn:
                result = conn.execute(
                    """
                    UPDATE agent_tasks
                    SET status = ?, result_summary = CASE WHEN ? = 'Completed' THEN ? ELSE result_summary END,
                        result_output = CASE WHEN ? = 'Completed' THEN ? ELSE result_output END,
                        last_error = CASE WHEN ? = 'Completed' THEN NULL ELSE ? END,
                        claimed_by = NULL, claimed_session_id = NULL, offered_session_id = NULL,
                        lease_expires_at = NULL, updated_at = CURRENT_TIMESTAMP
                    WHERE task_id = ? AND claimed_by = ? AND status IN ('Claimed', 'Running')
                      AND (claimed_session_id IS NULL OR claimed_session_id = ?)
                    """,
                    (
                        status, status, summary, status,
                        (result_output or "")[:50000], status, summary, task_id, agent_id, session_id,
                    ),
                )
                if result.rowcount != 1:
                    return {"ok": False, "reason": "TASK_FINISH_REJECTED"}
                self._record_agent_task_event(
                    conn, task_id, event_type, agent_id, summary, {"retryable": retryable, "status": status},
                )
            return {"ok": True, "task": self.get_agent_task(task_id)}
        finally:
            if self.db_path != ":memory:": conn.close()

    def enqueue_agent_task(
        self,
        task_id: str,
        title: str,
        task_type: str,
        *,
        risk_level: str = "low_risk",
        required_score: Optional[float] = None,
        details: Optional[Dict[str, Any]] = None,
        status: str = "Queued",
    ) -> bool:
        """Persists a task that can be assigned through capability gating."""
        normalized_risk = self._normalize_risk_level(risk_level)
        approval_status = "Pending" if normalized_risk in {"high_risk", "critical"} else "NotRequired"
        minimum = TASK_RISK_REQUIRED_SCORE[normalized_risk]
        score = minimum if required_score is None else max(minimum, min(1.0, float(required_score)))
        conn = self._get_connection()
        try:
            with conn:
                conn.execute(
                    '''
                    INSERT INTO agent_tasks (
                        task_id, title, task_type, risk_level, required_score,
                        details, status, approval_status
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(task_id) DO NOTHING
                    ''',
                    (
                        task_id,
                        title,
                        task_type,
                        normalized_risk,
                        score,
                        json.dumps(details or {}, sort_keys=True),
                        status,
                        approval_status,
                    ),
                )
            return True
        except Exception as e:
            print(f"Ledger Error (AgentTask): {e}")
            return False
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_agent_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Returns a queued or assigned agent task."""
        tasks = self.get_agent_tasks(task_id=task_id, limit=1)
        return tasks[0] if tasks else None

    def get_agent_tasks(
        self,
        *,
        task_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Retrieves agent task records."""
        conn = self._get_connection()
        try:
            conditions, params = [], []
            if task_id:
                conditions.append("task_id = ?")
                params.append(task_id)
            if status:
                conditions.append("status = ?")
                params.append(status)
            where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
            cursor = conn.execute(
                "SELECT task_id, entity_id, workspace_id, requested_by, idempotency_key, "
                "title, task_type, risk_level, required_score, details, status, approval_status, "
                "action_contract_ref, assigned_agent_id, assignment_rationale, claimed_by, "
                "lease_expires_at, last_heartbeat_at, attempt_count, last_error, result_summary, result_output, "
                f"created_at, updated_at, claimed_session_id, offered_session_id FROM agent_tasks {where} "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                params + [limit],
            )
            return [self._task_row_to_dict(row) for row in cursor.fetchall()]
        finally:
            if self.db_path != ":memory:": conn.close()

    def assign_agent_task(self, task_id: str, agent_id: str) -> Dict[str, Any]:
        """Assign queued, unclaimed work when the capability gate clears.

        Assignment is deliberately a pre-lease transition.  A dispatcher owns
        a task once it has claimed it, and terminal task records are immutable
        evidence; neither may be silently reassigned.
        """
        task = self.get_agent_task(task_id)
        agent = self.get_agent(agent_id)
        if not task:
            return {"ok": False, "reason": "TASK_NOT_FOUND", "task_id": task_id}
        if not agent:
            return {"ok": False, "reason": "AGENT_NOT_REGISTERED", "agent_id": agent_id}
        if task["status"] != "Queued" or task.get("claimed_by"):
            return {
                "ok": False,
                "reason": "TASK_NOT_ASSIGNABLE",
                "task": task,
            }

        decision = self.evaluate_agent_assignment(agent, task)
        if not decision["ok"]:
            if decision.get("serious_conflict"):
                self.record_conflict(
                    f"agent-assignment:{task_id}:{agent_id}",
                    "Entigram_Agent_Task",
                    json.dumps({"agent": agent, "task": task, "decision": decision}, sort_keys=True),
                    json.dumps([agent_id, "EntigramBroker"], sort_keys=True),
                )
            return decision

        conn = self._get_connection()
        try:
            with conn:
                result = conn.execute(
                    '''
                    UPDATE agent_tasks
                    SET status = 'Assigned',
                        assigned_agent_id = ?,
                        assignment_rationale = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE task_id = ? AND status = 'Queued' AND claimed_by IS NULL
                    ''',
                    (agent_id, decision["rationale"], task_id),
                )
                if result.rowcount != 1:
                    return {"ok": False, "reason": "TASK_NOT_ASSIGNABLE", "task": self.get_agent_task(task_id)}
                self._record_agent_task_event(
                    conn, task_id, "assigned", agent_id, decision["rationale"], {}
                )
            decision.update({"task_id": task_id, "agent_id": agent_id, "status": "Assigned"})
            return decision
        except Exception as e:
            return {"ok": False, "reason": "ASSIGNMENT_WRITE_FAILED", "details": str(e)}
        finally:
            if self.db_path != ":memory:": conn.close()

    def evaluate_agent_assignment(self, agent: Dict[str, Any], task: Dict[str, Any]) -> Dict[str, Any]:
        """Evaluates whether an agent may receive a task without mutating state."""
        task_type = task["task_type"]
        risk_level = self._normalize_risk_level(task["risk_level"])
        restricted = set(agent.get("restricted_task_classes") or [])
        allowed = set(agent.get("allowed_task_classes") or [])
        capability_scores = agent.get("capability_scores") or {}
        score = float(capability_scores.get(task_type, agent.get("reliability_score", 0.0)))
        required = max(float(task.get("required_score", 0.0)), TASK_RISK_REQUIRED_SCORE[risk_level])

        if task_type in restricted or risk_level in restricted:
            return {
                "ok": False,
                "reason": "TASK_CLASS_RESTRICTED",
                "score": score,
                "required_score": required,
                "serious_conflict": risk_level in {"high_risk", "critical"},
                "rationale": f"{agent['agent_id']} is restricted from {task_type}/{risk_level}.",
            }
        if allowed and "*" not in allowed and task_type not in allowed and risk_level not in allowed:
            return {
                "ok": False,
                "reason": "TASK_CLASS_NOT_ALLOWED",
                "score": score,
                "required_score": required,
                "serious_conflict": risk_level in {"high_risk", "critical"},
                "rationale": f"{agent['agent_id']} is not allow-listed for {task_type}/{risk_level}.",
            }
        if score < required:
            return {
                "ok": False,
                "reason": "CAPABILITY_SCORE_TOO_LOW",
                "score": score,
                "required_score": required,
                "serious_conflict": risk_level in {"high_risk", "critical"},
                "rationale": (
                    f"{agent['agent_id']} scored {score:.2f} for {task_type}; "
                    f"{risk_level} requires {required:.2f}."
                ),
            }
        return {
            "ok": True,
            "reason": "ASSIGNMENT_ALLOWED",
            "score": score,
            "required_score": required,
            "serious_conflict": False,
            "rationale": (
                f"{agent['agent_id']} scored {score:.2f} for {task_type}; "
                f"{risk_level} requires {required:.2f}."
            ),
        }

    def record_agent_hibernation(
        self,
        agent_id: str,
        *,
        hibernate_id: Optional[str] = None,
        run_id: Optional[str] = None,
        status: str = "Hibernated",
        token_threshold: Optional[int] = None,
        remaining_tokens: Optional[int] = None,
        refresh_window_end: Optional[str] = None,
        resume_after: Optional[str] = None,
        checkpoint_summary: Optional[str] = None,
        next_action: Optional[str] = None,
        pending_task_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Persists a durable hibernation checkpoint for external resume scheduling."""
        hibernate_id = hibernate_id or f"hib-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"
        conn = self._get_connection()
        try:
            with conn:
                conn.execute(
                    '''
                    INSERT INTO agent_hibernations (
                        hibernate_id, agent_id, run_id, status, token_threshold,
                        remaining_tokens, refresh_window_end, resume_after,
                        checkpoint_summary, next_action, pending_task_ids
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(hibernate_id) DO UPDATE SET
                        agent_id=excluded.agent_id,
                        run_id=excluded.run_id,
                        status=excluded.status,
                        token_threshold=excluded.token_threshold,
                        remaining_tokens=excluded.remaining_tokens,
                        refresh_window_end=excluded.refresh_window_end,
                        resume_after=excluded.resume_after,
                        checkpoint_summary=excluded.checkpoint_summary,
                        next_action=excluded.next_action,
                        pending_task_ids=excluded.pending_task_ids
                    ''',
                    (
                        hibernate_id,
                        agent_id,
                        run_id,
                        status,
                        token_threshold,
                        remaining_tokens,
                        refresh_window_end,
                        resume_after,
                        checkpoint_summary,
                        next_action,
                        json.dumps(pending_task_ids or [], sort_keys=True),
                    ),
                )
            plan = self.get_hibernation(hibernate_id)
            return plan or {"hibernate_id": hibernate_id, "agent_id": agent_id, "status": status}
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_hibernation(self, hibernate_id: str) -> Optional[Dict[str, Any]]:
        """Returns one hibernation checkpoint by ID."""
        plans = self.get_hibernations(hibernate_id=hibernate_id, limit=1)
        return plans[0] if plans else None

    def get_hibernations(
        self,
        *,
        hibernate_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Retrieves hibernation checkpoints."""
        conn = self._get_connection()
        try:
            conditions, params = [], []
            if hibernate_id:
                conditions.append("hibernate_id = ?")
                params.append(hibernate_id)
            if agent_id:
                conditions.append("agent_id = ?")
                params.append(agent_id)
            if status:
                conditions.append("status = ?")
                params.append(status)
            where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
            cursor = conn.execute(
                "SELECT hibernate_id, agent_id, run_id, status, token_threshold, "
                "remaining_tokens, refresh_window_end, resume_after, checkpoint_summary, "
                f"next_action, pending_task_ids, created_at, resumed_at FROM agent_hibernations {where} "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                params + [limit],
            )
            return [self._hibernation_row_to_dict(row) for row in cursor.fetchall()]
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_resume_plan(self, agent_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Returns the latest hibernated checkpoint ready for an external scheduler to resume."""
        conn = self._get_connection()
        try:
            conditions = ["status IN ('PreparingHibernate', 'Hibernated', 'ResumeReady')"]
            params: List[Any] = []
            if agent_id:
                conditions.append("agent_id = ?")
                params.append(agent_id)
            cursor = conn.execute(
                "SELECT hibernate_id, agent_id, run_id, status, token_threshold, "
                "remaining_tokens, refresh_window_end, resume_after, checkpoint_summary, "
                "next_action, pending_task_ids, created_at, resumed_at FROM agent_hibernations "
                f"WHERE {' AND '.join(conditions)} ORDER BY created_at DESC, id DESC LIMIT 1",
                params,
            )
            row = cursor.fetchone()
            return self._hibernation_row_to_dict(row) if row else None
        finally:
            if self.db_path != ":memory:": conn.close()

    def mark_hibernation_resumed(self, hibernate_id: str) -> bool:
        """Marks a hibernation checkpoint as resumed."""
        conn = self._get_connection()
        try:
            with conn:
                cursor = conn.execute(
                    "UPDATE agent_hibernations SET status = 'Resumed', resumed_at = CURRENT_TIMESTAMP "
                    "WHERE hibernate_id = ?",
                    (hibernate_id,),
                )
            return cursor.rowcount > 0
        finally:
            if self.db_path != ":memory:": conn.close()

    def _normalize_risk_level(self, risk_level: str) -> str:
        normalized = (risk_level or "low_risk").strip().lower().replace("-", "_")
        if normalized not in TASK_RISK_REQUIRED_SCORE:
            raise ValueError(f"Unknown task risk level: {risk_level}")
        return normalized

    def _agent_row_to_dict(self, row) -> Dict[str, Any]:
        return {
            "agent_id": row[0],
            "agent_class": row[1],
            "provider": row[2],
            "model": row[3],
            "reliability_score": row[4],
            "capability_scores": json.loads(row[5] or "{}"),
            "allowed_task_classes": json.loads(row[6] or "[]"),
            "restricted_task_classes": json.loads(row[7] or "[]"),
            "last_workspace_seen": row[8],
            "failure_history": json.loads(row[9] or "[]"),
            "successful_handoffs": row[10],
            "notes": row[11],
            "created_at": row[12],
            "updated_at": row[13],
        }

    def _task_row_to_dict(self, row) -> Dict[str, Any]:
        return {
            "task_id": row[0],
            "entity_id": row[1],
            "workspace_id": row[2],
            "requested_by": row[3],
            "idempotency_key": row[4],
            "title": row[5],
            "task_type": row[6],
            "risk_level": row[7],
            "required_score": row[8],
            "details": json.loads(row[9] or "{}"),
            "status": row[10],
            "approval_status": row[11],
            "action_contract_ref": row[12],
            "assigned_agent_id": row[13],
            "assignment_rationale": row[14],
            "claimed_by": row[15],
            "lease_expires_at": row[16],
            "last_heartbeat_at": row[17],
            "attempt_count": row[18],
            "last_error": row[19],
            "result_summary": row[20],
            "result_output": row[21],
            "created_at": row[22],
            "updated_at": row[23],
            "claimed_session_id": row[24],
            "offered_session_id": row[25],
        }

    def _hibernation_row_to_dict(self, row) -> Dict[str, Any]:
        return {
            "hibernate_id": row[0],
            "agent_id": row[1],
            "run_id": row[2],
            "status": row[3],
            "token_threshold": row[4],
            "remaining_tokens": row[5],
            "refresh_window_end": row[6],
            "resume_after": row[7],
            "checkpoint_summary": row[8],
            "next_action": row[9],
            "pending_task_ids": json.loads(row[10] or "[]"),
            "created_at": row[11],
            "resumed_at": row[12],
        }

    def record_delivery_snapshot(
        self,
        snapshot_id: str,
        expectation_count: int,
        missing_proof_count: int,
        *,
        schema_hash: Optional[str] = None,
        agent_id: Optional[str] = None,
        warden_status: Optional[str] = None,
        evidence_ids: Optional[List[int]] = None,
        artifact_ids: Optional[List[int]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Persists a frozen delivery snapshot for drift detection."""
        conn = self._get_connection()
        try:
            with conn:
                expected = (metadata or {}).get("safety_evidence_digest")
                if expected:
                    from entigram.governance.outcomes import fingerprint
                    conn.execute("BEGIN IMMEDIATE")
                    if fingerprint(self._safety_state(conn)) != expected:
                        return False
                conn.execute('''
                    INSERT INTO delivery_snapshots
                        (snapshot_id, expectation_count, missing_proof_count, schema_hash,
                         agent_id, warden_status, evidence_ids, artifact_ids, metadata)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(snapshot_id) DO UPDATE SET
                        expectation_count=excluded.expectation_count,
                        missing_proof_count=excluded.missing_proof_count,
                        schema_hash=excluded.schema_hash,
                        agent_id=excluded.agent_id,
                        warden_status=excluded.warden_status,
                        evidence_ids=excluded.evidence_ids,
                        artifact_ids=excluded.artifact_ids,
                        metadata=excluded.metadata,
                        snapped_at=CURRENT_TIMESTAMP
                ''', (
                    snapshot_id, expectation_count, missing_proof_count, schema_hash,
                    agent_id, warden_status,
                    json.dumps(evidence_ids or []),
                    json.dumps(artifact_ids or []),
                    json.dumps(metadata or {}),
                ))
            return True
        except Exception as e:
            print(f"Ledger Error (DeliverySnapshot): {e}")
            return False
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_latest_snapshot(self) -> Optional[Dict[str, Any]]:
        """Returns the most recent delivery snapshot."""
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                "SELECT snapshot_id, expectation_count, missing_proof_count, schema_hash, "
                "agent_id, warden_status, evidence_ids, artifact_ids, metadata, snapped_at "
                "FROM delivery_snapshots ORDER BY snapped_at DESC, id DESC LIMIT 1"
            )
            row = cursor.fetchone()
            if not row:
                return None
            return {
                "snapshot_id": row[0], "expectation_count": row[1],
                "missing_proof_count": row[2], "schema_hash": row[3],
                "agent_id": row[4], "warden_status": row[5],
                "evidence_ids": json.loads(row[6] or "[]"),
                "artifact_ids": json.loads(row[7] or "[]"),
                "metadata": json.loads(row[8] or "{}"),
                "snapped_at": row[9],
            }
        finally:
            if self.db_path != ":memory:": conn.close()

    def record_delivery_artifact(
        self,
        path: str,
        *,
        artifact_role: Optional[str] = None,
        sha256: Optional[str] = None,
        size_bytes: Optional[int] = None,
        content_type: Optional[str] = None,
        source_ref: Optional[str] = None,
    ) -> Optional[int]:
        """Persists a local artifact reference captured for a delivery."""
        conn = self._get_connection()
        try:
            with conn:
                conn.execute('''
                    INSERT INTO delivery_artifacts
                        (path, artifact_role, sha256, size_bytes, content_type, source_ref)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(path, artifact_role, sha256) DO UPDATE SET
                        size_bytes=excluded.size_bytes,
                        content_type=excluded.content_type,
                        source_ref=excluded.source_ref,
                        captured_at=CURRENT_TIMESTAMP
                ''', (path, artifact_role, sha256, size_bytes, content_type, source_ref))
                cursor = conn.execute(
                    "SELECT id FROM delivery_artifacts "
                    "WHERE path = ? AND COALESCE(artifact_role, '') = COALESCE(?, '') "
                    "AND COALESCE(sha256, '') = COALESCE(?, '') "
                    "ORDER BY id DESC LIMIT 1",
                    (path, artifact_role, sha256),
                )
                row = cursor.fetchone()
                return row[0] if row else None
        except Exception as e:
            print(f"Ledger Error (DeliveryArtifact): {e}")
            return None
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_delivery_artifacts(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Returns recently captured delivery artifacts."""
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                "SELECT id, path, artifact_role, sha256, size_bytes, content_type, "
                "source_ref, captured_at FROM delivery_artifacts "
                "ORDER BY captured_at DESC, id DESC LIMIT ?",
                (limit,),
            )
            return [
                {
                    "id": r[0],
                    "path": r[1],
                    "artifact_role": r[2],
                    "sha256": r[3],
                    "size_bytes": r[4],
                    "content_type": r[5],
                    "source_ref": r[6],
                    "captured_at": r[7],
                }
                for r in cursor.fetchall()
            ]
        finally:
            if self.db_path != ":memory:": conn.close()

    def get_delivery_artifacts_by_ids(self, artifact_ids: List[int]) -> List[Dict[str, Any]]:
        """Returns delivery artifacts by snapshot-stored row IDs."""
        if not artifact_ids:
            return []
        conn = self._get_connection()
        try:
            placeholders = ",".join("?" for _ in artifact_ids)
            cursor = conn.execute(
                "SELECT id, path, artifact_role, sha256, size_bytes, content_type, "
                f"source_ref, captured_at FROM delivery_artifacts WHERE id IN ({placeholders})",
                artifact_ids,
            )
            rows = {
                r[0]: {
                    "id": r[0],
                    "path": r[1],
                    "artifact_role": r[2],
                    "sha256": r[3],
                    "size_bytes": r[4],
                    "content_type": r[5],
                    "source_ref": r[6],
                    "captured_at": r[7],
                }
                for r in cursor.fetchall()
            }
            return [rows[artifact_id] for artifact_id in artifact_ids if artifact_id in rows]
        finally:
            if self.db_path != ":memory:": conn.close()

    def sync_with_cloud(self, endpoint: str, token: str) -> bool:
        """
        Refuse cloud synchronization until the managed protocol is implemented.

        Previous versions printed a successful upload without performing any
        network operation, which could cause operators to mistake local data for
        a cloud backup.
        """
        resolutions = self.get_all_resolutions()
        conflicts = self.get_pending_conflicts()
        print("❌ [ENTIGRAM CLOUD] Sync is not implemented; no data was uploaded.")
        print(f"   Endpoint requested: {endpoint}")
        print(f"   Local-only state: {len(resolutions)} resolution(s), {len(conflicts)} conflict(s).")
        return False
