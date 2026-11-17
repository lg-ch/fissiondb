#!/usr/bin/env python3
"""Aggregate immutable static-cascade runs, retaining failed equivalence checks.

Reads JSON/JSONL files emitted by static_run.py. No index or payload is modified.
The default naming is final-{native-original,native-fresh,cascade512,cascade256}
followed by -a/-b. A --run LABEL=STEM option can replace those names.
"""
import argparse
import gzip
import hashlib
import json
import math
from pathlib import Path

import numpy as np


DEFAULT_RUNS = {
    "native-original": "final-native-original",
    "native-fresh": "final-native-fresh",
    "cascade512": "final-cascade512",
    "cascade256": "final-cascade256",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def load_rows(path):
    if path.exists():
        with path.open() as stream:
            return [json.loads(line) for line in stream if line.strip()]
    compressed = path.with_suffix(path.suffix + ".gz")
    with gzip.open(compressed, "rt") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def key(row):
    return row["query"], row["probes"], row["pool"], row["rerank"]


def reference_key(row):
    return row["query"], row["probes"], None, row["rerank"]


def group_key(row):
    return row["probes"], row["pool"], row["rerank"]


def memory_snapshot(value):
    """Keep observed byte counts; absent counters remain absent, never zero."""
    names = ("rss_bytes", "maxrss_bytes", "memory.current", "memory.peak",
             "memory.max", "memory.swap.max", "memory.events", "memory.stat")
    result = {}
    for name in names:
        if name not in value:
            continue
        item = value[name]
        if name in ("memory.events", "memory.stat"):
            result[name] = {k: int(v) for k, v in
                            (line.split() for line in item.splitlines())}
        else:
            result[name] = int(item) if str(item).isdigit() else item
    return result


def aggregate_rows(rows, mode):
    fields = set(rows[0]["stats"])
    require(all(set(r["stats"]) == fields for r in rows), "Inconsistent stats fields")
    stats = {name: float(np.mean([r["stats"][name] for r in rows]))
             for name in sorted(fields)}
    if mode == "native" and stats.get("owned_bytes") == 0:
        stats["owned_bytes"] = None  # The native adapter does not expose this allocation.
    return {
        "searches": len(rows),
        "distinct_queries": len({r["query"] for r in rows}),
        "recall_at_10": float(np.mean([r["recall"] for r in rows])),
        "p50_ms": float(np.median([r["ms"] for r in rows])),
        "p95_ms": float(np.percentile([r["ms"] for r in rows], 95)),
        "mean_ms": float(np.mean([r["ms"] for r in rows])),
        "mean_physical_read_bytes": float(np.mean([r["physical_read_bytes"] for r in rows])),
        "mean_eviction_ms_excluded": float(np.mean([r["eviction_ms_excluded"] for r in rows])),
        "mean_stats": stats,
    }


def compare(rows, reference):
    result = {name: [] for name in ("ranked_ids_differ", "id_sets_differ",
              "per_id_scores_differ", "recall_losses", "recall_gains",
              "scanned_candidates_differ", "submitted_code_bytes_differ")}
    for row in rows:
        ref = reference[reference_key(row)]
        qi = row["query"]
        if row["ids"] != ref["ids"]:
            result["ranked_ids_differ"].append(qi)
        if set(row["ids"]) != set(ref["ids"]):
            result["id_sets_differ"].append(qi)
        if dict(zip(row["ids"], row["scores"])) != dict(zip(ref["ids"], ref["scores"])):
            result["per_id_scores_differ"].append(qi)
        if row["recall"] < ref["recall"]:
            result["recall_losses"].append(qi)
        if row["recall"] > ref["recall"]:
            result["recall_gains"].append(qi)
        if row["stats"]["stage1_scored"] != ref["stats"]["stage1_scored"]:
            result["scanned_candidates_differ"].append(qi)
        if row["stats"]["stage1_bytes"] != ref["stats"]["stage1_bytes"]:
            result["submitted_code_bytes_differ"].append(qi)
    return result


def summarize(directory, runs, repeats, expected_count, memory_cap=None, workload=None):
    require("native-original" in runs and "native-fresh" in runs,
            "Both native controls are required")
    result = {
        "status": "verified", "failures": [], "runs": {}, "configurations": {},
        "notes": [
            "Historical query panel; this is not previously unseen validation.",
            "Opening, native context preparation and base eviction are excluded from query latency.",
            "Phase RSS snapshots and cgroup peaks are distinct measurements. Peaks may cover earlier phases in the same cgroup.",
            "Native owned_bytes=null means unreported, not zero RAM.",
            "File-placement controls do not isolate all code-path differences between native and cascade.",
        ],
    }
    reports, all_rows = {}, {}
    workload_data = np.load(workload, allow_pickle=False) if workload else None
    workload_hash = hashlib.sha256(workload.read_bytes()).hexdigest() if workload else None
    baseline_cfg = None
    baseline_workload_hash = None
    observed_caps = set()
    for label, stem in runs.items():
        reports[label], all_rows[label] = [], []
        for rep in repeats:
            name = f"{stem}-{rep}"
            report = json.loads((directory / f"{name}.json").read_text())
            rows = load_rows(directory / f"{name}.jsonl")
            cfg = report["configuration"]
            require(report.get("source_unchanged") is True, f"{name}: source not verified")
            require(cfg["count"] == expected_count, f"{name}: unexpected query count")
            require(cfg["phase"] == "query", f"{name}: not a query report")
            invariant = {k: cfg[k] for k in ("index", "base", "cpu", "split", "start",
                         "count", "order_seed", "rerank")}
            invariant["probes"] = sorted(cfg["probes"])
            if baseline_cfg is None:
                baseline_cfg, baseline_workload_hash = invariant, report["workload_sha256"]
            require(invariant == baseline_cfg, f"{name}: protocol differs from native control")
            require(report["workload_sha256"] == baseline_workload_hash,
                    f"{name}: workload hash differs")
            if workload_hash:
                require(report["workload_sha256"] == workload_hash, f"{name}: supplied workload differs")
            expected_pools = [None] if cfg["mode"] == "native" else cfg["pools"]
            groups = {(probe, pool, cfg["rerank"]) for probe in cfg["probes"]
                      for pool in expected_pools}
            require(len(rows) == len(groups) * expected_count, f"{name}: incomplete rows")
            require(len({key(r) for r in rows}) == len(rows), f"{name}: duplicate query rows")
            require({group_key(r) for r in rows} == groups, f"{name}: unexpected configurations")
            query_sets = [{r["query"] for r in rows if group_key(r) == group} for group in groups]
            require(all(len(qs) == expected_count and qs == query_sets[0] for qs in query_sets),
                    f"{name}: inconsistent query panels")
            if workload_data is not None:
                expected_queries = np.flatnonzero(workload_data["partitions"] == cfg["split"])
                expected_queries = set(map(int, expected_queries[cfg["start"]:cfg["start"] + expected_count]))
                require(query_sets[0] == expected_queries, f"{name}: incorrect query split")
            for row in rows:
                require(row["mode"] == cfg["mode"] and row["bits"] == cfg["bits"],
                        f"{name}: inconsistent row metadata")
                require(len(row["ids"]) == len(set(row["ids"])) == len(row["scores"]) == 10,
                        f"{name}: invalid top10")
                require(all(math.isfinite(v) for v in row["scores"]), f"{name}: non-finite score")
                require(math.isfinite(row["ms"]) and row["ms"] >= 0 and
                        0 <= row["recall"] <= 1, f"{name}: invalid measurement")
                if workload_data is not None:
                    expected_recall = len(set(row["ids"]) & set(map(int, workload_data["ids"][row["query"], :10]))) / 10
                    require(row["recall"] == expected_recall, f"{name}: incorrect recall")
            resources = {
                phase: memory_snapshot(report[phase])
                for phase in ("before_open", "after_open", "after_close")
            }
            phase_summaries = []
            require({(p["probes"], p["pool"], cfg["rerank"]) for p in report["results"]} == groups,
                    f"{name}: phase summary missing")
            for phase in report["results"]:
                memory = memory_snapshot(phase["resources"])
                resources[f"probes={phase['probes']},pool={phase['pool']}"] = memory
                phase_summaries.append({k: v for k, v in phase.items() if k != "resources"})
            for phase, memory in resources.items():
                if "memory.max" in memory:
                    cap = memory["memory.max"]
                    observed_caps.add(cap)
                    require(isinstance(cap, int), f"{name}/{phase}: memory is not capped")
                    if memory_cap is not None:
                        require(cap == memory_cap, f"{name}/{phase}: incorrect memory cap")
                    require(memory.get("memory.swap.max") == 0, f"{name}/{phase}: swap not disabled")
                events = memory.get("memory.events", {})
                require("oom" in events and "oom_kill" in events,
                        f"{name}/{phase}: missing OOM counters")
                require(events["oom"] == events["oom_kill"] == 0,
                        f"{name}/{phase}: OOM recorded")
            progress_path = directory / f"progress-{name}.json"
            if progress_path.exists():
                progress = json.loads(progress_path.read_text())
                require(progress.get("phase") == "complete" and progress.get("searches") == len(rows),
                        f"{name}: progress is not complete")
            result["runs"][name] = {
                "library_sha256": report["library_sha256"],
                "workload_sha256": report["workload_sha256"],
                "opening_seconds": report["opening_seconds"],
                "configuration": cfg, "resources": resources, "phases": phase_summaries,
            }
            reports[label].append(report)
            all_rows[label].append(rows)
    require(len(observed_caps) == 1, "Missing or inconsistent measured cgroup memory caps")
    result["memory_cap_bytes"] = next(iter(observed_caps))
    result["workload_sha256"] = baseline_workload_hash
    original = reports["native-original"][0]
    require(original["configuration"]["mode"] == "native", "Original control is not native")
    # Index and exact base must retain their identity; the fresh residual has its own path/inode.
    shared_paths = [str(Path(baseline_cfg["index"]) / name)
                    for name in ("meta.txt", "anchors.bin", "offs.bin", "scale.bin", "blocks.bin")]
    shared_paths.append(baseline_cfg["base"])
    for label, passes in reports.items():
        require(len({p["library_sha256"] for p in passes}) == 1, f"{label}: library changed between repeats")
        for report in passes:
            require(all(report["source"][p] == original["source"][p] for p in shared_paths),
                    f"{label}: shared index/base identity changed")
    for rep, fresh in zip(repeats, reports["native-fresh"]):
        require(fresh["configuration"]["mode"] == "native", "Fresh control is not native")
        require(fresh["library_sha256"] == original["library_sha256"],
                f"fresh/{rep}: different native library")
    reference = {key(row): row for row in all_rows["native-original"][0]}
    for label, passes in all_rows.items():
        first = {key(row): row for row in passes[0]}
        for rep, rows in zip(repeats, passes):
            require(set(first) == {key(row) for row in rows}, f"{label}/{rep}: query panel changed")
            changed = [key(row) for row in rows
                       if row["ids"] != first[key(row)]["ids"] or row["scores"] != first[key(row)]["scores"]]
            if changed:
                result["failures"].append({"check": "repeat_identity", "run": f"{label}/{rep}", "queries": changed})
            counters = ("stage1_scored", "stage2_scored", "stage1_bytes", "stage2_bytes", "rerank_reads")
            changed_counters = [key(row) for row in rows if any(
                row["stats"][counter] != first[key(row)]["stats"][counter] for counter in counters)]
            if changed_counters:
                result["failures"].append({"check": "repeat_candidates_and_submitted_bytes",
                                           "run": f"{label}/{rep}", "queries": changed_counters})
        for group in sorted({group_key(r) for r in passes[0]}, key=str):
            rows = [r for p in passes for r in p if group_key(r) == group]
            first_rows = [r for r in passes[0] if group_key(r) == group]
            require(all(reference_key(r) in reference for r in rows), f"{label}: missing native query")
            comparison = compare(first_rows, reference)
            group_name = f"{label}/probes={group[0]}/pool={group[1]}/rerank={group[2]}"
            summary = aggregate_rows(rows, reports[label][0]["configuration"]["mode"])
            summary["comparison_to_native_original"] = comparison
            result["configurations"][group_name] = summary
            if comparison["scanned_candidates_differ"]:
                result["failures"].append({"check": "routing_candidate_count", "configuration": group_name,
                                           "queries": comparison["scanned_candidates_differ"]})
            if label == "native-fresh":
                for check in ("ranked_ids_differ", "per_id_scores_differ", "submitted_code_bytes_differ"):
                    if comparison[check]:
                        result["failures"].append({"check": "native_copy_" + check,
                                                   "configuration": group_name, "queries": comparison[check]})
            if reports[label][0]["configuration"]["mode"] == "cascade" and reports[label][0]["configuration"]["bits"] == 512:
                for check in ("id_sets_differ", "per_id_scores_differ"):
                    if comparison[check]:
                        result["failures"].append({"check": "full512_" + check,
                                                   "configuration": group_name, "queries": comparison[check]})
    result["checks"] = {
        "complete_query_panels": True, "shared_index_and_base_unchanged": True,
        "same_native_library_for_copy_control": True, "no_oom_and_no_swap": True,
        "recall_recomputed_from_workload": workload_data is not None,
    }
    if result["failures"]:
        result["status"] = "equivalence_failure"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run", action="append", default=[], metavar="LABEL=STEM")
    parser.add_argument("--repeats", nargs="+", default=["a", "b"])
    parser.add_argument("--count", type=int, default=600)
    parser.add_argument("--memory-cap", type=int)
    parser.add_argument("--workload", type=Path)
    args = parser.parse_args()
    runs = dict(DEFAULT_RUNS)
    if args.run:
        runs = {}
        for value in args.run:
            label, stem = value.split("=", 1)
            require(label not in runs and Path(stem).name == stem, "Duplicate label or unsafe filename")
            runs[label] = stem
    require(args.count > 0 and len(set(args.repeats)) == len(args.repeats), "Invalid count or repeats")
    require(not args.output.exists(), "Summary output already exists")
    report = summarize(args.directory, runs, args.repeats, args.count, args.memory_cap, args.workload)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x") as stream:
        json.dump(report, stream, indent=2)
        stream.write("\n")
    for label, value in report["configurations"].items():
        print(label, json.dumps({k: value[k] for k in ("recall_at_10", "p50_ms", "p95_ms", "mean_physical_read_bytes")}))
    if report["failures"]:
        raise SystemExit("Equivalence failed; details and measurements retained in output")


if __name__ == "__main__":
    main()
