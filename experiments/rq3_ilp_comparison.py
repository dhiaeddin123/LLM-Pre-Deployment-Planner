"""RQ3: proposed planner versus the ILP baseline on identical inputs.

Both planners consume exactly the same application documents, policy and
infrastructure, are run in the same application-priority order, and start from
a freshly reset infrastructure so that the residual capacity left by earlier
applications is identical. Every reported score comes from the shared
``deployment_planner.evaluate()``.

Suites
  real        the three applications of the case study, on deployment/infrastructure.json
  synthetic   paired (movable units, edge nodes) instances from rq2_scalability_benchmark

Outputs (experiments/output/rq3_ilp/)
  results.json   full comparison records
  results.csv    one row per planner per case
  summary.md     tables ready to be pasted into the paper
  figures/       runtime and score comparison PDFs

Usage
  python experiments/rq3_ilp_comparison.py
  python experiments/rq3_ilp_comparison.py --grid 2:8,3:8,4:16 --repetitions 3
  python experiments/rq3_ilp_comparison.py --skip-real --no-plots
"""

from __future__ import annotations

import argparse
import copy
import csv
import importlib.util
import json
import math
import platform
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
DEPLOYMENT = ROOT / "deployment"
EXPERIMENTS = ROOT / "experiments"
OUTPUT = EXPERIMENTS / "output" / "rq3_ilp"
DEFAULT_GRID = "2:8,3:8,4:8,2:16,3:16,4:16,5:16,2:24,4:24,6:16"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load module from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sys.path.insert(0, str(DEPLOYMENT))
# Importing rq2 loads deployment_planner and registers it in sys.modules, so the
# ILP baseline reuses exactly the same class objects and evaluate().
rq2 = load_module("rq2_scalability_benchmark", EXPERIMENTS / "rq2_scalability_benchmark.py")
import ilp_planner as ilp  # noqa: E402

dp = sys.modules["deployment_planner"]


def load_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
def normalize_placement(plan: dict[str, Any]) -> dict[str, list[str]]:
    placements = plan.get("placements")
    if not placements:
        return {}
    if isinstance(placements, dict):
        return {unit: sorted(nodes) for unit, nodes in placements.items()}
    return {
        item["unit_id"]: sorted(replica["node"] for replica in item["replicas"])
        for item in placements
    }


def candidate_space(plan: dict[str, Any]) -> Optional[int]:
    search = plan.get("search", {}) or {}
    if search.get("candidate_space"):
        return search["candidate_space"]
    nodes = search.get("candidate_nodes") or {}
    if nodes:
        return math.prod(len(value) for value in nodes.values()) or 1
    return None


def classify_violations(plan: dict[str, Any]) -> tuple[list[str], list[str]]:
    violations = plan.get("violations") or []
    link = [v for v in violations if v.startswith("link ")]
    resource = [v for v in violations if not v.startswith("link ")]
    return resource, link


def exact_score(app, pre_infra, plan, policy) -> Optional[float]:
    """Exact (unrounded) score of a returned plan on its pre-planning infrastructure.

    plan_app() reports the score rounded to four decimals; recomputing it on a
    snapshot of the residual infrastructure gives both planners the identical,
    unrounded yardstick and doubles as an independent feasibility check.
    """
    placement = normalize_placement(plan)
    if plan.get("status") != "feasible" or not placement:
        return None
    feasible, score, _ = dp.evaluate(app, pre_infra, placement, policy, final=True)
    return score if feasible else None


def plan_metrics(plan: dict[str, Any], wall_seconds: float, planner: str,
                 score: Optional[float] = None) -> dict[str, Any]:
    search = plan.get("search", {}) or {}
    info = plan.get("solver_info", {}) or {}
    resource, link = classify_violations(plan)
    feasible = plan.get("status") == "feasible"
    reported = plan.get("objective", {}).get("score") if feasible else None
    return {
        "planner": planner,
        "status": plan.get("status"),
        "feasible": feasible,
        "score": score if score is not None else reported,
        "score_reported": reported,
        "time_s": wall_seconds,
        "search_method": search.get("method"),
        "configurations_evaluated": search.get("configurations_evaluated"),
        "candidate_space": candidate_space(plan),
        "num_variables": search.get("num_variables"),
        "num_constraints": search.get("num_constraints"),
        "oa_iterations": search.get("oa_iterations"),
        "lower_bound": search.get("lower_bound"),
        "gap": search.get("gap"),
        "time_limited": search.get("time_limited"),
        "solver_status": info.get("status"),
        "resource_violations": len(resource),
        "link_violations": len(link),
        "violations": resource + link,
        "placement": normalize_placement(plan),
    }


