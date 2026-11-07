"""Scale-out experiment: more Edge nodes and more services on a shared infrastructure.

The three evaluated applications (their real LLM-produced contracts in
resource_estimation/output and offloadability/output) are instantiated many times
in several geographical zones. Each zone replicates the topology of
deployment/infrastructure.json (campus, farm and metropolitan sites); every service
instance has its own local devices (operator PC, Arduino, phone, crop sensor), and all
instances share the Edge nodes of the zones and one Cloud node.

All services are planned together by the Deployment Planner (sequentially by priority,
on the residual capacity) and the resulting descriptors are checked by the Deployment
Validator, including the joint constraints on shared nodes and links.

Three scenarios:
  edges     fixed number of services, increasing number of Edge nodes
  services  fixed infrastructure, increasing number of services
  joint     services and Edge nodes increase together (one set of services per zone)

Usage (from the project root):
  python experiments/rq2_scale_out.py                 # all scenarios (~10-20 min)
  python experiments/rq2_scale_out.py --quick         # smoke test
  python experiments/rq2_scale_out.py --scenario joint
"""

from __future__ import annotations

import argparse
import copy
import csv
import importlib.util
import json
import platform
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "experiments" / "output" / "rq2_scale_out"
FIGURES = ROOT / "experiments" / "figures"
APPS = ["smart_surveillance", "smart_agriculture_iot", "crop_monitoring"]
SHORT = {"smart_surveillance": "ss", "smart_agriculture_iot": "sa", "crop_monitoring": "cm"}
RES = ("cpu_cores", "memory_gb", "gpu_memory_gb", "storage_gb")

# Planner settings used at scale (documented in the paper): exhaustive search is
# kept for small candidate spaces, greedy + local search is used above this size,
# and only the best base configurations are replicated.
SCALE_PLANNING = {"max_exhaustive_candidates": 5000, "max_replicated_candidates": 20}


def load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_json(path: Path):
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)


# --------------------------------------------------------------------------- #
# Generated infrastructure and services
# --------------------------------------------------------------------------- #
BASE_INFRA = load_json(ROOT / "deployment" / "infrastructure.json")
BASE_POLICY = load_json(ROOT / "deployment" / "sla_policy.json")
BASE_NODES = {n["id"]: n for n in BASE_INFRA["nodes"]}
BASE_LINKS = BASE_INFRA["links"]
EDGE_TEMPLATES = [n for n in BASE_INFRA["nodes"] if n["tier"] == "edge"]       # edge_1 .. edge_10
DEVICE_IDS = [n["id"] for n in BASE_INFRA["nodes"] if n["tier"] == "device"]


def link_of(node_id):
    return next(l for l in BASE_LINKS if node_id in (l["a"], l["b"]) and l["type"] != "bluetooth"
                and not (l["a"] in DEVICE_IDS and l["b"] in DEVICE_IDS))


