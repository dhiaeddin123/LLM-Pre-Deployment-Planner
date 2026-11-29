"""
ILP baseline for deployment_planner.py
======================================

A mixed-integer formulation of the same deployment problem that
deployment_planner.plan_app() solves, used as an experimental baseline.

The proposed planner decides, in sequence, one primary node per movable unit,
then adds replicas according to the SLA, then distributes load. This baseline
decides the complete replica set at once with binary variables

    x[u, n] = 1  iff  unit u has a replica on node n

subject to  sum_n x[u, n] = rho_u  (the replica count requested by the SLA) and
anti-affinity (one replica per node). Every constraint enforced by
deployment_planner.evaluate() is encoded:

  * CPU / memory / GPU / storage, utilization target and residual infrastructure
    left by previously planned applications;
  * runtime overhead per activated node;
  * replication semantics (load_split: CPU and traffic divided, per-replica
    overhead; mirrored: full CPU and storage and a full write copy per replica;
    partitioned: sharded storage);
  * followers co-located with the units they follow, including start-up peaks;
  * hardware co-location, network proximity and link bandwidth;
  * candidate restrictions (GPU / internet / strict assumptions / proximity to
    anchored peers), inherited from generate_candidates();
  * availability on the exact 1 - prod(1 - a) expression of the replica set;
  * assumption risk, cloud usage, maximum node utilization and load imbalance,
    all on residual infrastructure.

The score that is reported is ALWAYS produced by deployment_planner.evaluate()
on the resulting placement, so both planners are judged by the same function.
The load-imbalance component is a standard deviation and therefore non-linear;
it is handled with an outer-approximation loop of tangent cuts over the
dominant-utilization variables. The MIP objective is then a lower bound on the
exact score; solver_info reports the remaining gap.

Documented limitations (they raise instead of being silently ignored):
  * a communication edge with positive bandwidth and a replicated follower
    endpoint (the follower's host count depends on its supports, which would
    make the traffic share non-linear);
  * "primary" read semantics for a replicated source (no model uses it);
  * more than three requested replicas (availability expansion is capped at 3).

Usage (from the deployment directory):
    python ilp_planner.py
    python ilp_planner.py smart_surveillance
"""

from __future__ import annotations

import itertools
import json
import math
import statistics
import sys
import time

from ortools.linear_solver import pywraplp

from deployment_planner import (
    APPS,
    BASE,
    RES,
    Application,
    Infrastructure,
    evaluate,
    full_placement,
    generate_candidates,
    load_json,
    replication_model,
)

# evaluate() only flags a constraint when the violation exceeds 1e-12, while the
# MIP solver works with a ~1e-6 tolerance. Keep a small margin so that a solution
# reported by the solver is also accepted by evaluate().
FEAS_MARGIN = 1e-6


# --------------------------------------------------------------------------- #
# Data derived from the application and the policy
# --------------------------------------------------------------------------- #
def replica_targets(app, policy):
    """Replica count per movable unit, computed exactly like replicate()."""
    targets, notes = {}, {}
    for uid in app.movable:
        rule = app.sla.get("units", {}).get(uid, {})
        desired = int(rule.get("desired_replicas", 1))
        maximum = int(rule.get("max_replicas", desired))
        k = max(1, min(desired, maximum))
        sem = app.replication_semantics(uid, policy)
        if k > 1 and sem == "single":
            notes[uid] = ("stateful or persistent unit kept at one replica "
                          "(replication semantics is 'single')")
            k = 1
        targets[uid] = k
    return targets, notes


def per_replica_coefficients(app, policy, targets):
    """Resource demand of ONE replica of each unit, as accounted by evaluate()."""
    planning = policy["planning"]
    overhead = planning.get("per_replica_overhead", {}).get("cpu_cores", 0.0)
    coef = {}
    for uid in app.units:
        d = app.demand(uid, True)  # all movable candidates are comparable nodes
        base = {r: float(d[r]) for r in RES}
        if uid in app.followers:
            coef[uid] = {r: 0.0 for r in RES}
            coef[uid]["storage_gb"] = base["storage_gb"]
        elif uid in app.movable:
            k = targets[uid]
            sem = app.replication_semantics(uid, policy)
            model = replication_model(policy, sem) if k > 1 else None
            c = dict(base)
            if model and model["cpu"] == "split":
                c["cpu_cores"] = base["cpu_cores"] / k + overhead
            if model and model["storage"] == "split":
                c["storage_gb"] = base["storage_gb"] / k
            coef[uid] = c
        else:  # anchored unit
            coef[uid] = base
    return coef


