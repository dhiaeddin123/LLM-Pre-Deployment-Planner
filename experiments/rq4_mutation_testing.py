"""Mutation testing of the deployment validator (RQ4).

The hand-designed fault injection in validation/deployment_validator.py has eleven
faults. This script strengthens it with automatic, contract-aware mutation:
hundreds of descriptors are generated from the three real plans, each violating
exactly one constraint of the original contracts by construction:

  V2  a non-offloadable unit is moved off its anchor
  V4  an offloaded unit is placed on a non-comparable node or another user's device
  V5  a GPU unit is placed on a node without enough GPU memory
  V6  a proximity-conditioned unit is placed outside the required site/region
  V3  an initialization unit is separated from the units it supports
  V7  replicated stateful unit / duplicate replicas / too many replicas /
      SLA-required replica removed
  V1  a unit is dropped from the deployment
  V10 a hardware edge is split across nodes
  J2  the camera feed offload overloads the operator-PC link

Every mutant is validated with the full three-application run (joint checks
included). A mutant is "detected" when the validator raises at least one error,
and "targeted" when the expected check ID is among the raised errors.

Usage (from the project root):
  python experiments/rq4_mutation_testing.py
  python experiments/rq4_mutation_testing.py --verbose

Outputs:
  experiments/output/rq4_mutation/results.json
  experiments/output/rq4_mutation/summary.md
"""

from __future__ import annotations

import argparse
import copy
import importlib.util
import json
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "experiments" / "output" / "rq4_mutation"
APPS = ["smart_surveillance", "smart_agriculture_iot", "crop_monitoring"]


