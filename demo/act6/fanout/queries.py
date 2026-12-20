# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""The queries behind every number Beat 6 reports, run against data/*.csv.

  python3 queries.py            # all sections
  python3 queries.py ready      # one section: ready | proofs | reclaim | collisions | spend | stockouts

Each section prints a Markdown table. Nothing here talks to the cluster.
"""

import csv
import os
import statistics
import sys

import fanout_lib as fl

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
PART8_RECLAIM_S = 408.5  # Act 6 Beat 4, cross-zone reclaim -> first 200, Image streaming off


def rows(name):
    path = os.path.join(DATA, name)
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return list(csv.DictReader(f))


def num(v):
    return None if v in (None, "") else float(v)


def truthy(v):
    return str(v) == "True"


def p50(vals):
    vals = [v for v in vals if v is not None]
    return round(statistics.median(vals), 1) if vals else None


def mx(vals):
    vals = [v for v in vals if v is not None]
    return round(max(vals), 1) if vals else None


def table(header, body):
    print("| " + " | ".join(header) + " |")
    print("|" + "|".join("---" for _ in header) + "|")
    for r in body:
        print("| " + " | ".join("" if v is None else str(v) for v in r) + " |")
    print()


def fanout_rows():
    return [r for r in rows("pods.csv") if r["experiment"] in ("E1", "E2", "E3")]


def placed(rs):
    """Pods that got a node. A Pod left Pending by a stockout has no node and no measurements."""
    return [r for r in rs if r.get("node")]


def region_of(zone):
    return zone.rsplit("-", 1)[0] if zone else ""


def by_region(rs):
    """[('all', rs), (region, subset)...]; regions sorted, only listed when there is more than one."""
    regions = sorted({region_of(r.get("zone")) for r in rs if r.get("zone")})
    out = [("all", rs)]
    if len(regions) > 1:
        out += [(g, [r for r in rs if region_of(r.get("zone")) == g]) for g in regions]
    return out


def q_ready():
    """Ready and first-200 time after the scale command, per experiment and N (all regions, then per region)."""
    groups = {}
    for r in fanout_rows():
        groups.setdefault((r["experiment"], int(r["n"])), []).append(r)
    body = []
    for region in [g for g, _ in by_region(fanout_rows())]:
        for (exp, n), allrs in sorted(groups.items()):
            rs = [r for r in allrs if region == "all" or region_of(r.get("zone")) == region]
            if not placed(rs):
                continue
            body.append([region, exp, n, len({r["run_id"] for r in rs}), len(placed(rs)),
                         p50(num(r["node_ready_s"]) for r in rs), p50(num(r["pull_s"]) for r in rs),
                         p50(num(r["restored_s"]) for r in rs),
                         p50(num(r["ready_s"]) for r in rs), mx(num(r["ready_s"]) for r in rs),
                         p50(num(r["first_200_s"]) for r in rs), mx(num(r["first_200_s"]) for r in rs)])
    print("## Ready and first 200 per N (seconds after the 0->N scale command)\n")
    table(["region", "exp", "N", "runs", "pods placed", "node Ready p50", "pull p50", "sandbox restored p50",
           "Pod Ready p50", "Pod Ready max", "first 200 p50", "first 200 max"], body)

    # Restore phase alone: sandbox restored -> first 200, independent of node bring-up.
    body = []
    for (exp, n), rs in sorted(groups.items()):
        d = [num(r["first_200_s"]) - num(r["container_started_s"]) for r in rs
             if num(r["first_200_s"]) is not None and num(r["container_started_s"]) is not None]
        body.append([exp, n, p50(d), mx(d)])
    print("## Container start -> first 200 (restore + GPU state + first request), seconds\n")
    table(["exp", "N", "p50", "max"], body)


def q_proofs():
    """Part 8's three restore proofs plus the gVisor restore signal, per run."""
    body = []
    for r in placed(fanout_rows() + [r for r in rows("pods.csv") if r["experiment"] == "E4"]):
        body.append([r["run_id"], r["pod"], r["zone"], r["cpu_platform"], r["restore_event"], r["cold_markers"],
                     f'{r["etime_s"]} > {r["container_age_s"]}', r["gvisor_checkpoint"], r["restored"],
                     r["restore_failure"] or ""])
    print("## Restore proofs per Pod\n")
    table(["run", "pod", "zone", "CPU platform", "GKE restore event", "cold-start log lines",
           "pid-1 uptime > container age (s)", "/proc/gvisor/checkpoint", "restored", "restore failure"], body)
    allr = placed(fanout_rows())
    print(f"Fan-out Pods restored: {sum(truthy(r['restored']) for r in allr)}/{len(allr)} placed; "
          f"restore failures: {sum(1 for r in allr if r['restore_failure'])}; "
          f"CPU platforms seen: {sorted({r['cpu_platform'] for r in allr if r['cpu_platform']})}\n")