# --------------------------------------------------------------------------- #
# Formulation
# --------------------------------------------------------------------------- #
class ILPFormulation:
    def __init__(self, app, infra, policy, candidates, time_limit_ms):
        self.started = time.perf_counter()
        self.deadline = self.started + time_limit_ms / 1000.0
        self.app = app
        self.infra = infra
        self.policy = policy
        self.planning = policy["planning"]
        self.objective = policy["objective"]

        self.solver = pywraplp.Solver.CreateSolver("SCIP")
        if self.solver is None:
            raise RuntimeError("SCIP is unavailable. Install OR-Tools with: pip install ortools")

        self.nodes = list(infra.nodes)
        self.fixed = dict(app.fixed)
        self.followers = set(app.followers)
        self.targets, self.target_notes = replica_targets(app, policy)
        self.coef = per_replica_coefficients(app, policy, self.targets)

        self.loc = {}
        for uid in app.movable:
            self.loc[uid] = list(candidates.get(uid, []))
        for uid, node in self.fixed.items():
            self.loc[uid] = [node]
        for uid in app.followers:
            nodes = []
            for support in app.units[uid]["follows"]:
                for node in self.loc.get(support, []):
                    if node not in nodes:
                        nodes.append(node)
            self.loc[uid] = nodes

        self.x = {}
        for uid in list(app.movable) + list(app.followers):
            for node in self.loc[uid]:
                self.x[uid, node] = self.solver.BoolVar(f"x_{uid}_{node}")

        self.load = {}
        self.active = {}
        self.y = {}
        self.dom = {}
        self.total_traffic_terms = []
        self.wan_terms = []
        self.latency_terms = []
        self.link_terms = {lid: [] for lid in infra.links}
        self.pool = []
        self._build()

    # -- helpers ------------------------------------------------------------ #
    def _sum(self, values):
        """Linear expression that also works when every value is a constant."""
        expr = self.solver.Sum([])
        for value in values:
            expr = expr + value
        return expr

    def _one(self):
        return self.solver.Sum([]) + 1.0

    def _eq(self, left, right):
        self.solver.Add(left <= right)
        self.solver.Add(left >= right)

    def X(self, uid, node):
        """Placement variable, or the constant 0/1 for anchored units."""
        if uid in self.fixed:
            return self.solver.Sum([]) + (1.0 if self.fixed[uid] == node else 0.0)
        return self.x.get((uid, node), self.solver.Sum([]) + 0.0)

    # -- model -------------------------------------------------------------- #
    def _build(self):
        solver = self.solver
        app = self.app
        infra = self.infra
        planning = self.planning
        ut = planning["utilization_target"]

        # 1. assignment and anti-affinity -----------------------------------
        for uid, k in self.targets.items():
            self._eq(self._sum([self.x[uid, n] for n in self.loc[uid]]), k)

        # 2. followers mirror the union of the hosts of their supports ------
        for uid in app.followers:
            supports = [s for s in app.units[uid]["follows"] if s in app.units]
            for node in self.loc[uid]:
                mirror = self._sum([self.X(s, node) for s in supports])
                solver.Add(self.x[uid, node] <= mirror)
                for s in supports:
                    solver.Add(self.x[uid, node] >= self.X(s, node))

        # 3. node activation (runtime overhead is charged once per node) ----
        for node in self.nodes:
            if not infra.nodes[node]["comparable"]:
                continue
            y = solver.BoolVar(f"y_{node}")
            self.y[node] = y
            fixed_here = 1.0 if node in self.fixed.values() else 0.0
            values = [self.X(u, node) for u in list(app.movable) + list(app.followers)]
            if fixed_here:
                solver.Add(y >= fixed_here)
            for value in values:
                solver.Add(y >= value)
            solver.Add(y <= self._sum(values + [fixed_here]))

        # 4. resource capacity with residual infrastructure -----------------
        mobile = list(app.movable) + list(app.followers)
        for node in self.nodes:
            if not infra.nodes[node]["comparable"]:
                continue
            for r in RES:
                constant = 0.0
                terms = []
                for uid, anchor in self.fixed.items():
                    if anchor == node:
                        constant += self.coef[uid][r]
                for uid in mobile:
                    c = self.coef[uid][r]
                    if c and (uid, node) in self.x:
                        terms.append(c * self.x[uid, node])
                runtime = planning["runtime_overhead_per_node"].get(r, 0.0)
                if runtime:
                    terms.append(runtime * self.y[node])
                expr = self._sum(terms) + constant
                self.load[node, r] = expr

                capacity = float(infra.capacity(node, r) or 0.0)
                used = float(infra.used[node][r])
                if capacity <= 0.0:
                    solver.Add(expr <= 0.0)
                    continue
                bound = constant + runtime
                for uid in mobile:
                    if (uid, node) in self.x:
                        bound += self.coef[uid][r]
                if bound <= 1e-12:
                    continue  # the load is identically zero: no check needed
                active = solver.BoolVar(f"active_{node}_{r}")
                self.active[node, r] = active
                solver.Add(expr <= bound * active)
                solver.Add(expr <= (ut * capacity - used - FEAS_MARGIN)
                           + bound * (self._one() - active))

        # 5. follower start-up peaks ----------------------------------------
        for uid in app.followers:
            peak = app.peak(uid)
            for node in self.loc[uid]:
                for r in ("cpu_cores", "memory_gb"):
                    value = peak.get(r)
                    if value is None:
                        continue
                    capacity = float(infra.capacity(node, r) or 0.0)
                    used = float(infra.used[node][r]) if infra.nodes[node]["comparable"] else 0.0
                    load = self.load.get((node, r), 0.0)
                    solver.Add(load + value * self.x[uid, node] <= capacity - used - FEAS_MARGIN)

        # 6. hardware co-location and network proximity ---------------------
        for edge in app.edges:
            if edge["boundary"] != "hardware":
                continue
            for node in self.nodes:
                self._eq(self.X(edge["s"], node), self.X(edge["t"], node))

        for uid in app.units:
            for condition in app.conds(uid, "network_proximity"):
                peer = condition.get("related_unit")
                level = condition.get("unit") or condition.get("value")
                if peer not in app.units or uid not in self.loc or peer not in self.loc:
                    continue
                for a in self.loc[uid]:
                    for b in self.loc[peer]:
                        if infra.proximity_ok(a, b, level):
                            continue
                        solver.Add(self.X(uid, a) + self.X(peer, b) <= 1.0)

        # 7. traffic, WAN traffic, latency and link bandwidth ----------------
        for index, edge in enumerate(app.edges):
            if edge["boundary"] == "hardware":
                continue  # evaluate() skips communication on co-located hardware edges
            source, target = edge["s"], edge["t"]
            if source not in app.units or target not in app.units:
                continue
            bandwidth = float(edge["bw"])
            weight = self.objective["latency_weights"].get(edge["latency"], 0.3)
            edge_latency = solver.NumVar(0.0, solver.infinity(), f"latency_{index}")
            self.latency_terms.append(weight * edge_latency)

            if bandwidth > 0.0 and (source in self.followers or target in self.followers):
                raise NotImplementedError(
                    "The ILP baseline cannot model positive traffic into/out of a "
                    f"replicated follower endpoint ({source}->{target})."
                )

            source_model = (replication_model(self.policy, app.replication_semantics(source, self.policy))
                            if source in app.movable else None)
            target_model = (replication_model(self.policy, app.replication_semantics(target, self.policy))
                            if target in app.movable else None)
            source_replicas = self.targets.get(source, 1)
            target_replicas = self.targets.get(target, 1)
            if source_model and source_model["reads"] == "primary" and source_replicas > 1:
                raise NotImplementedError(
                    f"'primary' read semantics of replicated source {source} is not modelled by the ILP."
                )
            divisor = 1 if (target_model and target_model["writes"] == "all_replicas") else target_replicas
            share = bandwidth / (source_replicas * divisor) if bandwidth > 0.0 else 0.0

            for a in self.loc[source]:
                for b in self.loc[target]:
                    if a == b:
                        continue  # a replica talking to itself uses no link
                    latency, path = infra.path(a, b)
                    if path is None:
                        solver.Add(self.X(source, a) + self.X(target, b) <= 1.0)
                        continue
                    q = solver.BoolVar(f"q_{index}_{a}_{b}")
                    solver.Add(q <= self.X(source, a))
                    solver.Add(q <= self.X(target, b))
                    solver.Add(q >= self.X(source, a) + self.X(target, b) - 1.0)
                    solver.Add(edge_latency >= latency * q)
                    if share:
                        self.total_traffic_terms.append(share * q)
                        for link in path:
                            self.link_terms[link].append(share * q)
                            if infra.links[link]["type"] == "wan":
                                self.wan_terms.append(share * q)

        for link, terms in self.link_terms.items():
            if not terms:
                continue
            capacity = float(infra.links[link]["bandwidth_mbps"])
            solver.Add(float(infra.link_used[link]) + self._sum(terms)
                       <= ut * capacity - FEAS_MARGIN)

        # 8. assumption risk -------------------------------------------------
        risk_terms = []
        for uid in app.movable:
            if not app.conds(uid, "verify_assumption"):
                continue
            original = app.units[uid]["original_host"]
            off = [self.x[uid, n] for n in self.loc[uid] if original is None or n != original]
            moved = solver.BoolVar(f"moved_{uid}")
            for value in off:
                solver.Add(moved >= value)
            solver.Add(moved <= self._sum(off))
            risk_terms.append(moved)

        # 9. availability on the exact replica-set expression ----------------
        target_availability = float(app.sla.get("availability_target", 0.0) or 0.0)
        hard = planning.get("availability_mode", "soft") == "hard"
        shortfall_terms = []
        for uid in app.movable:
            k = self.targets[uid]
            if k > 3:
                raise NotImplementedError(
                    f"Availability expansion for {k} replicas is not implemented (cap 3)."
                )
            available = {n: float(infra.nodes[n]["availability"]) for n in self.loc[uid]}
            expr = self._sum([available[n] * self.x[uid, n] for n in self.loc[uid]])
            if k >= 2:
                for a, b in itertools.combinations(self.loc[uid], 2):
                    both = solver.BoolVar(f"pair_{uid}_{a}_{b}")
                    solver.Add(both <= self.x[uid, a])
                    solver.Add(both <= self.x[uid, b])
                    solver.Add(both >= self.x[uid, a] + self.x[uid, b] - 1.0)
                    expr = expr - available[a] * available[b] * both
            if k >= 3:
                for a, b, c in itertools.combinations(self.loc[uid], 3):
                    all_three = solver.BoolVar(f"triple_{uid}_{a}_{b}_{c}")
                    solver.Add(all_three <= self.x[uid, a])
                    solver.Add(all_three <= self.x[uid, b])
                    solver.Add(all_three <= self.x[uid, c])
                    solver.Add(all_three >= self.x[uid, a] + self.x[uid, b] + self.x[uid, c] - 2.0)
                    expr = expr + available[a] * available[b] * available[c] * all_three
            if target_availability > 0.0:
                shortfall = solver.NumVar(0.0, solver.infinity(), f"shortfall_{uid}")
                solver.Add(shortfall >= target_availability - expr)
                shortfall_terms.append(shortfall)
                if hard:
                    solver.Add(expr >= target_availability + FEAS_MARGIN)

        # 10. dominant utilization per shared node ---------------------------
        self.pool = [n for n in self.nodes
                     if infra.nodes[n]["tier"] != "device" and infra.nodes[n]["comparable"]]
        for node in self.pool:
            dominant = solver.NumVar(0.0, solver.infinity(), f"dominant_{node}")
            self.dom[node] = dominant
            resources = [r for r in RES if float(infra.capacity(node, r) or 0.0) > 0.0]
            if not resources:
                solver.Add(dominant <= 0.0)
                continue
            for r in resources:
                capacity = float(infra.capacity(node, r))
                solver.Add(dominant >= (float(infra.used[node][r]) + self.load[node, r]) / capacity)
            selectors = [solver.BoolVar(f"dom_{node}_{r}") for r in resources]
            self._eq(self._sum(selectors), 1)
            for r, selector in zip(resources, selectors):
                capacity = float(infra.capacity(node, r))
                value = (float(infra.used[node][r]) + self.load[node, r]) / capacity
                solver.Add(dominant <= value + 10.0 * (self._one() - selector))

        maximum = solver.NumVar(0.0, solver.infinity(), "maximum_utilization")
        for dominant in self.dom.values():
            solver.Add(maximum >= dominant)
        self.maximum = maximum

        # 11. maximum device CPU utilization ---------------------------------
        device = solver.NumVar(0.0, solver.infinity(), "device_utilization")
        self.device = device
        for node in self.nodes:
            if infra.nodes[node]["tier"] != "device" or not infra.nodes[node]["comparable"]:
                continue
            capacity = float(infra.capacity(node, "cpu_cores") or 0.0)
            active = self.active.get((node, "cpu_cores"))
            if capacity <= 0.0 or active is None:
                continue
            value = (float(infra.used[node]["cpu_cores"]) + self.load[node, "cpu_cores"]) / capacity
            solver.Add(device >= value - 10.0 * (self._one() - active))

        # 12. objective ------------------------------------------------------
        weights = self.objective["weights"]
        normalization = self.objective["normalization"]
        key = {
            "network_traffic": "network_traffic_mbps",
            "wan_traffic": "wan_traffic_mbps",
            "latency": "latency_cost_ms",
            "device_load": "device_load",
            "load_imbalance": "load_imbalance",
            "cloud_usage": "cloud_usage_cores",
            "assumption_risk": "assumption_risk_units",
            "availability_shortfall": "availability_shortfall",
            "max_node_utilization": "max_node_utilization",
        }

        def factor(component):
            return weights[component] / normalization[key[component]]

        self.component_keys = list(key)

        before = []
        for node in self.pool:
            values = [float(infra.used[node][r]) / float(infra.capacity(node, r))
                      for r in RES if float(infra.capacity(node, r) or 0.0) > 0.0]
            before.append(max(values) if values else 0.0)
        stdev_before = statistics.pstdev(before) if len(before) > 1 else 0.0
        max_before = max(before) if before else 0.0

        self.imbalance = solver.NumVar(0.0, solver.infinity(), "stdev_utilization")
        cloud = [self.load[n, "cpu_cores"] for n in self.nodes
                 if infra.nodes[n]["tier"] == "cloud" and infra.nodes[n]["comparable"]]

        objective_terms = [
            factor("network_traffic") * self._sum(self.total_traffic_terms),
            factor("wan_traffic") * self._sum(self.wan_terms),
            factor("latency") * self._sum(self.latency_terms),
            factor("device_load") * device,
            factor("load_imbalance") * (self.imbalance - stdev_before),
            factor("cloud_usage") * self._sum(cloud),
            factor("assumption_risk") * self._sum(risk_terms),
            factor("availability_shortfall") * self._sum(shortfall_terms),
            factor("max_node_utilization") * (maximum - max_before),
        ]
        solver.Minimize(self._sum(objective_terms))

    # -- solve -------------------------------------------------------------- #
    def _extract(self):
        primary = {}
        for uid in self.app.movable:
            selected = [n for n in self.loc[uid] if self.x[uid, n].solution_value() > 0.5]
            if len(selected) != self.targets[uid]:
                return None
            primary[uid] = selected
        return primary

    def solve(self, max_iterations, tolerance):
        best_score, best_primary, best_details = None, None, None
        lower_bound, status_last, iterations = None, None, 0
        for iteration in range(max(1, max_iterations)):
            remaining = self.deadline - time.perf_counter()
            if remaining <= 0.0:
                break
            self.solver.SetTimeLimit(int(remaining * 1000))
            status = self.solver.Solve()
            status_last = status
            iterations = iteration + 1
            optimal = status == pywraplp.Solver.OPTIMAL
            if status not in (pywraplp.Solver.OPTIMAL, pywraplp.Solver.FEASIBLE):
                break
            if optimal:
                lower_bound = self.solver.Objective().Value()

            primary = self._extract()
            if primary is None:
                break
            feasibility, score, details = evaluate(
                self.app, self.infra, full_placement(self.app, primary, self.infra),
                self.policy, final=True,
            )
            if feasibility and (best_score is None or score < best_score - 1e-12):
                best_score, best_primary, best_details = score, primary, details

            if not optimal:
                break  # time limit: keep the incumbent and stop
            if best_score is not None and abs(best_score - lower_bound) <= tolerance * max(1.0, abs(best_score)):
                break

            dominant = [details["pool_dominant_utilization"][n] for n in self.pool]
            count = len(dominant)
            stdev = statistics.pstdev(dominant) if count > 1 else 0.0
            if stdev <= 1e-12:
                break  # the standard deviation cannot be improved below zero
            mean = sum(dominant) / count
            gradient = [(value - mean) / (count * stdev) for value in dominant]
            intercept = stdev - sum(g * v for g, v in zip(gradient, dominant))
            self.solver.Add(self.imbalance >= intercept + self._sum(
                [g * self.dom[n] for g, n in zip(gradient, self.pool)]
            ))

        time_limited = status_last == pywraplp.Solver.FEASIBLE
        gap = None
        if best_score is not None and lower_bound is not None:
            gap = max(0.0, (best_score - lower_bound) / max(1.0, abs(best_score)))

        info = {
            "status": ("optimal" if status_last == pywraplp.Solver.OPTIMAL else
                       "feasible_time_limit" if best_primary is not None else "infeasible"),
            "solver_status": status_last,
            "solver": "OR-Tools SCIP",
            "time_limited": time_limited,
            "oa_iterations": iterations,
            "lower_bound": lower_bound,
            "upper_bound": best_score,
            # Valid in both cases: adding tangent cuts only raises the master
            # optimum, so a bound from an earlier optimal master solve remains a
            # lower bound. When the last solve hit the time limit, the gap shows
            # how far the incumbent can still be from the true optimum.
            "gap": gap,
            "gap_basis": "oa_master_lower_bound" if gap is not None else None,
            "wall_time_ms": 1000.0 * (time.perf_counter() - self.started),
            "num_variables": self.solver.NumVariables(),
            "num_constraints": self.solver.NumConstraints(),
            "candidate_space": (math.prod(len(self.loc[u]) for u in self.app.movable)
                                if self.app.movable else 1),
            "replica_targets": dict(self.targets),
            "replication_notes": dict(self.target_notes),
            "objective_components_in_model": self.component_keys,
        }
        return best_primary, info, best_details