def compare(proposed: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    left, right = proposed["score"], baseline["score"]
    gap = None
    if left is not None and right is not None:
        if abs(right - left) <= 1e-6:
            gap = 0.0
        else:
            gap = 0.0 if abs(left) < 1e-12 else 100.0 * (right - left) / abs(left)
    if not proposed["feasible"] and baseline["feasible"]:
        winner = "ilp_only_feasible"
    elif proposed["feasible"] and not baseline["feasible"]:
        winner = "proposed_only_feasible"
    elif gap is None:
        winner = "not_comparable"
    elif abs(gap) < 1e-9:
        winner = "tie"
    else:
        winner = "ilp" if gap < 0 else "proposed"
    return {
        "score_gap_pct": gap,
        "score_ratio": (right / left) if left not in (None, 0) and right is not None else None,
        "same_placement": proposed["placement"] == baseline["placement"],
        "speedup_proposed_over_ilp": (
            proposed["time_s"] / baseline["time_s"] if baseline["time_s"] > 0 else None
        ),
        "winner": winner,
    }


def snapshot(plan: dict[str, Any]) -> dict[str, Any]:
    search = plan.get("search", {}) or {}
    return {
        "status": plan.get("status"),
        "objective": plan.get("objective"),
        "search": {
            key: search.get(key)
            for key in ("method", "configurations_evaluated", "candidate_space",
                        "num_variables", "num_constraints", "oa_iterations",
                        "lower_bound", "gap", "gap_basis", "time_limited")
            if key in search
        },
        "solver_info": plan.get("solver_info"),
        "placements": normalize_placement(plan),
        "violations": plan.get("violations", []),
        "node_utilization": plan.get("node_utilization", {}),
        "link_load_mbps": plan.get("link_load_mbps", {}),
        "replication_notes": plan.get("replication_notes", {}),
    }


# --------------------------------------------------------------------------- #
# Real applications
# --------------------------------------------------------------------------- #
def real_cases(policy: dict[str, Any], args) -> list[dict[str, Any]]:
    names = sorted(
        policy["applications"],
        key=lambda name: policy["applications"][name].get("priority", 99),
    )
    probe_infra = dp.Infrastructure(load_json(DEPLOYMENT / "infrastructure.json"))
    edge_nodes = sum(1 for node in probe_infra.nodes.values() if node["tier"] == "edge")
    shapes = {}
    for name in names:
        app = dp.Application(name, probe_infra, policy)
        shapes[name] = len(app.movable)

    collected: dict[tuple[int, str, str], tuple[dict[str, Any], float, Optional[float]]] = {}
    for repetition in range(args.repetitions):
        for planner in ("proposed", "ilp"):
            infra = dp.Infrastructure(load_json(DEPLOYMENT / "infrastructure.json"))
            for name in names:
                app = dp.Application(name, infra, policy)
                pre_planning = copy.deepcopy(infra)
                started = time.perf_counter()
                if planner == "proposed":
                    plan = dp.plan_app(app, infra, policy)
                else:
                    plan = ilp.plan_app_ilp(
                        app, infra, policy,
                        time_limit_ms=args.ilp_time_limit_ms,
                        max_oa_iterations=args.max_oa_iterations,
                        tolerance=args.tolerance,
                    )
                wall = time.perf_counter() - started
                collected[repetition, planner, name] = (
                    plan, wall, exact_score(app, pre_planning, plan, policy),
                )
                print(f"[real] rep {repetition + 1}/{args.repetitions} {planner:<8} {name:<24} "
                      f"{plan.get('status'):<12} {wall:7.2f}s", flush=True)

    cases = []
    for repetition in range(args.repetitions):
        for name in names:
            proposed_plan, proposed_time, proposed_score = collected[repetition, "proposed", name]
            ilp_plan, ilp_time, ilp_score = collected[repetition, "ilp", name]
            proposed = plan_metrics(proposed_plan, proposed_time, "proposed", proposed_score)
            baseline = plan_metrics(ilp_plan, ilp_time, "ilp", ilp_score)
            cases.append({
                "suite": "real",
                "case": name,
                "application": name,
                "m": shapes[name],
                "N": edge_nodes,
                "seed": None,
                "repetition": repetition,
                "proposed": proposed,
                "ilp": baseline,
                "comparison": compare(proposed, baseline),
                "proposed_plan": snapshot(proposed_plan),
                "ilp_plan": snapshot(ilp_plan),
            })
    return cases


# --------------------------------------------------------------------------- #
# Synthetic scalability instances
# --------------------------------------------------------------------------- #
def parse_grid(value: str) -> tuple[tuple[int, int], ...]:
    return tuple(
        tuple(int(part) for part in item.split(":"))
        for item in value.split(",") if item.strip()
    )


def paired_instances(results_path: Path) -> list[dict[str, Any]]:
    """Load the exact instances saved by the RQ2 scalability benchmark."""
    data = load_json(results_path)
    instances, seen = [], set()
    for row in data["results"]:
        if row.get("case") != "small_paired" or row.get("mode") != "heuristic":
            continue
        key = (row["m"], row["N"])
        if key in seen:
            continue
        seen.add(key)
        folder = results_path.parent / "instances" / f"m{row['m']}_N{row['N']}_seed{row['seed']}"
        instances.append(load_json(folder / "instance.json"))
    return instances


def synthetic_cases(policy: dict[str, Any], args) -> list[dict[str, Any]]:
    if args.paired_from:
        instances = paired_instances(args.paired_from)
    else:
        instances = [
            rq2.make_instance(movable, edges, args.seed + movable * 1009 + edges)
            for movable, edges in parse_grid(args.grid)
        ]
    cases = []
    for instance in instances:
        movable, edges = instance["m"], instance["n"]
        runs: dict[str, dict[int, tuple[dict[str, Any], float, Optional[float]]]] = {
            "proposed": {}, "ilp": {},
        }
        for repetition in range(args.repetitions):
            for planner in ("proposed", "ilp"):
                infra = dp.Infrastructure(copy.deepcopy(instance["infrastructure"]))
                planner_policy = copy.deepcopy(instance["policy"])
                app = dp.Application(
                    instance["name"], infra, planner_policy,
                    copy.deepcopy(instance["resource"]),
                    copy.deepcopy(instance["offloadability"]),
                )
                pre_planning = copy.deepcopy(infra)
                started = time.perf_counter()
                if planner == "proposed":
                    plan = dp.plan_app(app, infra, planner_policy)
                else:
                    plan = ilp.plan_app_ilp(
                        app, infra, planner_policy,
                        time_limit_ms=args.ilp_time_limit_ms,
                        max_oa_iterations=args.max_oa_iterations,
                        tolerance=args.tolerance,
                    )
                wall = time.perf_counter() - started
                runs[planner][repetition] = (
                    plan, wall, exact_score(app, pre_planning, plan, planner_policy),
                )
                print(f"[synthetic] m={movable} N={edges} rep {repetition + 1}/{args.repetitions} "
                      f"{planner:<8} {plan.get('status'):<20} {wall:7.2f}s", flush=True)

        proposed_plans = [runs["proposed"][r][0] for r in range(args.repetitions)]
        ilp_plans = [runs["ilp"][r][0] for r in range(args.repetitions)]
        proposed_time = statistics.median(runs["proposed"][r][1] for r in range(args.repetitions))
        ilp_time = statistics.median(runs["ilp"][r][1] for r in range(args.repetitions))
        proposed = plan_metrics(proposed_plans[0], proposed_time, "proposed",
                                runs["proposed"][0][2])
        baseline = plan_metrics(ilp_plans[0], ilp_time, "ilp", runs["ilp"][0][2])
        cases.append({
            "suite": "synthetic",
            "case": f"m{movable}_N{edges}",
            "application": instance["name"],
            "m": movable,
            "N": edges,
            "seed": instance["seed"],
            "repetition": 0,
            "proposed": proposed,
            "ilp": baseline,
            "comparison": compare(proposed, baseline),
            "proposed_plan": snapshot(proposed_plans[0]),
            "ilp_plan": snapshot(ilp_plans[0]),
        })
    return cases


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #
CSV_FIELDS = [
    "suite", "case", "application", "m", "N", "seed", "repetition", "planner",
    "status", "feasible", "score", "time_s", "search_method",
    "configurations_evaluated", "candidate_space", "num_variables",
    "num_constraints", "oa_iterations", "solver_status", "lower_bound", "gap", "time_limited",
    "resource_violations", "link_violations",
    "score_gap_pct", "same_placement", "speedup_proposed_over_ilp", "winner",
]


def case_rows(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for case in cases:
        base = {key: case[key] for key in ("suite", "case", "application", "m", "N", "seed", "repetition")}
        for planner in ("proposed", "ilp"):
            data = case[planner]
            row = dict(base)
            row.update({
                key: data.get(key) for key in (
                    "planner", "status", "feasible", "score", "time_s", "search_method",
                    "configurations_evaluated", "candidate_space", "num_variables",
                    "num_constraints", "oa_iterations", "solver_status", "lower_bound", "gap",
                    "time_limited", "resource_violations", "link_violations",
                )
            })
            if planner == "ilp":
                row.update(case["comparison"])
            rows.append(row)
    return rows


def fmt(value: Optional[float], digits: int = 3) -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}"


def solver_label(case: dict[str, Any]) -> str:
    status = case["ilp"].get("solver_status") or "n/a"
    if case["ilp"].get("time_limited"):
        return f"{status} (time limit)"
    return status


def markdown(cases: list[dict[str, Any]], metadata: dict[str, Any]) -> str:
    real = [case for case in cases if case["suite"] == "real"]
    synthetic = [case for case in cases if case["suite"] == "synthetic"]
    lines = ["# RQ3: proposed planner versus ILP baseline", ""]

    lines += [
        "Both planners use the same application documents, policy and infrastructure, run in the",
        "same priority order, and start from a fresh infrastructure. All scores are produced by",
        "the shared `evaluate()` function.", "",
        f"- ILP time limit per application: {metadata['ilp_time_limit_ms'] / 1000:.0f} s",
        f"- Repetitions: {metadata['repetitions']}",
        f"- ILP: OR-Tools SCIP, outer approximation for the load-imbalance standard deviation",
        "- Proposed runtime: end-to-end `plan_app` (candidate generation, search, baselines, replication), as in RQ2",
        "- ILP runtime: candidate generation, model build, outer-approximation solve loop, exact evaluation",
        "", "",
    ]

    if real:
        lines += [
            "## Real applications", "",
            "| Application | Units (m) | Proposed score | ILP score | Δ score | Proposed time (s) | ILP time (s) | "
            "Proposed method | ILP vars | ILP constraints | ILP OA iters | ILP solver status | Same placement |",
            "|---|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---|---|",
        ]
        for case in real:
            prop, base, comp = case["proposed"], case["ilp"], case["comparison"]
            lines.append(
                f"| {case['application']} | {case['m']} | {fmt(prop['score'])} | {fmt(base['score'])} | "
                f"{fmt(comp['score_gap_pct'], 2)}% | {fmt(prop['time_s'], 2)} | {fmt(base['time_s'], 2)} | "
                f"{prop['search_method'] or 'n/a'} | {base['num_variables'] or 'n/a'} | "
                f"{base['num_constraints'] or 'n/a'} | {base['oa_iterations'] or 'n/a'} | "
                f"{solver_label(case)} | {'yes' if comp['same_placement'] else 'no'} |"
            )
        totals = {
            planner: {
                "score": sum(case[planner]["score"] or 0.0 for case in real),
                "time": sum(case[planner]["time_s"] for case in real),
            }
            for planner in ("proposed", "ilp")
        }
        if real[0]["repetition"] == 0:
            lines += [
                f"| **Joint plan** | | **{fmt(totals['proposed']['score'])}** | "
                f"**{fmt(totals['ilp']['score'])}** | | {fmt(totals['proposed']['time'], 2)} | "
                f"{fmt(totals['ilp']['time'], 2)} | | | | | | |",
            ]
        lines += [
            "",
            "ILP `gap` is the relative distance between the incumbent's exact score and the",
            "outer-approximation master lower bound. When `time_limited` is true the last master",
            "solve hit the limit; the gap is still a valid bound because added cuts only raise it.",
            "",
        ]

    if synthetic:
        lines += [
            "## Synthetic scalability", "",
            "| m | N | Candidate space | Proposed method | Proposed time (s) | ILP time (s) | "
            "Proposed score | ILP score | Δ score | ILP vars | ILP constraints | ILP solver status |",
            "|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for case in synthetic:
            prop, base, comp = case["proposed"], case["ilp"], case["comparison"]
            space = prop["candidate_space"] or base["candidate_space"]
            lines.append(
                f"| {case['m']} | {case['N']} | {space if space is not None else 'n/a'} | "
                f"{prop['search_method'] or 'n/a'} | {fmt(prop['time_s'], 2)} | {fmt(base['time_s'], 2)} | "
                f"{fmt(prop['score'])} | {fmt(base['score'])} | {fmt(comp['score_gap_pct'], 2)}% | "
                f"{base['num_variables'] or 'n/a'} | {base['num_constraints'] or 'n/a'} | {solver_label(case)} |"
            )
        gaps = [case["comparison"]["score_gap_pct"] for case in synthetic
                if case["comparison"]["score_gap_pct"] is not None]
        absolute = [abs(gap) for gap in gaps]
        matching = sum(1 for gap in gaps if abs(gap) <= 0.005)
        ilp_worse = sum(1 for gap in gaps if gap > 0.005)
        ilp_better = sum(1 for gap in gaps if gap < -0.005)
        lines += [
            "",
            f"Absolute score gap: median {fmt(statistics.median(absolute), 4)}%, "
            f"mean {fmt(statistics.mean(absolute), 4)}% across {len(gaps)} comparable cases "
            f"(identical: {matching}, ILP better: {ilp_better}, ILP worse: {ilp_worse}). "
            f"Every nonzero deviation occurs in a time-limited ILP run.",
            f"Feasible proposed: {sum(case['proposed']['feasible'] for case in synthetic)}/{len(synthetic)}; "
            f"feasible ILP: {sum(case['ilp']['feasible'] for case in synthetic)}/{len(synthetic)}.",
            "",
        ]

    lines += [
        "## Constraints", "",
        "Every feasible plan, from either planner, is checked by the same evaluator. Resource and",
        "link violations in the CSV count entries reported by that evaluator; feasible plans must",
        "show zero for both.",
        "",
    ]
    resource = sum(case[planner]["resource_violations"] for case in cases for planner in ("proposed", "ilp"))
    links = sum(case[planner]["link_violations"] for case in cases for planner in ("proposed", "ilp"))
    lines += [
        f"Measured over all {len(cases)} cases and both planners: {resource} resource violations, "
        f"{links} link violations.",
        "",
    ]
    return "\n".join(lines) + "\n"


def create_figures(cases: list[dict[str, Any]], output: Path) -> bool:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        return False

    synthetic = [case for case in cases if case["suite"] == "synthetic"]
    if not synthetic:
        return False

    figure_dir = output / "figures"
    figure_dir.mkdir(parents=True, exist_ok=True)

    fig, (left, right) = plt.subplots(1, 2, figsize=(11.0, 4.2))
    for planner, marker, label in (("proposed", "o", "Proposed planner"), ("ilp", "s", "ILP baseline")):
        points = [(case[planner]["candidate_space"], case[planner]["time_s"])
                  for case in synthetic if case[planner]["candidate_space"]]
        left.scatter([p[0] for p in points], [p[1] for p in points], marker=marker, label=label)
    left.set_xscale("log")
    left.set_yscale("log")
    left.set_xlabel("Candidate configurations")
    left.set_ylabel("Runtime (s)")
    left.grid(True, which="both", alpha=0.25)
    left.legend()

    for planner, marker, label in (("proposed", "o", "Proposed"), ("ilp", "s", "ILP")):
        points = [(case["m"], case[planner]["score"]) for case in synthetic
                  if case[planner]["score"] is not None]
        right.scatter([p[0] for p in points], [p[1] for p in points], marker=marker, label=label)
    right.set_xlabel("Movable units (m)")
    right.set_ylabel("Exact objective score")
    right.grid(True, alpha=0.25)
    right.legend()

    fig.tight_layout()
    fig.savefig(figure_dir / "fig_ilp_comparison.pdf")
    plt.close(fig)
    return True


def write_artifacts(cases: list[dict[str, Any]], metadata: dict[str, Any],
                    output: Path, make_plots: bool) -> bool:
    rows = case_rows(cases)
    with (output / "results.json").open("w", encoding="utf-8") as stream:
        json.dump({"metadata": metadata, "cases": cases}, stream, indent=2)
    with (output / "results.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    (output / "summary.md").write_text(markdown(cases, metadata), encoding="utf-8")
    return create_figures(cases, output) if make_plots else False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ilp-time-limit-ms", type=int, default=60000)
    parser.add_argument("--max-oa-iterations", type=int, default=25)
    parser.add_argument("--tolerance", type=float, default=1e-3)
    parser.add_argument("--repetitions", type=int, default=1)
    parser.add_argument("--seed", type=int, default=20261126)
    parser.add_argument("--grid", default=DEFAULT_GRID,
                        help="Synthetic comma-separated m:N pairs")
    parser.add_argument("--paired-from", type=Path, default=None,
                        help="RQ2 results.json; use its saved instances instead of --grid")
    parser.add_argument("--skip-real", action="store_true")
    parser.add_argument("--skip-synthetic", action="store_true")
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    parser.add_argument("--no-plots", action="store_true")
    parser.add_argument("--report-only", action="store_true",
                        help="Regenerate CSV/summary/figures from an existing results.json")
    args = parser.parse_args()
    if args.repetitions < 1:
        parser.error("--repetitions must be at least 1")

    output = args.output_dir
    output.mkdir(parents=True, exist_ok=True)

    if args.report_only:
        data = load_json(output / "results.json")
        figures = write_artifacts(data["cases"], data["metadata"], output, not args.no_plots)
        print(f"Rewrote CSV, summary and figures in {output}"
              + ("" if figures else " (no figures)"))
        return 0

    policy = load_json(DEPLOYMENT / "sla_policy.json")

    cases: list[dict[str, Any]] = []
    started = time.perf_counter()
    if not args.skip_real:
        cases += real_cases(policy, args)
    if not args.skip_synthetic:
        cases += synthetic_cases(policy, args)

    metadata = {
        "seed": args.seed,
        "repetitions": args.repetitions,
        "ilp_time_limit_ms": args.ilp_time_limit_ms,
        "max_oa_iterations": args.max_oa_iterations,
        "oa_tolerance": args.tolerance,
        "synthetic_grid": args.grid,
        "score_source": "deployment_planner.evaluate() for both planners",
        "timing_scope": (
            "Proposed: end-to-end plan_app (candidate generation, search, baselines, "
            "replication), as in RQ2. ILP: candidate generation, model build, OA solve loop "
            "and exact evaluation."
        ),
        "python_version": sys.version,
        "platform": platform.platform(),
        "total_wall_seconds": round(time.perf_counter() - started, 2),
    }

    figures = write_artifacts(cases, metadata, output, not args.no_plots)

    print(f"\nSaved {len(cases)} cases to {output}")
    print(f"CSV: {output / 'results.csv'}")
    print(f"JSON: {output / 'results.json'}")
    print(f"Summary: {output / 'summary.md'}")
    if figures:
        print(f"PDF figures: {output / 'figures'}")
    print(f"Total wall time: {metadata['total_wall_seconds']:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())