def build_scenario(zones: int, edges_per_zone: int, sets_per_zone: int):
    """Return (infrastructure, policy, service names, base application of each service)."""
    sites = [{"id": "cloud", "region": "cloud"}]
    nodes, links, switches = [], [], ["sw_cloud"]
    bindings, apps_policy, services = {}, {}, []
    for z in range(1, zones + 1):
        region = f"region_{z}"
        for s in ("campus", "farm", "metro"):
            sites.append({"id": f"{s}_{z}", "region": region})
            switches.append(f"sw_{s}_{z}")
        # Edge nodes: the 10 Edge profiles of the real infrastructure, repeated
        for k in range(edges_per_zone):
            t = EDGE_TEMPLATES[k % len(EDGE_TEMPLATES)]
            nid = f"z{z}_edge_{k + 1}"
            n = copy.deepcopy(t)
            n.update({"id": nid, "site": f"{t['site']}_{z}"})
            nodes.append(n)
            tl = link_of(t["id"])
            links.append({**tl, "id": f"l_{nid}", "a": nid, "b": f"sw_{t['site']}_{z}"})
        # WAN links of the zone (same capacities as the real infrastructure)
        for l in BASE_LINKS:
            if l["type"] == "wan" and l["id"] != "wan_cloud":
                links.append({**l, "id": f"{l['id']}_{z}", "a": f"{l['a']}_{z}", "b": f"{l['b']}_{z}"})
        wc = next(l for l in BASE_LINKS if l["id"] == "wan_cloud")
        links.append({**wc, "id": f"wan_cloud_{z}", "a": f"sw_metro_{z}", "b": "sw_cloud"})
        # service instances, each with its own local devices
        for i in range(1, sets_per_zone + 1):
            dev = {d: f"z{z}_i{i}_{d}" for d in DEVICE_IDS}
            for d, nid in dev.items():
                n = copy.deepcopy(BASE_NODES[d])
                n.update({"id": nid, "site": f"{BASE_NODES[d]['site']}_{z}"})
                nodes.append(n)
            for l in BASE_LINKS:
                if l["a"] in DEVICE_IDS or l["b"] in DEVICE_IDS:
                    a = dev.get(l["a"], f"{l['a']}_{z}")
                    b = dev.get(l["b"], f"{l['b']}_{z}")
                    links.append({**l, "id": f"{l['id']}_z{z}_i{i}", "a": a, "b": b})
            for app in APPS:
                name = f"{app}__z{z}_i{i}"
                bb = BASE_INFRA["application_bindings"][app]
                bindings[name] = {"anchors": {k: dev[v] for k, v in bb["anchors"].items()},
                                  "original_host": {u: dev[h] for u, h in bb.get("original_host", {}).items()}}
                apps_policy[name] = copy.deepcopy(BASE_POLICY["applications"][app])
                services.append((name, app))
    cloud = copy.deepcopy(BASE_NODES["cloud_1"])
    nodes.append(cloud)
    links.append(next({**l} for l in BASE_LINKS if l["id"] == "l_c1"))
    infra = {"sites": sites, "nodes": nodes, "switches": switches, "links": links,
             "application_bindings": bindings}
    policy = copy.deepcopy(BASE_POLICY)
    policy["planning"].update(SCALE_PLANNING)
    policy["applications"] = apps_policy
    return infra, policy, services