# --------------------------------------------------------------------------- #
# Planning one application
# --------------------------------------------------------------------------- #
def solve_ilp(app, infra, policy, candidates, time_limit_ms=120000,
              max_oa_iterations=25, tolerance=1e-3):
    started = time.perf_counter()
    formulation = ILPFormulation(app, infra, policy, candidates, time_limit_ms)
    primary, info, details = formulation.solve(max_oa_iterations, tolerance)
    info["wall_time_ms"] = 1000.0 * (time.perf_counter() - started)
    return primary, info, details


def plan_app_ilp(app, infra, policy, time_limit_ms=120000,
                 max_oa_iterations=25, tolerance=1e-3):
    started = time.perf_counter()
    candidates, rejected = generate_candidates(app, infra)
    primary, solver_info, _ = solve_ilp(
        app, infra, policy, candidates, time_limit_ms, max_oa_iterations, tolerance
    )

    result = {
        "application_id": app.name,
        "method": "ILP",
        "solver": "OR-Tools SCIP",
        "solver_info": solver_info,
        "candidate_nodes": candidates,
        "rejected_nodes": rejected,
    }
    if primary is None:
        result["status"] = "infeasible"
        result["explanation"] = "The ILP has no feasible replica assignment under the same constraints."
        return result

    placement = full_placement(app, primary, infra)
    feasible, score, details = evaluate(app, infra, placement, policy, final=True)
    result["primary_placement"] = primary
    result["placements"] = {uid: nodes for uid, nodes in placement.items()}
    result["objective"] = {
        "score": round(score, 6),
        "components": {k: round(v, 6) for k, v in details["components"].items()},
    }
    result["violations"] = details["violations"]
    result["node_utilization"] = {
        n: {r: round(v, 3) for r, v in u.items()} for n, u in details["node_util"].items()
    }
    result["link_load_mbps"] = {l: round(v, 6) for l, v in details["link_load"].items() if v > 0}
    result["sla_compliance"] = {
        "availability_mode": policy["planning"].get("availability_mode", "soft"),
        "availability_target": app.sla.get("availability_target", 0),
        "availability": {u: round(v, 5) for u, v in details["availability"].items()},
    }
    result["replication_notes"] = solver_info.get("replication_notes", {})
    result["replica_targets"] = solver_info.get("replica_targets", {})
    result["search"] = {
        "method": "ILP",
        "configurations_evaluated": None,
        "candidate_space": solver_info["candidate_space"],
        "num_variables": solver_info["num_variables"],
        "num_constraints": solver_info["num_constraints"],
        "oa_iterations": solver_info["oa_iterations"],
        "lower_bound": solver_info["lower_bound"],
        "gap": solver_info["gap"],
        "gap_basis": solver_info["gap_basis"],
        "time_limited": solver_info["time_limited"],
        "solver_status": solver_info["status"],
    }

    if not feasible:
        result["status"] = "infeasible_after_evaluation"
        result["explanation"] = (
            "The solver returned an assignment that the shared evaluator rejects; "
            "this indicates a formulation mismatch and must be investigated."
        )
        return result

    result["status"] = "feasible"

    for nid, loads in details["node_load"].items():
        for r in RES:
            infra.used[nid][r] += loads[r]
    for lid, load in details["link_load"].items():
        infra.link_used[lid] += load

    result["search"]["wall_time_ms"] = round(1000.0 * (time.perf_counter() - started), 3)
    return result


