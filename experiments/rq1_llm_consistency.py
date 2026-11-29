#!/usr/bin/env python3
"""Inter-run consistency of the three LLM stages.

The stored first run of each stage is read from <stage>/output/<app>.json.
The repetitions saved from the Claude chats are read from experiments/rq1_llm_runs/
(recursively). A file is recognised by its content (execution_units ->
granularity, offloadability_profiles -> offloadability, resource_profiles ->
resource_estimation), its application_id (or the application name in the file
name) and a run number in the file name, e.g. run2, rep-3 or a trailing _2.

Outputs experiments/output/rq1_llm_consistency/{results.json,summary.md} with
the metrics of Table 6: ARI of the unit partitions across runs, agreement of
the offloadability statuses, and the coefficient of variation of the resource
estimates. Expert-label and measured-usage rows are intentionally not computed.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
from collections import Counter
from pathlib import Path
from typing import Any, Optional

BASE = Path(__file__).resolve().parents[1]
APPS = ["crop_monitoring", "smart_agriculture_iot", "smart_surveillance"]
APP_LABELS = {
    "crop_monitoring": "Crop",
    "smart_agriculture_iot": "Agri.",
    "smart_surveillance": "Surv.",
}
STAGES = ["granularity", "offloadability", "resource_estimation"]
STAGE_DIRS = {
    "granularity": "granularity",
    "offloadability": "offloadability",
    "resource_estimation": "resource_estimation",
}
RESOURCE_FIELDS = [
    ("cpu", "typical_cores"),
    ("cpu", "peak_cores"),
    ("memory", "typical_gb"),
    ("memory", "peak_gb"),
    ("gpu", "memory_gb"),
    ("storage", "size_gb"),
    ("startup_duration_s", None),
]

APP_ALIASES = {
    "crop": "crop_monitoring",
    "agriculture": "smart_agriculture_iot",
    "agri": "smart_agriculture_iot",
    "surveillance": "smart_surveillance",
}


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as stream:
        return json.load(stream)


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #
def stage_of(data: dict[str, Any]) -> Optional[str]:
    if not isinstance(data, dict):
        return None
    if "execution_units" in data:
        return "granularity"
    if "offloadability_profiles" in data:
        return "offloadability"
    if "resource_profiles" in data:
        return "resource_estimation"
    return None


def app_of(data: dict[str, Any], path: Path) -> Optional[str]:
    app = data.get("application_id") if isinstance(data, dict) else None
    if app in APPS:
        return app
    name = path.stem.lower()
    for candidate in APPS:
        if candidate in name:
            return candidate
    for alias, candidate in APP_ALIASES.items():
        if alias in name:
            return candidate
    return None


def run_of(path: Path) -> Optional[int]:
    name = path.stem.lower()
    match = re.search(r"(?:run|rep|r)[-_ ]?(\d+)", name)
    if not match:
        match = re.search(r"[-_ ](\d+)$", name)
    return int(match.group(1)) if match else None


def collect_runs(runs_dir: Path) -> tuple[dict, list[str], list[str]]:
    runs: dict[tuple[str, str], dict[int, tuple[Path, dict[str, Any]]]] = {}
    missing: list[str] = []
    skipped: list[str] = []
    for stage in STAGES:
        for app in APPS:
            path = BASE / STAGE_DIRS[stage] / "output" / f"{app}.json"
            if path.exists():
                runs.setdefault((stage, app), {})[1] = (path, load_json(path))
            else:
                missing.append(f"stored run 1 not found: {path}")
    if runs_dir.exists():
        for path in sorted(runs_dir.rglob("*.json")):
            try:
                data = load_json(path)
            except (OSError, json.JSONDecodeError) as exc:
                skipped.append(f"{path}: {exc}")
                continue
            stage = stage_of(data)
            app = app_of(data, path)
            run = run_of(path)
            if stage is None or app is None or run is None:
                skipped.append(
                    f"{path}: stage={stage} app={app} run={run} "
                    "(need stage content, application name and a run number)"
                )
                continue
            slot = runs.setdefault((stage, app), {})
            if run in slot:
                skipped.append(f"{path}: duplicate {stage}/{app} run {run}")
                continue
            slot[run] = (path, data)
    return runs, missing, skipped


def missing_runs(runs: dict) -> list[str]:
    out = []
    for stage in STAGES:
        for app in APPS:
            have = set(runs.get((stage, app), {}))
            absent = sorted({1, 2, 3} - have)
            if absent:
                out.append(f"{stage}/{app}: runs {absent}")
    return out


# --------------------------------------------------------------------------- #
# Metrics
# --------------------------------------------------------------------------- #
def partition(granularity: dict[str, Any]) -> dict[str, str]:
    """component -> unit id, label-invariant across runs."""
    return {
        component: unit["unit_id"]
        for unit in granularity["execution_units"]
        for component in unit["components"]
    }


def unit_components(granularity: dict[str, Any]) -> dict[str, frozenset[str]]:
    return {
        unit["unit_id"]: frozenset(unit["components"])
        for unit in granularity["execution_units"]
    }


def ari(labels_a: dict[str, str], labels_b: dict[str, str]) -> float:
    keys = sorted(set(labels_a) & set(labels_b))
    n = len(keys)
    if n < 2:
        return 1.0
    contingency = Counter((labels_a[k], labels_b[k]) for k in keys)
    left = Counter(labels_a[k] for k in keys)
    right = Counter(labels_b[k] for k in keys)
    total = math.comb(n, 2)
    index = sum(math.comb(v, 2) for v in contingency.values())
    expected = sum(math.comb(v, 2) for v in left.values()) * \
        sum(math.comb(v, 2) for v in right.values()) / total
    maximum = 0.5 * (
        sum(math.comb(v, 2) for v in left.values())
        + sum(math.comb(v, 2) for v in right.values())
    )
    if maximum == expected:
        return 1.0
    return (index - expected) / (maximum - expected)


def statuses(offloadability: dict[str, Any]) -> dict[str, str]:
    return {
        profile["unit_id"]: profile["status"]
        for profile in offloadability["offloadability_profiles"]
    }


def component_statuses(
    granularity: dict[str, Any], offloadability: dict[str, Any]
) -> dict[str, str]:
    unit_status = statuses(offloadability)
    return {
        component: unit_status[unit["unit_id"]]
        for unit in granularity["execution_units"]
        for component in unit["components"]
        if unit["unit_id"] in unit_status
    }


def cv(values: list[float]) -> Optional[float]:
    if any(value is None for value in values):
        return None
    if len(values) < 2:
        return None
    mean = statistics.fmean(values)
    if mean == 0:
        return 0.0 if all(value == 0 for value in values) else None
    return statistics.stdev(values) / abs(mean)


def resource_value(profile: dict[str, Any], section: str, field: Optional[str]) -> Any:
    if field is None:
        return profile.get(section)
    block = profile.get(section) or {}
    return block.get(field)


def app_metrics(runs: dict, app: str) -> dict[str, Any]:
    granularity_runs = runs.get(("granularity", app), {})
    offload_runs = runs.get(("offloadability", app), {})
    resource_runs = runs.get(("resource_estimation", app), {})

    # The stages are chained on the first run: the three resource-estimation
    # runs consume granularity run 1, and the three offloadability runs consume
    # resource run 1. Unit ids therefore come from granularity run 1.
    shared_granularity = granularity_runs.get(1)

    def granularity_for(run: int):
        return shared_granularity if shared_granularity is not None \
            else granularity_runs.get(run)

    result: dict[str, Any] = {
        "application": app,
        "runs": {
            "granularity": sorted(granularity_runs),
            "offloadability": sorted(offload_runs),
            "resource_estimation": sorted(resource_runs),
        },
        "notes": [],
    }

    # ---- Granularity: ARI between all pairs ------------------------------- #
    if len(granularity_runs) >= 2:
        partitions = {
            run: partition(data) for run, (_, data) in granularity_runs.items()
        }
        full_counts = {run: len(set(part.values())) for run, part in partitions.items()}
        original_components = max(len(part) for part in partitions.values())
        common = set.intersection(*(set(part) for part in partitions.values()))
        partitions = {run: {c: part[c] for c in common} for run, part in partitions.items()}
        if len(common) < original_components:
            result["notes"].append(
                f"{APP_LABELS[app]} granularity: only {len(common)} of "
                f"{original_components} components appear in all runs"
            )
        pairs = []
        runs_sorted = sorted(partitions)
        for i, left in enumerate(runs_sorted):
            for right in runs_sorted[i + 1:]:
                pairs.append(
                    {
                        "pair": f"{left}-{right}",
                        "ari": ari(partitions[left], partitions[right]),
                    }
                )
        result["granularity"] = {
            "components": len(common),
            "pairs": pairs,
            "ari_mean": statistics.fmean(p["ari"] for p in pairs),
            "partitions_identical": all(p["ari"] >= 1 - 1e-12 for p in pairs),
            "unit_counts": {str(run): count for run, count in full_counts.items()},
        }
    else:
        result["granularity"] = None
        result["notes"].append(
            f"{APP_LABELS[app]} granularity: {len(granularity_runs)} run(s) available, need 3"
        )

    # ---- Offloadability: status agreement per component -------------------- #
    if len(offload_runs) >= 2:
        per_run_components: dict[int, dict[str, str]] = {}
        for run, (_, data) in offload_runs.items():
            gran = granularity_for(run)
            if gran is None:
                continue
            per_run_components[run] = component_statuses(gran[1], data)
        if len(per_run_components) >= 2:
            common = set.intersection(
                *(set(st) for st in per_run_components.values())
            )
            per_run_components = {
                run: {c: st[c] for c in common}
                for run, st in per_run_components.items()
            }
            runs_sorted = sorted(per_run_components)
            pairwise = []
            for i, left in enumerate(runs_sorted):
                for right in runs_sorted[i + 1:]:
                    equal = sum(
                        1 for c in common
                        if per_run_components[left][c] == per_run_components[right][c]
                    )
                    pairwise.append(
                        {
                            "pair": f"{left}-{right}",
                            "agreement": equal / len(common),
                        }
                    )
            identical = sum(
                1 for c in common
                if len({per_run_components[run][c] for run in runs_sorted}) == 1
            )
            disagreements = {
                c: {str(run): per_run_components[run][c] for run in runs_sorted}
                for c in sorted(common)
                if len({per_run_components[run][c] for run in runs_sorted}) > 1
            }
            result["offloadability"] = {
                "components": len(common),
                "pairwise": pairwise,
                "pairwise_mean": statistics.fmean(p["agreement"] for p in pairwise),
                "all_identical": identical / len(common),
                "disagreements": disagreements,
            }
        else:
            result["offloadability"] = None
            result["notes"].append(
                f"{APP_LABELS[app]} offloadability: needs the matching granularity run to map units to components"
            )
    else:
        result["offloadability"] = None
        result["notes"].append(
            f"{APP_LABELS[app]} offloadability: {len(offload_runs)} run(s) available, need 3"
        )

    # ---- Resource estimation: CV of matched units ------------------------- #
    if len(resource_runs) >= 2 and granularity_runs:
        group_runs: dict[int, dict[frozenset[str], str]] = {}
        for run, (_, data) in resource_runs.items():
            gran = granularity_for(run)
            if gran is None:
                continue
            group_runs[run] = {
                comps: unit for unit, comps in unit_components(gran[1]).items()
                if unit in {p["unit_id"] for p in data["resource_profiles"]}
            }
        common_groups = set.intersection(*(set(g) for g in group_runs.values())) \
            if group_runs else set()
        values: dict[str, dict[str, list[float]]] = {}
        skipped_null = 0
        for comps in sorted(common_groups, key=lambda g: sorted(g)):
            key = "+".join(sorted(comps))
            per_field: dict[str, list[float]] = {}
            for section, field in RESOURCE_FIELDS:
                samples = []
                complete = True
                for run in sorted(group_runs):
                    unit = group_runs[run][comps]
                    profile = next(
                        p for p in resource_runs[run][1]["resource_profiles"]
                        if p["unit_id"] == unit
                    )
                    value = resource_value(profile, section, field)
                    if value is None:
                        complete = False
                        break
                    samples.append(float(value))
                if complete and len(samples) >= 2:
                    per_field[f"{section}.{field}" if field else section] = samples
                else:
                    skipped_null += 1
            if per_field:
                values[key] = per_field
        cvs = [
            cv(samples)
            for per_field in values.values()
            for samples in per_field.values()
        ]
        cvs = [value for value in cvs if value is not None]
        if cvs:
            result["resource"] = {
                "units": len(values),
                "metrics": len(cvs),
                "cv_mean": statistics.fmean(cvs),
                "cv_median": statistics.median(cvs),
                "cv_max": max(cvs),
                "skipped_null_metrics": skipped_null,
            }
        else:
            result["resource"] = None
            result["notes"].append(f"{APP_LABELS[app]} resource: no metric is numeric in all runs")
    else:
        result["resource"] = None
        result["notes"].append(
            f"{APP_LABELS[app]} resource: {len(resource_runs)} run(s) available, need 3"
        )
    return result


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #
def pct(value: Optional[float], digits: int = 1) -> str:
    if value is None:
        return "--"
    return f"{100 * value:.{digits}f}%"


def fmt_ari(value: Optional[float]) -> str:
    if value is None:
        return "--"
    return f"{value:.3f}"


def latex_table(results: list[dict[str, Any]]) -> str:
    by_app = {r["application"]: r for r in results}
    lines = [
        r"\begin{tabular}{@{}llccc@{}}",
        r"\toprule",
        r"Stage & Metric & Crop & Agri. & Surv. \\",
        r"\midrule",
    ]
    ari_cells = []
    cv_cells = []
    agr_cells = []
    for app in APPS:
        r = by_app[app]
        g = r.get("granularity") or {}
        res = r.get("resource") or {}
        o = r.get("offloadability") or {}
        ari_cells.append(fmt_ari(g.get("ari_mean")))
        cv_cells.append(pct(res.get("cv_mean")).replace("%", r"\%"))
        agr_cells.append(pct(o.get("all_identical")).replace("%", r"\%"))
    lines.append(r"Granularity & ARI across 3 runs & " + " & ".join(ari_cells) + r" \\")
    lines.append(
        r"Resource est. & Mean CV across 3 runs & " + " & ".join(cv_cells) + r" \\"
    )
    lines.append(
        r"Offloadability & Agreement across 3 runs & " + " & ".join(agr_cells) + r" \\"
    )
    lines.append(r"\bottomrule")
    lines.append(r"\end{tabular}")
    return "\n".join(lines)


def markdown(results: list[dict[str, Any]], missing: list[str],
             skipped: list[str]) -> str:
    lines = [
        "# Consistency of the three LLM-stage runs",
        "",
        "Expert-label and measured-usage comparisons are not computed "
        "(no reference labels in experiments/rq1_reference).",
        "",
    ]
    if missing:
        lines += ["## Missing runs", ""]
        lines += [f"- {item}" for item in missing]
        lines.append("")
    if skipped:
        lines += ["## Skipped files", ""]
        lines += [f"- {item}" for item in skipped]
        lines.append("")
    lines += [
        "## Metrics",
        "",
        "| Application | Granularity ARI | Pairs | Unit counts | "
        "Offloadability agreement | Resource mean CV | Resource median CV | Metrics |",
        "|---|---:|---|---|---:|---:|---:|---:|",
    ]
    for r in results:
        g = r.get("granularity") or {}
        o = r.get("offloadability") or {}
        res = r.get("resource") or {}
        pairs = ", ".join(
            f"{p['pair']}={p['ari']:.3f}" for p in g.get("pairs", [])
        ) or "--"
        counts = ", ".join(
            f"run{k}: {v}" for k, v in sorted(g.get("unit_counts", {}).items())
        ) or "--"
        lines.append(
            f"| {APP_LABELS[r['application']]} | {fmt_ari(g.get('ari_mean'))} | "
            f"{pairs} | {counts} | {pct(o.get('all_identical'))} | "
            f"{pct(res.get('cv_mean'))} | {pct(res.get('cv_median'))} | "
            f"{res.get('metrics', '--')} |"
        )
    lines += ["", "## Disagreements", ""]
    any_disagreement = False
    for r in results:
        o = r.get("offloadability") or {}
        for component, status in (o.get("disagreements") or {}).items():
            any_disagreement = True
            lines.append(
                f"- {APP_LABELS[r['application']]} {component}: "
                + ", ".join(f"run{k}={v}" for k, v in status.items())
            )
    if not any_disagreement:
        lines.append("- none")
    lines += ["", "## LaTeX rows for Table 6", "", "```latex", latex_table(results), "```", ""]
    notes = [note for r in results for note in r.get("notes", [])]
    if notes:
        lines += ["## Notes", ""]
        lines += [f"- {note}" for note in notes]
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--runs-dir", type=Path, default=BASE / "experiments" / "rq1_llm_runs",
        help="folder with the saved repetitions (searched recursively)",
    )
    parser.add_argument(
        "--output-dir", type=Path,
        default=BASE / "experiments" / "output" / "rq1_llm_consistency",
    )
    args = parser.parse_args()

    runs, missing, skipped = collect_runs(args.runs_dir)
    missing += missing_runs(runs)
    results = [app_metrics(runs, app) for app in APPS]

    args.output_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "applications": results,
        "missing": missing,
        "skipped": skipped,
    }
    (args.output_dir / "results.json").write_text(
        json.dumps(payload, indent=2), encoding="utf-8"
    )
    summary = markdown(results, missing, skipped)
    (args.output_dir / "summary.md").write_text(summary, encoding="utf-8")

    print(summary)
    if missing:
        print("\nSave the missing runs under", args.runs_dir, "and rerun.")
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