# --------------------------------------------------------------------------- #
# One run: plan all services, then validate them
# --------------------------------------------------------------------------- #
def run_case(zones, edges_per_zone, sets_per_zone, label):
    infra_doc, policy, services = build_scenario(zones, edges_per_zone, sets_per_zone)
    tmp = Path(tempfile.mkdtemp(prefix="scale_out_"))
    try:
        res_docs = {a: load_json(ROOT / "resource_estimation" / "output" / f"{a}.json") for a in APPS}
        off_docs = {a: load_json(ROOT / "offloadability" / "output" / f"{a}.json") for a in APPS}
        for name, app in services:   # the validator reads the contracts from disk
            write_json(tmp / "resource_estimation" / "output" / f"{name}.json", res_docs[app])
            write_json(tmp / "offloadability" / "output" / f"{name}.json", off_docs[app])
        (tmp / "deployment").mkdir(parents=True, exist_ok=True)

        dp = load_module(ROOT / "deployment" / "deployment_planner.py", "dp_scale")
        dp.ROOT, dp.BASE = tmp, tmp / "deployment"
        val = load_module(ROOT / "validation" / "deployment_validator.py", "val_scale")
        val.ROOT, val.DEP, val.BASE = tmp, tmp / "deployment", tmp / "validation"

        infra = dp.Infrastructure(copy.deepcopy(infra_doc))
        order = sorted(services, key=lambda s: (policy["applications"][s[0]].get("priority", 99), s[0]))
        plans, per_service = {}, []
        t0 = time.perf_counter()
        for name, app in order:
            a = dp.Application(name, infra, policy, res_docs[app], off_docs[app])
            ts = time.perf_counter()
            plans[name] = dp.plan_app(a, infra, policy)
            per_service.append({"service": name, "application": app,
                                "status": plans[name]["status"],
                                "method": plans[name]["search"]["method"],
                                "configurations": plans[name]["search"]["configurations_evaluated"],
                                "time_s": time.perf_counter() - ts})
        plan_time = time.perf_counter() - t0

        feasible = {n: p for n, p in plans.items() if p["status"] == "feasible"}
        t1 = time.perf_counter()
        ctx = val.Context(infra_doc, policy)
        specs = {n: val.AppSpec(n, ctx) for n in feasible}
        results, jrep, _, _ = val.run(feasible, ctx, specs)
        val_time = time.perf_counter() - t1
        valid = sum(1 for n in feasible if not results[n].errors and not any(n in c["detail"] for c in jrep.errors))

        edge_nodes = [n for n, x in infra.nodes.items() if x["tier"] == "edge"]

        def dom(n):
            cap = infra.nodes[n]["capacity"]
            return max((infra.used[n][r] / cap[r]) for r in RES if cap.get(r))
        utils = [dom(n) for n in edge_nodes]
        gpu_nodes = [n for n in edge_nodes if infra.nodes[n]["capacity"].get("gpu_memory_gb")]
        offloaded = sum(1 for p in feasible.values() for u in p["placements"] if u["decision"] == "offloaded")
        avail_ok = sum(1 for p in feasible.values()
                       if p["sla_compliance"]["availability"] in ("met", "met_for_controllable_units"))
        by_app = {a: {"services": sum(1 for _, x in services if x == a),
                      "placed": sum(1 for n, x in services if x == a and n in feasible)} for a in APPS}
        row = {
            "scenario": label, "zones": zones, "edges_per_zone": edges_per_zone, "sets_per_zone": sets_per_zone,
            "services": len(services), "edge_nodes": len(edge_nodes),
            "nodes_total": len(infra.nodes), "links_total": len(infra.links),
            "placed": len(feasible), "placed_pct": 100 * len(feasible) / len(services),
            "valid": valid, "joint_errors": len(jrep.errors),
            "rejected_infeasible": len(services) - len(feasible),
            "units_offloaded": offloaded, "availability_met": avail_ok,
            "plan_time_s": plan_time, "plan_time_per_service_s": plan_time / len(services),
            "validation_time_s": val_time,
            "edge_util_mean": statistics.mean(utils), "edge_util_max": max(utils),
            "edge_nodes_used": sum(u > 1e-9 for u in utils),
            "gpu_util_mean": (statistics.mean(infra.used[n]["gpu_memory_gb"] / infra.nodes[n]["capacity"]["gpu_memory_gb"]
                                              for n in gpu_nodes) if gpu_nodes else 0.0),
            "exhaustive_services": sum(s["method"] == "exhaustive" for s in per_service),
            **{f"placed_{SHORT[a]}": by_app[a]["placed"] for a in APPS},
            **{f"services_{SHORT[a]}": by_app[a]["services"] for a in APPS},
        }
        reasons = sorted({p.get("explanation", "")[:160] for p in plans.values() if p["status"] != "feasible"})
        return row, per_service, reasons
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


SCENARIOS = {
    # fixed services (5 zones x 2 sets x 3 apps = 30), increasing Edge nodes
    "edges":    [dict(zones=5, edges_per_zone=e, sets_per_zone=2) for e in (2, 4, 6, 10, 20, 40, 80)],
    # fixed infrastructure (5 zones x 10 = 50 Edge nodes), increasing services
    "services": [dict(zones=5, edges_per_zone=10, sets_per_zone=s) for s in (1, 2, 4, 6, 8, 10, 12)],
    # services and Edge nodes grow together
    "joint":    [dict(zones=z, edges_per_zone=10, sets_per_zone=1) for z in (1, 2, 4, 8, 16, 32)],
}
QUICK = {
    "edges":    [dict(zones=2, edges_per_zone=e, sets_per_zone=1) for e in (2, 10)],
    "services": [dict(zones=2, edges_per_zone=10, sets_per_zone=s) for s in (1, 3)],
    "joint":    [dict(zones=z, edges_per_zone=10, sets_per_zone=1) for z in (1, 2)],
}