def q_reclaim():
    """E4: one of two replicas reclaimed; recovery = reclaim -> replacement's first 200."""
    rs = rows("reclaim.csv")
    body = [[r["run_id"], r["victim_zone"], r["zone"], r["fresh_node"], r["node_ready_s"], r["pull_s"],
             r["restored_s"], r["ready_s"], r["first_200_s"], r["restored"]] for r in rs]
    print("## Reclaim recovery with Image streaming (E4)\n")
    table(["run", "victim zone", "replacement zone", "fresh node", "node Ready", "pull", "sandbox restored",
           "Pod Ready", "first 200", "restored"], body)
    f = [num(r["first_200_s"]) for r in rs]
    if any(v is not None for v in f):
        med = p50(f)
        print(f"Recovery p50 {med} s, max {mx(f)} s, against {PART8_RECLAIM_S} s without streaming "
              f"({round(100 * (1 - med / PART8_RECLAIM_S))}% less at p50).\n")
        body = []
        for region, sub in by_region(rs):
            v = [num(r["first_200_s"]) for r in sub if num(r["first_200_s"]) is not None]
            m = p50(v)
            body.append([region, len(v), m, mx(v), f"{round(100 * (1 - m / PART8_RECLAIM_S))}%"])
        table(["region", "runs", "recovery p50", "recovery max", f"less than {PART8_RECLAIM_S} s at p50"], body)


ORIGIN_TOLERANCE_S = 10  # same as fanout_lib.collisions: origins this close are one process


def origin_starts(pods):
    """Absolute start time of each Pod's pid-1 process: t0 + container start + container age - pid-1 uptime."""
    out = []
    for r in pods:
        if all(r.get(k) not in (None, "") for k in ("t0", "container_started_s", "container_age_s", "etime_s")):
            out.append(fl.parse_ts(r["t0"]) + num(r["container_started_s"]) + num(r["container_age_s"])
                       - num(r["etime_s"]))
    return out


def clusters(values, tol):
    """Number of groups when sorted values more than tol apart start a new group."""
    vals = sorted(values)
    return sum(1 for i, v in enumerate(vals) if i == 0 or v - vals[i - 1] > tol)


def collision_summary(cs, pods):
    """Per state class over runs with N >= 2: runs, runs with a collision, values seen, unique values across runs.

    Unique values are counted over the union of every run's values, so a value shared by clones in different
    runs counts once. Process start time has no literal value per Pod; it is the number of distinct origin
    processes across all runs, from the same arithmetic fanout_lib.collisions uses within a run.
    """
    cs = [c for c in cs if int(c["n"]) >= 2]
    classes = {}
    for c in cs:
        classes.setdefault(c["state_class"], []).append(c)
    body = []
    for cls, items in sorted(classes.items()):
        if cls == "process_start_time":
            runs = {c["run_id"].split("@")[0] for c in items}
            unique = clusters(origin_starts([p for p in pods if p["run_id"] in runs]), ORIGIN_TOLERANCE_S)
        else:
            unique = len({v for c in items for v in c["values"].split(";") if v})
        body.append([cls, len(items), sum(truthy(c["collided"]) for c in items),
                     sum(int(c["total"]) for c in items), unique])
    return body


def q_collisions():
    """Per state class: how many runs had two or more clones carrying the same value."""
    body = collision_summary(rows("collisions.csv"), placed(rows("pods.csv")))
    print("## Collisions across clones, per state class (runs with N >= 2)\n")
    table(["state class", "runs", "runs with a collision", "values seen", "unique values across all runs"], body)
    allp = [r for r in rows("pods.csv") if r["trace1_id"]]
    print(f"Distinct first-request trace IDs across all {len(allp)} restored Pods in all runs: "
          f"{len({r['trace1_id'] for r in allp})}; second-request: {len({r['trace2_id'] for r in allp})}\n")


def q_spend():
    nodes = rows("node_cost.csv")
    by_run = {}
    for r in nodes:
        by_run.setdefault(r["run_id"], [0.0, 0.0])
        by_run[r["run_id"]][0] += float(r["seconds"])
        by_run[r["run_id"]][1] += float(r["usd"])
    body = [[k, len([n for n in nodes if n["run_id"] == k]), round(v[0] / 3600, 3), round(v[1], 2)]
            for k, v in sorted(by_run.items())]
    print("## GPU node-hours per run (Spot g2-standard-8, billing start = GCE instance creation)\n")
    table(["run", "nodes", "node-hours", "USD"], body)
    print(f"GPU total: {round(sum(float(r['seconds']) for r in nodes) / 3600, 3)} node-h, "
          f"${round(sum(float(r['usd']) for r in nodes), 2)}\n")
    other = rows("spend_other.csv")
    if other:
        table(["item", "quantity", "unit", "usd_per_unit", "usd"],
              [[o["item"], o["quantity"], o["unit"], o["usd_per_unit"], o["usd"]] for o in other])
        total = sum(float(r["usd"]) for r in nodes) + sum(float(o["usd"]) for o in other)
        print(f"Total spend: ${round(total, 2)}\n")


def q_stockouts():
    s = rows("stockouts.csv")
    print("## Spot capacity stockouts (runs that got no node in time)\n")
    table(["run", "t0", "N", "placed", "waited s", "detail"],
          [[r["run_id"], r["t0"], r["n"], r["placed"], r["waited_s"], r["failed_scaleups"][:90]] for r in s])


SECTIONS = {"ready": q_ready, "proofs": q_proofs, "reclaim": q_reclaim, "collisions": q_collisions,
            "spend": q_spend, "stockouts": q_stockouts}

if __name__ == "__main__":
    for name in sys.argv[1:] or SECTIONS:
        SECTIONS[name]()
