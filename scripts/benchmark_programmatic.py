#!/usr/bin/env python3
"""Reproducible, credential-free native/programmatic dispatch benchmark.

Actual BPE counts over serialized scripted request traces and measured local SDK
latency. Model boundaries are exercised by a deterministic oracle, not a live
LLM; inference/network RTT projections are explicitly modeled separately.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.metadata
import json
import math
import platform
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from entigram.governance.hydrated_mediator import HydratedPolicyMediator
from entigram.mcp_server import create_mcp_server
from entigram.programmatic import Operation, OperationResult, ProgrammaticExecutor, canonical
from entigram.sqlite_ledger.manager import LedgerManager


class Trace:
    def __init__(self, definitions, batches):
        self.definitions = definitions
        self.messages = [{"role": "user", "content": f"Count pending records across {batches} batches and return only the count."}]
        self.requests, self.responses, self.tool_results = [], [], []

    def ask(self, response):
        self.requests.append(canonical({"tools": self.definitions, "messages": self.messages}))
        self.responses.append(canonical(response))
        self.messages.append({"role": "assistant", "content": response})

    def observe(self, result):
        self.tool_results.append(canonical(result))
        self.messages.append({"role": "tool", "content": result})

    def tokens(self, encode):
        return {"initial_tool_tokens": len(encode(canonical(self.definitions))),
                "input_tokens": sum(len(encode(text)) for text in self.requests),
                "output_tokens": sum(len(encode(text)) for text in self.responses),
                "tool_result_tokens": sum(len(encode(text)) for text in self.tool_results),
                "model_boundaries": len(self.requests)}


def operations(count, rows, counters):
    schema = {"type": "object", "properties": {"batch": {"type": "integer", "minimum": 0}},
              "required": ["batch"], "additionalProperties": False, "x-entigram-repeatable": True}
    def authorize(args):
        counters["admissions"] += 1
        return {"ok": True}
    def read(args):
        counters["calls"] += 1
        batch = args["batch"]
        return OperationResult("success", [{"id": batch*rows+i, "pending": i % 3 == 0,
            "note": " ".join(hashlib.sha256(f"{batch}:{i}:{j}".encode()).hexdigest() for j in range(3))}
            for i in range(rows)])
    ops = [Operation("read_records", "Read paged pending record data for aggregation", schema, read, authorize,
                     read_only=True, repeatable=True)]
    for i in range(count-1):
        ops.append(Operation(f"catalog_operation_{i:04d}", f"Inspect unrelated resource type {i}; preserves its declared object contract.",
                             schema, read, authorize, read_only=True, repeatable=True))
    return ops


def wire_report(report):
    # Timing telemetry varies by trial and is excluded from both model traces.
    return {key: value for key, value in report.items() if key != "metrics"}


async def programmatic_definitions(runtime):
    server = create_mcp_server(surface="programmatic", operation_executor=runtime)
    return [{"type": "function", "function": {"name": tool.name, "description": tool.description,
             "parameters": tool.input_schema}} for tool in await server.list_tools()]


def run_once(mode, *, catalog_size, batches, rows):
    counters = {"calls": 0, "admissions": 0}
    with tempfile.TemporaryDirectory(prefix="etg-program-benchmark-") as directory:
        ledger = LedgerManager(str(Path(directory, "state.db")))
        try:
            ops = operations(catalog_size, rows, counters)
            mediator = HydratedPolicyMediator([], [op.contract() for op in ops])
            runtime = ProgrammaticExecutor(ops, mediator, ledger, scope_id="benchmark-only", scope_is_live=lambda: True)
            definitions = ([{"type": "function", "function": {"name": op.name, "description": op.description,
                              "parameters": op.parameters}} for op in ops] if mode == "native"
                           else asyncio.run(programmatic_definitions(runtime)))
            trace = Trace(definitions, batches)
            # Steady-state local execution + client JSON serialization. Catalog
            # construction, BPE counting and temporary database setup are excluded.
            start = time.perf_counter_ns()
            if mode == "native":
                total, receipt_count = 0, 0
                for i in range(batches):
                    trace.ask({"name": "read_records", "arguments": {"batch": i}})
                    report = runtime.invoke(f"native-{i}", "read_records", {"batch": i})
                    if not report["ok"]:
                        raise RuntimeError(report)
                    trace.observe(wire_report(report))
                    total += sum(row["pending"] for row in report["results"][0])
                    receipt_count += len(ledger.get_programmatic_receipts(f"native-{i}"))
            else:
                trace.ask({"name": "etg_search_operations", "arguments": {"query": "read_records", "detail": "full", "limit": 1}})
                found = runtime.discover("read_records", detail="full", limit=1)
                trace.observe(found)
                source = f'''total = 0
for batch in range({batches}):
    records = ops.read_records(batch=batch)
    for row in records:
        if row["pending"]:
            total = total + 1
emit(total)
'''
                trace.ask({"name": "etg_execute_program", "arguments": {"execution_id": "batch", "program": source}})
                report = runtime.execute("batch", source)
                if not report["ok"]:
                    raise RuntimeError(report)
                total = report["results"][0]
                trace.observe(wire_report(report))
                receipt_count = len(ledger.get_programmatic_receipts("batch"))
            trace.ask({"final_count": total})
            elapsed = (time.perf_counter_ns()-start)/1_000_000
            expected = batches*((rows+2)//3)
            if total != expected or counters != {"calls": batches, "admissions": batches} or receipt_count != batches:
                raise AssertionError("Benchmark modes did not perform identical admitted operations and receipts")
            return {"local_ms": elapsed, "trace": trace, "answer": total, "operations": counters["calls"],
                    "admissions": counters["admissions"], "receipts": receipt_count}
        finally:
            ledger.close()


def benchmark_case(catalog_size, batches, rows, trials, encode):
    results = {}
    # Alternate order to avoid systematically favoring either warmed path.
    samples = {"native": [], "programmatic": []}
    for trial in range(trials):
        order = ("native", "programmatic") if trial % 2 == 0 else ("programmatic", "native")
        for mode in order:
            measured = run_once(mode, catalog_size=catalog_size, batches=batches, rows=rows)
            samples[mode].append(measured["local_ms"])
            if mode not in results:
                results[mode] = {**measured["trace"].tokens(encode),
                    **{key: measured[key] for key in ("answer", "operations", "admissions", "receipts")}}
    for mode in results:
        values = samples[mode]
        results[mode].update(local_latency_ms={"median": round(statistics.median(values), 3),
            "p95": round(sorted(values)[math.ceil(len(values)*.95)-1], 3),
            "samples": [round(value, 3) for value in values]},
            projected_latency_ms={str(rtt): round(statistics.median(values)+results[mode]["model_boundaries"]*rtt, 3)
                                  for rtt in (20, 200, 1000)})
    before = results["native"]["input_tokens"] + results["native"]["output_tokens"]
    after = results["programmatic"]["input_tokens"] + results["programmatic"]["output_tokens"]
    return {"catalog_size": catalog_size, "batches": batches, "rows_per_batch": rows,
            "modes": results, "trace_token_reduction_percent": round(100*(1-after/before), 2)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog-sizes", type=int, nargs="+", default=[8, 128, 1024])
    parser.add_argument("--batches", type=int, default=8)
    parser.add_argument("--rows", type=int, default=40)
    parser.add_argument("--trials", type=int, default=7)
    parser.add_argument("--encoding", default="cl100k_base")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if (not all(1 <= size <= 2500 for size in args.catalog_sizes) or not 1 <= args.batches <= 16
            or not 1 <= args.rows <= 60 or not 3 <= args.trials <= 30):
        parser.error("Use 1–2500 operations, 1–16 batches, 1–60 rows, and 3–30 trials")
    try:
        import tiktoken
    except ImportError:
        parser.error("Install the benchmark extra: pip install '.[benchmark]'")
    encoding = tiktoken.get_encoding(args.encoding)
    report = {"schema_version": 1, "method": {
        "tokenizer": args.encoding, "tokenizer_version": importlib.metadata.version("tiktoken"),
        "token_scope": "Actual BPE over serialized JSON tools/messages/calls, cumulative full-conversation requests; no caching or provider framing discount.",
        "model": "deterministic scripted oracle; model_boundaries are counted driver requests, not live provider invocations",
        "live_model_calls": 0,
        "latency": "Measured steady-state SDK dispatch, admission, durable SQLite receipts, filtering and client JSON serialization. BPE counting and setup excluded.",
        "projection": "projected_latency_ms adds assumed per-model-boundary RTT to measured median; not observed inference latency",
        "scope": "Both modes use identical operation schemas, callbacks, live authorizers and durable journal APIs. No external effects, network transport or model-quality evaluation.",
        "hardware": platform.machine(), "platform": platform.system(), "python": platform.python_version(),
        "trials": args.trials},
        "source_sha256": {name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in
            ("entigram/programmatic.py", "entigram/mcp_server.py", "entigram/sqlite_ledger/manager.py", "scripts/benchmark_programmatic.py")},
        "cases": [benchmark_case(size, args.batches, args.rows, args.trials, encoding.encode) for size in args.catalog_sizes]}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True)+"\n")
    for case in report["cases"]:
        print(f"{case['catalog_size']} operations: {case['trace_token_reduction_percent']}% fewer trace tokens; "
              f"model boundaries {case['modes']['native']['model_boundaries']} -> {case['modes']['programmatic']['model_boundaries']}; "
              f"local medians {case['modes']['native']['local_latency_ms']['median']} -> {case['modes']['programmatic']['local_latency_ms']['median']} ms")
    return report


if __name__ == "__main__":
    main()