def main():
    limit = 120000
    arguments = sys.argv[1:]
    if "--time-limit-ms" in arguments:
        index = arguments.index("--time-limit-ms")
        limit = int(arguments[index + 1])
        del arguments[index:index + 2]

    infra = Infrastructure(load_json(BASE / "infrastructure.json"))
    policy = load_json(BASE / "sla_policy.json")
    applications = sorted(
        arguments or APPS,
        key=lambda name: policy["applications"].get(name, {}).get("priority", 99),
    )
    output = BASE / "output_ilp"
    output.mkdir(exist_ok=True)

    plans = {}
    for name in applications:
        app = Application(name, infra, policy)
        plan = plan_app_ilp(app, infra, policy, time_limit_ms=limit)
        plans[name] = plan
        with open(output / f"{name}.json", "w", encoding="utf-8") as handle:
            json.dump(plan, handle, indent=2)

        info = plan["solver_info"]
        print(f"\n=== {name}: {plan['status']}  ({info['status']}, "
              f"{info['num_variables']} vars, {info['num_constraints']} constraints, "
              f"{info['wall_time_ms']:.0f} ms)")
        for uid, nodes in plan.get("placements", {}).items():
            print(f"  {uid:<4} -> {', '.join(nodes)}")
        if "objective" in plan:
            print(f"  evaluated score {plan['objective']['score']}  |  "
                  + "  ".join(f"{k}={v:.3g}" for k, v in plan["objective"]["components"].items() if v))
            if info.get("gap") is not None:
                label = "time-limited bound" if info.get("time_limited") else "gap"
                print(f"  ILP lower bound {info['lower_bound']:.6f}  {label} {info['gap'] * 100:.3f}%")
        if plan.get("violations"):
            print(f"  violations: {plan['violations'][:3]}")

    summary = {
        "applications": list(plans),
        "node_usage": {n: {r: round(v, 3) for r, v in u.items() if v > 0}
                       for n, u in infra.used.items() if any(v > 0 for v in u.values())},
        "link_usage_mbps": {l: round(v, 6) for l, v in infra.link_used.items() if v > 0},
    }
    with open(output / "joint_plan_summary.json", "w", encoding="utf-8") as handle:
        json.dump(summary, handle, indent=2)
    print(f"\nILP results written to {output}")


if __name__ == "__main__":
    main()