def load_validator():
    path = ROOT / "validation" / "deployment_validator.py"
    spec = importlib.util.spec_from_file_location("deployment_validator_mut", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    val = load_validator()
    ctx = val.Context(val.load(val.DEP / "infrastructure.json"), val.load(val.DEP / "sla_policy.json"))
    descs = {a: val.load(val.DEP / "output" / f"{a}.json") for a in APPS}
    specs = {a: val.AppSpec(a, ctx) for a in APPS}

    base_res, base_joint, _, _ = val.run(descs, ctx, specs)
    baseline_ok = all(not r.errors for r in base_res.values()) and not base_joint.errors
    if not baseline_ok:
        raise SystemExit("baseline plans are not valid: fix the planner output first")

    def set_nodes(app, uid, nodes):
        return lambda d: val._set(d[app], uid, nodes)

    def drop_unit(app, uid):
        return lambda d: d[app]["placements"].__setitem__(
            slice(None), [p for p in d[app]["placements"] if p["unit_id"] != uid])

    mutants = []   # (class_id, class_name, application, description, expected, mutate)

    def add(cls, cname, app, desc, expected, mutate):
        mutants.append({"class": cls, "class_name": cname, "application": app,
                        "description": desc, "expected": expected, "mutate": mutate})

    # ---- V2: non-offloadable units must stay on their anchor -----------------
    for app in APPS:
        spec = specs[app]
        for uid, u in spec.units.items():
            if u["status"] != "non_offloadable":
                continue
            anchor = spec.anchors[u["anchored_to"]]
            for n in ctx.nodes:
                if n != anchor:
                    add("V2", "anchoring", app, f"{uid} moved from anchor {anchor} to {n}", "V2",
                        set_nodes(app, uid, [n]))

    # ---- V4: offloaded units must run on eligible hosts ----------------------
    for app in APPS:
        spec = specs[app]
        for uid in spec.units:
            if not spec.movable(uid):
                continue
            original = spec.original.get(uid)
            for n, nd in ctx.nodes.items():
                eligible = nd["comparable"] and (nd["tier"] != "device" or n == original)
                if not eligible:
                    why = "non-comparable node" if not nd["comparable"] else "local device of another user/application"
                    add("V4", "host eligibility", app, f"{uid} moved to {n} ({why})", "V4",
                        set_nodes(app, uid, [n]))

    # ---- V5: GPU requirements ------------------------------------------------
    for app in APPS:
        spec = specs[app]
        for uid in spec.units:
            if not spec.movable(uid):
                continue
            for c in spec.conds(uid, "gpu_required"):
                need = float(c.get("value") or 0)
                for n, nd in ctx.nodes.items():
                    if nd["tier"] == "edge" and (nd["capacity"].get("gpu_memory_gb") or 0) < need:
                        add("V5", "GPU requirement", app,
                            f"{uid} (needs {need:g} GB GPU) moved to {n} (no GPU)", "V5",
                            set_nodes(app, uid, [n]))

    # ---- V6: network proximity ----------------------------------------------
    for app in APPS:
        spec = specs[app]
        for uid in spec.units:
            if not spec.movable(uid):
                continue
            for c in spec.conds(uid, "network_proximity"):
                peer, level = c.get("related_unit"), c.get("unit") or c.get("value")
                if not peer:
                    continue
                for n in ctx.nodes:
                    current = val.placement_of(descs[app]).get(uid, [])
                    if n in current:
                        continue
                    if any(ctx.proximity(n, p, level) is False for p in val.placement_of(descs[app]).get(peer, [])):
                        add("V6", "network proximity", app,
                            f"{uid} moved to {n}, breaking {level} proximity with {peer}", "V6",
                            set_nodes(app, uid, [n]))

    # ---- V3: initialization units follow the units they support --------------
    for app in APPS:
        spec = specs[app]
        for uid, u in spec.units.items():
            if u["status"] != "follows_supported_units":
                continue
            need = sorted({n for s in u["follows"] for n in val.placement_of(descs[app]).get(s, [])})
            for n in ctx.nodes:
                if n not in need:
                    add("V3", "follower co-location", app,
                        f"{uid} moved to {n}, away from hosts of {', '.join(u['follows'])}", "V3",
                        set_nodes(app, uid, [n]))

    # ---- V7: replication rules ----------------------------------------------
    ss, sa, cm = APPS
    # duplicate replicas on one node (anti-affinity)
    add("V7", "replication", ss, "U7 replica set [edge_2, edge_2]", "V7", set_nodes(ss, "U7", ["edge_2", "edge_2"]))
    add("V7", "replication", ss, "U7 replica set [edge_3, edge_3]", "V7", set_nodes(ss, "U7", ["edge_3", "edge_3"]))
    add("V7", "replication", ss, "U7 replica set [edge_7, edge_7]", "V7", set_nodes(ss, "U7", ["edge_7", "edge_7"]))
    add("V7", "replication", ss, "U7 replica set [operator_pc, operator_pc]", "V7",
        set_nodes(ss, "U7", ["operator_pc", "operator_pc"]))
    add("V7", "replication", cm, "U3 replica set [edge_5, edge_5]", "V7", set_nodes(cm, "U3", ["edge_5", "edge_5"]))
    add("V7", "replication", cm, "U4 replica set [edge_4, edge_4]", "V7", set_nodes(cm, "U4", ["edge_4", "edge_4"]))
    # more replicas than the SLA maximum
    add("V7", "replication", ss, "U7 replicated three times [edge_1, edge_2, edge_3]", "V7",
        set_nodes(ss, "U7", ["edge_1", "edge_2", "edge_3"]))
    add("V7", "replication", ss, "U7 replicated three times [edge_3, edge_7, edge_8]", "V7",
        set_nodes(ss, "U7", ["edge_3", "edge_7", "edge_8"]))
    add("V7", "replication", cm, "U3 replicated three times [edge_5, edge_4, edge_1]", "V7",
        set_nodes(cm, "U3", ["edge_5", "edge_4", "edge_1"]))
    add("V7", "replication", cm, "U4 replicated three times [edge_5, edge_4, edge_1]", "V7",
        set_nodes(cm, "U4", ["edge_5", "edge_4", "edge_1"]))
    add("V7", "replication", sa, "stateful U5 replicated three times [edge_4, edge_5, edge_6]", "V7",
        set_nodes(sa, "U5", ["edge_4", "edge_5", "edge_6"]))
    # stateful units must not be replicated
    add("V7", "replication", ss, "stateful U5 replicated [edge_1, edge_2]", "V7",
        set_nodes(ss, "U5", ["edge_1", "edge_2"]))
    add("V7", "replication", ss, "stateful U6 replicated [edge_1, edge_3]", "V7",
        set_nodes(ss, "U6", ["edge_1", "edge_3"]))
    add("V7", "replication", sa, "stateful U5 replicated [edge_4, edge_5]", "V7",
        set_nodes(sa, "U5", ["edge_4", "edge_5"]))
    add("V7", "replication", sa, "stateful U5 replicated [edge_4, edge_1]", "V7",
        set_nodes(sa, "U5", ["edge_4", "edge_1"]))
    add("V7", "replication", cm, "stateful U2 replicated [edge_5, edge_4]", "V7",
        set_nodes(cm, "U2", ["edge_5", "edge_4"]))
    # SLA-required replicas removed
    add("V7", "replication", ss, "U7 reduced to one replica [edge_2]", "V7", set_nodes(ss, "U7", ["edge_2"]))
    add("V7", "replication", ss, "U7 reduced to one replica [edge_1]", "V7", set_nodes(ss, "U7", ["edge_1"]))
    add("V7", "replication", cm, "U3 reduced to one replica [edge_5]", "V7", set_nodes(cm, "U3", ["edge_5"]))
    add("V7", "replication", cm, "U4 reduced to one replica [edge_4]", "V7", set_nodes(cm, "U4", ["edge_4"]))

    # ---- V1: every unit is deployed -----------------------------------------
    for app in APPS:
        for uid in specs[app].units:
            add("V1", "completeness", app, f"{uid} dropped from the deployment", "V1", drop_unit(app, uid))

    # ---- V10: hardware edges are not split ----------------------------------
    add("V10", "hardware edge", sa, "U3 (hardware edge with U2) moved to edge_4", "V10",
        set_nodes(sa, "U3", ["edge_4"]))
    add("V10", "hardware edge", sa, "U2 (hardware edge with U3) moved to edge_5", "V10",
        set_nodes(sa, "U2", ["edge_5"]))
    add("V10", "hardware edge", sa, "U2 moved to edge_4, U3 kept on the sensor node", "V10",
        set_nodes(sa, "U2", ["edge_4"]))

    # ---- J2: operator-PC link overload when the camera feed is offloaded -----
    add("J2", "link bandwidth", ss, "U3 offloaded to edge_1: raw feed overloads the operator-PC link", "J2",
        set_nodes(ss, "U3", ["edge_1"]))
    add("J2", "link bandwidth", ss, "U3 offloaded to edge_2: raw feed overloads the operator-PC link", "J2",
        set_nodes(ss, "U3", ["edge_2"]))
    add("J2", "link bandwidth", ss, "U3 offloaded to edge_3: raw feed overloads the operator-PC link", "J2",
        set_nodes(ss, "U3", ["edge_3"]))

    # ------------------------------------------------------------------------ #
    # Run every mutant against the full three-application validation
    # ------------------------------------------------------------------------ #
    rows = []
    for i, m in enumerate(mutants):
        d2 = copy.deepcopy(descs)
        m["mutate"](d2)
        res, jrep, _, _ = val.run(d2, ctx, specs)
        errs = res[m["application"]].errors + jrep.errors
        ids = sorted({c["id"] for c in errs})
        targeted = m["expected"] in ids
        rows.append({**{k: m[k] for k in ("class", "class_name", "application", "description", "expected")},
                     "detected": bool(errs), "targeted": targeted, "raised_checks": ids,
                     "first_violation": errs[0]["detail"] if errs else None})
        if args.verbose:
            print(f"[{i + 1:>3}/{len(mutants)}] {m['class']:<4} {m['application']:<24} "
                  f"{'HIT ' if targeted else ('ONLY' if errs else 'MISS')} {m['description']} -> {ids}")

    classes = []
    for cid, cname in [("V1", "completeness"), ("V2", "anchoring"), ("V3", "follower co-location"),
                       ("V4", "host eligibility"), ("V5", "GPU requirement"), ("V6", "network proximity"),
                       ("V7", "replication"), ("V10", "hardware edge"), ("J2", "link bandwidth")]:
        rs = [r for r in rows if r["class"] == cid]
        if not rs:
            continue
        classes.append({"id": cid, "name": cname, "mutants": len(rs),
                        "detected": sum(r["detected"] for r in rs),
                        "targeted": sum(r["targeted"] for r in rs),
                        "untargeted": [r["description"] for r in rs if not r["targeted"]]})

    total = len(rows)
    detected = sum(r["detected"] for r in rows)
    targeted = sum(r["targeted"] for r in rows)
    extra = [len(r["raised_checks"]) - 1 for r in rows]
    summary = {
        "baseline_valid": baseline_ok,
        "descriptors": {a: {p["unit_id"]: [r["node"] for r in p["replicas"]] for p in descs[a]["placements"]}
                        for a in APPS},
        "total_mutants": total,
        "detected": detected,
        "targeted": targeted,
        "detection_rate": detected / total,
        "targeted_rate": targeted / total,
        "mean_additional_checks": statistics.mean(extra) if extra else 0,
        "classes": classes,
        "mutants": rows,
    }
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "results.json").open("w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)

    lines = [
        "# Mutation testing of the deployment validator", "",
        f"- Descriptors: {', '.join(APPS)}",
        f"- Baseline valid: {baseline_ok}",
        f"- Mutants: {total}",
        f"- Rejected: {detected} ({100 * detected / total:.1f}%)",
        f"- Rejected by the expected constraint: {targeted} ({100 * targeted / total:.1f}%)",
        f"- Mean additional check IDs raised per mutant: {summary['mean_additional_checks']:.2f}", "",
        "| Check | Constraint | Mutants | Rejected | Targeted |",
        "|---|---|---:|---:|---:|",
    ]
    for c in classes:
        lines.append(f"| {c['id']} | {c['name']} | {c['mutants']} | {c['detected']} | {c['targeted']} |")
    lines += ["", "## Untargeted mutants", ""]
    any_untargeted = False
    for c in classes:
        for d in c["untargeted"]:
            any_untargeted = True
            lines.append(f"- {c['id']}: {d}")
    if not any_untargeted:
        lines.append("None: every mutant was rejected by the expected constraint.")
    (OUT / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"\nBaseline valid: {baseline_ok}")
    print(f"Mutants: {total}  rejected: {detected} ({100 * detected / total:.1f}%)  "
          f"targeted: {targeted} ({100 * targeted / total:.1f}%)")
    print(f"{'check':<6}{'constraint':<24}{'mutants':>8}{'rejected':>10}{'targeted':>10}")
    for c in classes:
        print(f"{c['id']:<6}{c['name']:<24}{c['mutants']:>8}{c['detected']:>10}{c['targeted']:>10}")
    misses = [r for r in rows if not r["targeted"]]
    if misses:
        print("\nMutants not rejected by the expected constraint:")
        for r in misses:
            print(f"  [{r['expected']}] {r['description']} -> {r['raised_checks']}")
    print(f"\nResults written to {OUT}")


if __name__ == "__main__":
    main()