def plot(rows, out_dir: Path):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({"font.size": 10, "font.family": "serif", "axes.spines.top": False,
                         "axes.spines.right": False})
    ink, accent = "#1f3b5c", "#c25b12"
    specs = [("edges", "edge_nodes", "Edge nodes (30 services)"),
             ("services", "services", "Services (50 Edge nodes)"),
             ("joint", "services", "Services and Edge nodes (10 Edge nodes per 3 services)")]
    for scen, x, xlabel in specs:
        rs = [r for r in rows if r["scenario"] == scen]
        if not rs:
            continue
        xs = [r[x] for r in rs]
        fig, ax1 = plt.subplots(figsize=(4.6, 2.9))
        ax1.plot(xs, [r["placed_pct"] for r in rs], "o-", color=ink, label="services placed (%)")
        ax1.plot(xs, [100 * r["valid"] / max(r["placed"], 1) for r in rs], "s--", color=ink, alpha=0.55,
                 label="placed plans valid (%)")
        ax1.set_ylim(0, 105)
        ax1.set_xlabel(xlabel)
        ax1.set_ylabel("%")
        ax2 = ax1.twinx()
        ax2.spines["right"].set_visible(True)
        ax2.plot(xs, [r["plan_time_s"] for r in rs], "d-", color=accent, label="planning time (s)")
        ax2.set_ylabel("planning time (s)", color=accent)
        ax2.tick_params(axis="y", colors=accent)
        if scen == "joint":
            ax1.set_xscale("log", base=2)
            ax1.set_xticks(xs)
            ax1.set_xticklabels([f"{r['services']}/{r['edge_nodes']}" for r in rs])
            ax1.set_xlabel("services / Edge nodes")
        h1, l1 = ax1.get_legend_handles_labels()
        h2, l2 = ax2.get_legend_handles_labels()
        ax1.legend(h1 + h2, l1 + l2, fontsize=7.5, frameon=False, loc="lower left",
                   bbox_to_anchor=(0, 1.0), ncol=2)
        fig.tight_layout()
        for ext in ("pdf", "png"):
            fig.savefig(out_dir / f"fig_scale_out_{scen}.{ext}", dpi=200)
        plt.close(fig)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--scenario", choices=list(SCENARIOS), action="append")
    ap.add_argument("--plot-only", action="store_true", help="redraw the figures from results.json")
    args = ap.parse_args()
    table = QUICK if args.quick else SCENARIOS
    chosen = args.scenario or list(table)
    out = OUTPUT.with_name(OUTPUT.name + ("_quick" if args.quick else ""))
    out.mkdir(parents=True, exist_ok=True)
    if args.plot_only:
        plot(load_json(out / "results.json")["rows"], FIGURES if not args.quick else out)
        return
    rows, details = [], {}
    for scen in chosen:
        for cfg in table[scen]:
            row, per_service, reasons = run_case(label=scen, **cfg)
            rows.append(row)
            details[f"{scen}_z{cfg['zones']}_e{cfg['edges_per_zone']}_s{cfg['sets_per_zone']}"] = {
                "summary": row, "rejection_reasons": reasons, "services": per_service}
            print(f"[{scen}] services={row['services']:>4} edges={row['edge_nodes']:>4} "
                  f"placed={row['placed']:>4} ({row['placed_pct']:.0f}%) valid={row['valid']:>4} "
                  f"joint_err={row['joint_errors']} plan={row['plan_time_s']:.1f}s "
                  f"val={row['validation_time_s']:.1f}s util={row['edge_util_mean']:.2f}/{row['edge_util_max']:.2f}",
                  flush=True)
    with (out / "results.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    write_json(out / "results.json", {
        "machine": {"platform": platform.platform(), "python": platform.python_version(),
                    "processor": platform.processor()},
        "planning_settings_at_scale": SCALE_PLANNING, "rows": rows, "details": details})
    try:
        target = FIGURES if not args.quick else out
        target.mkdir(parents=True, exist_ok=True)
        plot(rows, target)
    except ImportError:
        print("matplotlib not installed: figures skipped")
    print(f"Results written to {out}")


if __name__ == "__main__":
    main()
