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

"""Act 6 Beat 6 harness: restore one warm vLLM snapshot into N replicas.

Subcommands (run in order; see demo/act6/runbook.md, Beat 6):

  setup      apply the namespace, collector, prober, snapshot CRDs, Deployment
  snapshot   cold-start one Pod, snapshot it before any traffic, scale to 0
  run        scale 0->N and measure every clone (E1/E2 fresh nodes, E3 --warm)
  reclaim    two replicas up, preempt one node, time the replacement (E4)
  report     rebuild summary.csv and collisions.csv from pods.csv; node_cost.csv too with --node-hourly

Writes raw evidence (Pod/node JSON, events, logs, prober output) under
--raw-dir, and the sanitized CSVs under --out-dir. Sanitizing replaces the
project ID and project number with the placeholders the runbook uses.
"""

import argparse
import csv
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fanout_lib as fl  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
NS = "act6-fanout"
SEL = "app=vllm-fanout"
POOL = "l4-gvisor-spot"

POD_FIELDS = [
    "experiment", "run_id", "n", "rep", "t0", "pod", "node", "zone", "cpu_platform", "fresh_node",
    "node_created_s", "node_ready_s", "pod_created_s", "scheduled_s", "pull_s", "pulled_at_s",
    "container_started_s", "restored_s", "ready_s", "first_200_s", "restore_event", "cold_markers",
    "etime_s", "container_age_s", "etime_gt_age", "restored", "restore_failure", "gvisor_checkpoint",
    "hostname", "pod_ip", "req1_id", "req2_id", "trace1_id", "trace2_id",
]


def log(msg):
    print(f">>> {fl.iso(time.time())} {msg}", file=sys.stderr, flush=True)


def sh(args, check=True, timeout=600, stdin=None):
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, input=stdin)
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} -> {p.returncode}: {p.stderr.strip()[-2000:]}")
    return p.stdout


def kubectl(*args, **kw):
    return sh(["kubectl", *args], **kw)


def kjson(*args):
    return json.loads(kubectl(*args, "-o", "json"))


def wait_until(fn, timeout, interval=2, what="condition"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(interval)
    raise TimeoutError(f"timed out after {timeout}s waiting for {what}")


class Ctx:
    def __init__(self, a):
        self.a = a
        self.project = a.project
        self.number = sh(["gcloud", "projects", "describe", a.project, "--format=value(projectNumber)"]).strip()
        os.makedirs(a.raw_dir, exist_ok=True)
        os.makedirs(a.out_dir, exist_ok=True)

    def sanitize(self, v):
        if not isinstance(v, str):
            return v
        return v.replace(self.project, "example-sandbox").replace(self.number, "<PROJECT_NUMBER>")

    def append_csv(self, name, fields, rows):
        path = os.path.join(self.a.out_dir, name)
        new = not os.path.exists(path)
        with open(path, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            if new:
                w.writeheader()
            for r in rows:
                w.writerow({k: self.sanitize(r.get(k)) for k in fields})

    def save_raw(self, run_id, name, data):
        d = os.path.join(self.a.raw_dir, run_id)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, name), "w") as f:
            f.write(data if isinstance(data, str) else json.dumps(data, indent=1))


# --------------------------------------------------------------------------- pool

def pool_nodes():
    return kjson("get", "nodes", "-l", f"cloud.google.com/gke-nodepool={POOL}")["items"]


def record_nodes(ctx, run_id, seen):
    for n in pool_nodes():
        name = n["metadata"]["name"]
        if name not in seen:
            zone = n["metadata"]["labels"].get("topology.kubernetes.io/zone")
            gce = sh(["gcloud", "compute", "instances", "describe", name, "--zone", zone, "--project", ctx.project,
                      "--format=value(creationTimestamp)"], check=False).strip()
            seen[name] = {"node": name, "run_id": run_id, "created": n["metadata"]["creationTimestamp"],
                          "gce_created": fl.iso(fl.parse_ts(gce)) if gce else None, "zone": zone,
                          "image_streaming": n["metadata"]["labels"].get("cloud.google.com/gke-image-streaming")}
    return seen


def pool_to_zero(ctx, run_id, seen):
    """Scale the Deployment and the GPU pool to 0 and log each node's deletion time."""
    kubectl("-n", NS, "scale", "deployment/vllm", "--replicas=0")
    kubectl("-n", NS, "scale", "deployment/gpu-hold", "--replicas=0", check=False)
    wait_until(lambda: not kjson("-n", NS, "get", "pods", "-l", SEL)["items"], 600, what="vllm pods gone")
    record_nodes(ctx, run_id, seen)
    log("resizing GPU pool to 0")
    sh(["gcloud", "container", "clusters", "resize", ctx.a.cluster, "--node-pool", POOL, "--num-nodes", "0",
        "--region", ctx.a.region, "--project", ctx.project, "--quiet"], timeout=1800)
    deadline = time.time() + 1200
    while time.time() < deadline:
        live = {n["metadata"]["name"] for n in pool_nodes()}
        now = fl.iso(time.time())
        for name, rec in seen.items():
            if name not in live and not rec.get("deleted"):
                rec["deleted"] = now
        if not live:
            break
        time.sleep(5)
    done = [r for r in seen.values() if r.get("deleted")]
    ctx.append_csv("nodes.csv", ["node", "run_id", "zone", "image_streaming", "gce_created", "created", "deleted"],
                   done)
    left = [r["node"] for r in seen.values() if not r.get("deleted")]
    if left:
        raise RuntimeError(f"GPU nodes still present after resize: {left}")
    log(f"pool at 0 ({len(done)} node lifetimes logged)")


def gce_cpu_platform(ctx, node, zone):
    out = sh(["gcloud", "compute", "instances", "describe", node, "--zone", zone, "--project", ctx.project,
              "--format=value(cpuPlatform)"], check=False)
    return out.strip() or None


# --------------------------------------------------------------------------- probes

class Prober:
    """firstok.py running detached inside the prober Pod.

    A long-lived `kubectl exec` stream gets cut when a node is reclaimed (the
    websocket closes with 1006), which lost the probe output of two reclaim
    runs. The prober therefore writes its output and exit code to files in its
    own Pod, and the harness polls them with short execs that are safe to retry.
    """

    def __init__(self, run_id, n, exclude=(), kubectl_fn=None, interval=5):
        self.run_id, self.n, self.exclude = run_id, n, list(exclude)
        self.base = f"/tmp/firstok-{run_id}"
        self.kubectl = kubectl_fn or kubectl
        self.interval = interval

    def _sh(self, script, check=True):
        return self.kubectl("-n", NS, "exec", "prober", "--", "sh", "-c", script, check=check, timeout=60)

    def start(self):
        b = self.base
        self._sh(f"rm -f {b}.out {b}.err {b}.rc {b}.pid")
        args = (f"python3 /probe/firstok.py --n {self.n} --run-id {self.run_id} --namespace {NS} "
                f"--selector {SEL} --timeout 1500")
        if self.exclude:
            args += f" --exclude {','.join(self.exclude)}"
        # The pid file holds python's own pid, so kill() stops the prober and
        # `wait` still records its exit code.
        self._sh(f"nohup sh -c '{args} > {b}.out 2> {b}.err & echo $! > {b}.pid; wait $!; echo $? > {b}.rc' "
                 f"> /dev/null 2>&1 &")
        return self

    def poll(self):
        """Exit code once the prober finished, else None (also None on a dropped stream)."""
        try:
            out = self._sh(f"cat {self.base}.rc 2>/dev/null || true", check=False)
        except (RuntimeError, subprocess.TimeoutExpired):
            return None
        out = (out or "").strip()
        return int(out) if out.lstrip("-").isdigit() else None

    def read(self, suffix):
        return self._sh(f"cat {self.base}.{suffix}", check=False) or ""

    def kill(self):
        try:
            self._sh(f"kill $(cat {self.base}.pid) 2>/dev/null || true", check=False)
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            log(f"prober kill failed (it exits on its own timeout): {e}")


def prober_start(run_id, n, exclude=()):
    return Prober(run_id, n, exclude=exclude).start()


def prober_collect(proc, timeout=1700):
    deadline = time.time() + timeout
    while proc.poll() is None:
        if time.time() >= deadline:
            raise TimeoutError(f"prober {proc.run_id} did not finish in {timeout}s")
        time.sleep(proc.interval)
    for attempt in range(5):
        try:
            out, err = proc.read("out"), proc.read("err")
            break
        except (RuntimeError, subprocess.TimeoutExpired):
            if attempt == 4:
                raise
            time.sleep(proc.interval)
    recs = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    return {r["pod"]: r for r in recs if "pod" in r}, out + err


def exec_probe(pod):
    # The in-Pod watcher (see manifests/deployment.yaml) logged what
    # /proc/gvisor/checkpoint returned when the sandbox woke up.
    script = "hostname; ps -o etimes= -p 1 | tr -d ' '; cat /tmp/gvisor-checkpoint.log 2>/dev/null"
    before = time.time()
    out = kubectl("-n", NS, "exec", pod["metadata"]["name"], "-c", "vllm", "--", "sh", "-c", script,
                  check=False, timeout=60)
    lines = out.strip().splitlines()
    started = None
    for cs in pod["status"].get("containerStatuses", []) or []:
        started = fl.parse_ts((cs.get("state", {}).get("running") or {}).get("startedAt")) or started
    rec = {"hostname": lines[0] if lines else None, "raw": out}
    try:
        rec["etime_s"] = int(lines[1])
    except (IndexError, ValueError):
        rec["etime_s"] = None
    rec["container_age_s"] = round(before - started, 1) if started else None
    wake, value = fl.parse_checkpoint_log("\n".join(lines[2:]))
    rec["gvisor_wakeup"], rec["gvisor_checkpoint"] = wake, value or "none"
    return rec


def collector_spans(t0, request_ids, timeout=45):
    """Collector debug output since t0; waits until every probe request's span arrived."""
    deadline = time.time() + timeout
    text = ""
    while time.time() < deadline:
        text = kubectl("-n", NS, "logs", "deploy/otel-collector", f"--since-time={t0}", check=False)
        spans = fl.parse_collector_spans(text)
        if all(fl.trace_for(spans, rid) for rid in request_ids if rid):
            break
        time.sleep(3)
    return text, fl.parse_collector_spans(text)


def collect_run(ctx, meta, probes, prober_log, exclude=()):
    run_id, t0 = meta["run_id"], meta["t0"]
    ctx.save_raw(run_id, "prober.log", prober_log)
    pods = [p for p in kjson("-n", NS, "get", "pods", "-l", SEL)["items"]
            if p["metadata"]["name"] not in exclude and not p["metadata"].get("deletionTimestamp")]
    events = kjson("-n", NS, "get", "events")["items"]
    ctx.save_raw(run_id, "events.json", events)
    rids = [r.get(k) for r in probes.values() for k in ("req1_id", "req2_id")]
    collector, spans = collector_spans(t0, rids)
    ctx.save_raw(run_id, "collector.log", collector)
    # GKE emits "Successfully restored the pod" ~20 s after the Pod is Ready, so
    # wait for it (bounded) before judging the restore-event proof.
    names = [p["metadata"]["name"] for p in pods]

    def all_restore_events():
        evs = kjson("-n", NS, "get", "events")["items"]
        got = {e["involvedObject"].get("name") for e in evs if fl.RESTORE_OK.search(e.get("message", ""))}
        return evs if all(n in got for n in names) else None
    try:
        events = wait_until(all_restore_events, 120, interval=5, what="GKE restore events")
    except TimeoutError:
        events = kjson("-n", NS, "get", "events")["items"]
    ctx.save_raw(run_id, "events.json", events)
    rows = []
    for pod in pods:
        name = pod["metadata"]["name"]
        node_name = pod["spec"].get("nodeName")
        node = kjson("get", "node", node_name) if node_name else None
        pevents = [e for e in events if e["involvedObject"].get("name") == name]
        logs = kubectl("-n", NS, "logs", name, "-c", "vllm", check=False)
        execd = exec_probe(pod)
        zone = (node or {}).get("metadata", {}).get("labels", {}).get("topology.kubernetes.io/zone")
        execd["cpu_platform"] = gce_cpu_platform(ctx, node_name, zone) if node_name and zone else None
        for fname, data in (("pod", pod), ("node", node), ("events", pevents), ("exec", execd)):
            ctx.save_raw(run_id, f"{name}.{fname}.json", data)
        ctx.save_raw(run_id, f"{name}.log", logs)
        rows.append(fl.pod_row(meta, pod, pevents, node, probes.get(name), execd, spans, logs))
    ctx.append_csv("pods.csv", POD_FIELDS, rows)
    for r in rows:
        log(f"{r['pod']}: zone={r['zone']} fresh={r['fresh_node']} node_ready={r['node_ready_s']} "
            f"pull={r['pull_s']} restored={r['restored_s']} ready={r['ready_s']} first200={r['first_200_s']} "
            f"proofs(event={r['restore_event']} cold={r['cold_markers']} etime>age={r['etime_gt_age']}) "
            f"ckpt={r['gvisor_checkpoint']} trace1={r['trace1_id']} fail={r['restore_failure']}")
    return rows


# --------------------------------------------------------------------------- subcommands

def _tag(a):
    return getattr(a, "tag", "") or ""


def snapshot_run_id(a):
    return f"E0-snapshot{_tag(a)}"


def run_id_for(a):
    return f"{a.experiment}-n{a.n}-r{a.rep}{_tag(a)}"


def reclaim_run_id(a):
    return f"E4-r{a.rep}{_tag(a)}"


def render(path, **subs):
    with open(path) as f:
        text = f.read()
    for k, v in subs.items():
        text = text.replace(k, v)
    return text


def cmd_setup(ctx):
    m = os.path.join(HERE, "manifests")
    kubectl("apply", "-f", os.path.join(m, "namespace.yaml"))
    cm = kubectl("-n", NS, "create", "configmap", "fanout-probe",
                 f"--from-file={os.path.join(HERE, 'probe', 'firstok.py')}", "--dry-run=client", "-o", "yaml")
    kubectl("apply", "-f", "-", stdin=cm)
    for f in ("otel-collector.yaml", "prober.yaml", "gpu-hold.yaml"):
        kubectl("apply", "-f", os.path.join(m, f))
    snap = render(os.path.join(m, "podsnapshot.yaml"), SNAP_BUCKET_PLACEHOLDER=ctx.a.bucket)
    # Storage config and policy only; the trigger is applied by `snapshot`.
    docs = [d for d in snap.split("\n---\n") if "kind: PodSnapshotManualTrigger" not in d]
    kubectl("apply", "-f", "-", stdin="\n---\n".join(docs))
    dep = render(os.path.join(m, "deployment.yaml"), IMAGE_PLACEHOLDER=ctx.a.image)
    dep = dep.replace("  replicas: 1\n", "  replicas: 0\n", 1)
    kubectl("apply", "-f", "-", stdin=dep)
    kubectl("-n", NS, "wait", "--for=condition=Ready", "pod/prober", "--timeout=300s")
    kubectl("-n", NS, "rollout", "status", "deploy/otel-collector", "--timeout=300s")
    log("setup done")


def cmd_snapshot(ctx):
    run_id = snapshot_run_id(ctx.a)
    seen = {}
    t0 = time.time()
    meta = dict(experiment="E0", run_id=run_id, n=1, rep=1, t0=fl.iso(t0))
    kubectl("-n", NS, "scale", "deployment/vllm", "--replicas=1")
    pod = wait_until(lambda: next((p for p in kjson("-n", NS, "get", "pods", "-l", SEL)["items"]
                                   if fl.parse_ts(next((c.get("lastTransitionTime") for c in p["status"].get("conditions", [])
                                                        if c["type"] == "Ready" and c["status"] == "True"), None))), None),
                     2400, interval=5, what="cold Pod Ready")
    name = pod["metadata"]["name"]
    record_nodes(ctx, run_id, seen)
    log(f"cold Pod {name} Ready; no traffic sent. Triggering snapshot")
    logs = kubectl("-n", NS, "logs", name, "-c", "vllm", check=False)
    events = kjson("-n", NS, "get", "events")["items"]
    node = kjson("get", "node", pod["spec"]["nodeName"])
    ctx.save_raw(run_id, "cold.pod.json", pod)
    ctx.save_raw(run_id, "cold.log", logs)
    ctx.save_raw(run_id, "events.json", events)
    zone = node["metadata"]["labels"].get("topology.kubernetes.io/zone")
    cold = fl.pod_row(meta, pod, [e for e in events if e["involvedObject"].get("name") == name], node, None,
                      {"cpu_platform": gce_cpu_platform(ctx, pod["spec"]["nodeName"], zone)}, [], logs)
    trig = render(os.path.join(HERE, "manifests", "podsnapshot.yaml"), SNAP_BUCKET_PLACEHOLDER=ctx.a.bucket,
                  TARGET_POD_PLACEHOLDER=name)
    trig = [d for d in trig.split("\n---\n") if "kind: PodSnapshotManualTrigger" in d][0]
    existing = kubectl("-n", NS, "get", "podsnapshotmanualtrigger", "vllm-fanout-trigger", "-o", "json", check=False)
    resumed = bool(existing.strip()) and json.loads(existing)["spec"].get("targetPod") == name
    if resumed:
        log("trigger for this Pod already exists; resuming")
        ts = fl.parse_ts(json.loads(existing)["metadata"]["creationTimestamp"])
    else:
        kubectl("-n", NS, "delete", "podsnapshotmanualtrigger", "vllm-fanout-trigger", "--ignore-not-found")
        ts = time.time()
        kubectl("apply", "-f", "-", stdin=trig)

    def created():
        t = kjson("-n", NS, "get", "podsnapshotmanualtrigger", "vllm-fanout-trigger")
        ref = t.get("status", {}).get("snapshotCreated")
        return ref.get("name") if isinstance(ref, dict) else ref
    snap = wait_until(created, 1800, interval=5, what="snapshotCreated")

    def available():
        s = kjson("-n", NS, "get", "podsnapshot", snap)
        return s if fl.snapshot_ready_at(s) else None
    snapobj = wait_until(available, 1800, interval=5, what=f"PodSnapshot {snap} available")
    tdone = fl.snapshot_ready_at(snapobj)
    ctx.save_raw(run_id, "podsnapshot.json", snapobj)
    log(f"snapshot {snap} available after {round(tdone - ts, 1)} s; scaling to 0")
    kubectl("-n", NS, "scale", "deployment/vllm", "--replicas=0")
    size = fl.du_bytes(sh(["gcloud", "storage", "du", "-s", fl.snapshot_uri(ctx.a.bucket, snap)], check=False))
    pool_to_zero(ctx, run_id, seen)
    row = dict(snapshot=snap, cold_pod=name, zone=cold["zone"], cpu_platform=cold["cpu_platform"],
               cold_pull_s=cold["pull_s"], cold_ready_s=cold["ready_s"], cold_container_started_s=cold["container_started_s"],
               snapshot_seconds=round(tdone - ts, 1), snapshot_bytes=size, image=ctx.a.image)
    ctx.append_csv("snapshot.csv", list(row), [row])
    log(json.dumps(row))


def cmd_record_snapshot(ctx):
    """Rebuild the E0 snapshot.csv row from saved raw evidence and the live CRs."""
    run_id = snapshot_run_id(ctx.a)
    d = os.path.join(ctx.a.raw_dir, run_id)
    with open(os.path.join(d, "cold.pod.json")) as f:
        pod = json.load(f)
    with open(os.path.join(d, "events.json")) as f:
        events = json.load(f)
    with open(os.path.join(d, "cold.log")) as f:
        logs = f.read()
    name = pod["metadata"]["name"]
    trig = kjson("-n", NS, "get", "podsnapshotmanualtrigger", "vllm-fanout-trigger")
    snap = trig["status"]["snapshotCreated"]["name"]
    snapobj = kjson("-n", NS, "get", "podsnapshot", snap)
    ctx.save_raw(run_id, "podsnapshot.json", snapobj)
    ctx.save_raw(run_id, "trigger.json", trig)
    ts = fl.parse_ts(trig["metadata"]["creationTimestamp"])
    tdone = fl.snapshot_ready_at(snapobj)
    checkpointed = next((fl.parse_ts(c["lastTransitionTime"]) for c in snapobj["status"]["conditions"]
                         if c["type"] == "Checkpoint" and c["status"] == "True"), None)
    labels = snapobj["metadata"].get("labels", {})
    t0 = fl.parse_ts(pod["metadata"]["creationTimestamp"])
    meta = dict(experiment="E0", run_id=run_id, n=1, rep=1, t0=fl.iso(t0))
    pev = [e for e in events if e["involvedObject"].get("name") == name]
    node = {"metadata": {"labels": {"topology.kubernetes.io/zone": None}}}
    cold = fl.pod_row(meta, pod, pev, node, None, {}, [], logs)
    size = fl.du_bytes(sh(["gcloud", "storage", "du", "-s", fl.snapshot_uri(ctx.a.bucket, snap)], check=False))
    row = dict(snapshot=snap, cold_pod=name, node_cpu_features_label=labels.get("podsnapshot.gke.io/node-cpu-features"),
               node_version=labels.get("podsnapshot.gke.io/node-version"),
               gpu_driver=labels.get("podsnapshot.gke.io/node-driver-version"),
               cold_pull_s=cold["pull_s"], cold_container_started_s=cold["container_started_s"],
               cold_ready_s=cold["ready_s"],
               trigger_to_checkpoint_s=round(checkpointed - ts, 1) if checkpointed else None,
               trigger_to_available_s=round(tdone - ts, 1),
               snapshot_bytes=size, image=ctx.a.image)
    ctx.append_csv("snapshot.csv", list(row), [row])
    log(json.dumps(row))
    pool_to_zero(ctx, run_id, {})


def ensure_zero(ctx):
    if pool_nodes():
        log("GPU pool not at 0; scaling down first")
        pool_to_zero(ctx, "pre-clean", {})


def warm_nodes(ctx, n, run_id, seen, limit):
    """Bring up n empty GPU nodes; False (after scaling the holders to 0) on a stockout."""
    kubectl("-n", NS, "scale", "deployment/gpu-hold", f"--replicas={n}")
    t0 = time.time()

    def running():
        pods = kjson("-n", NS, "get", "pods", "-l", "app=gpu-hold")["items"]
        ok = [p for p in pods if p["status"].get("phase") == "Running"]
        return len(ok) == n and len({p["spec"]["nodeName"] for p in ok}) == n
    try:
        wait_until(running, limit, interval=5, what=f"{n} warm GPU nodes")
    except TimeoutError:
        pods = kjson("-n", NS, "get", "pods", "-l", "app=gpu-hold")["items"]
        placed = sum(1 for p in pods if p["spec"].get("nodeName"))
        rec = dict(run_id=run_id, t0=fl.iso(t0), n=n, placed=placed, waited_s=round(time.time() - t0, 1),
                   failed_scaleups="warm-node hold (E3): not all nodes came up")
        ctx.append_csv("stockouts.csv", list(rec), [rec])
        log(f"STOCKOUT {run_id}: {placed}/{n} warm nodes after {rec['waited_s']} s")
        record_nodes(ctx, run_id, seen)
        kubectl("-n", NS, "scale", "deployment/gpu-hold", "--replicas=0")
        return False
    record_nodes(ctx, run_id, seen)
    kubectl("-n", NS, "scale", "deployment/gpu-hold", "--replicas=0")
    wait_until(lambda: not kjson("-n", NS, "get", "pods", "-l", "app=gpu-hold")["items"], 300, what="hold pods gone")
    log(f"{n} warm nodes up and empty")
    return True


def stockout_watch(ctx, run_id, t0, n, proc, limit, exclude=()):
    """Abort a run when any Pod sits unscheduled for more than `limit` seconds.

    Watches for the whole run, not only the initial placement, so a Pod that a
    Spot preemption pushes back to Pending (and that cannot get a new node) also
    ends the run. Returns the stockout record (after killing the prober), or
    None once the prober finishes. Stockouts are logged to stockouts.csv.
    """
    while proc.poll() is None:
        pods = [p for p in kjson("-n", NS, "get", "pods", "-l", SEL)["items"]
                if p["metadata"]["name"] not in exclude and not p["metadata"].get("deletionTimestamp")]
        now = time.time()
        stuck = [p for p in pods if not p["spec"].get("nodeName")
                 and now - max(t0, fl.parse_ts(p["metadata"]["creationTimestamp"])) > limit]
        if stuck:
            break
        time.sleep(10)
    else:
        return None
    events = kjson("-n", NS, "get", "events")["items"]
    msgs = sorted({e.get("message", "")[:160] for e in events
                   if e.get("reason") in ("FailedScaleUp", "Preempting", "NodeNotReady")
                   and (fl.event_time(e) or 0) >= t0})
    placed = sum(1 for p in pods if p["spec"].get("nodeName"))
    proc.kill()
    rec = dict(run_id=run_id, t0=fl.iso(t0), n=n, placed=placed, waited_s=round(time.time() - t0, 1),
               failed_scaleups=" | ".join(msgs))
    ctx.append_csv("stockouts.csv", list(rec), [rec])
    log(f"STOCKOUT {run_id}: {placed}/{n} Pods placed after {rec['waited_s']} s: {rec['failed_scaleups']}")
    return rec


def stockout_watch_replacement(ctx, run_id, t0, exclude, proc, limit):
    """The reclaim replacement Pod, watched the same way."""
    return stockout_watch(ctx, run_id, t0, 1, proc, limit, exclude=exclude)


def cmd_run(ctx):
    a = ctx.a
    exp = a.experiment
    run_id = run_id_for(a)
    seen = {}
    ensure_zero(ctx)
    if a.warm and not warm_nodes(ctx, a.n, run_id, seen, a.capacity_timeout):
        pool_to_zero(ctx, run_id, seen)
        return 2
    proc = prober_start(run_id, a.n)
    time.sleep(2)
    t0 = time.time()
    meta = dict(experiment=exp, run_id=run_id, n=a.n, rep=a.rep, t0=fl.iso(t0))
    log(f"{run_id}: t0, scaling 0->{a.n}")
    kubectl("-n", NS, "scale", "deployment/vllm", f"--replicas={a.n}")
    if stockout_watch(ctx, run_id, t0, a.n, proc, a.capacity_timeout):
        record_nodes(ctx, run_id, seen)
        pool_to_zero(ctx, run_id, seen)
        return 2
    probes, plog = prober_collect(proc)
    record_nodes(ctx, run_id, seen)
    rows = collect_run(ctx, meta, probes, plog)
    pool_to_zero(ctx, run_id, seen)
    return rows


def cmd_reclaim(ctx):
    a = ctx.a
    run_id = reclaim_run_id(a)
    seen = {}
    ensure_zero(ctx)
    proc = prober_start(run_id + "-up", 2)
    time.sleep(2)
    t_up = time.time()
    kubectl("-n", NS, "scale", "deployment/vllm", "--replicas=2")
    if stockout_watch(ctx, run_id + "-up", t_up, 2, proc, a.capacity_timeout):
        record_nodes(ctx, run_id, seen)
        pool_to_zero(ctx, run_id, seen)
        return 2
    probes, plog = prober_collect(proc)
    record_nodes(ctx, run_id, seen)
    up_meta = dict(experiment="E4-up", run_id=run_id + "-up", n=2, rep=a.rep, t0=fl.iso(t_up))
    collect_run(ctx, up_meta, probes, plog)
    pods = kjson("-n", NS, "get", "pods", "-l", SEL)["items"]
    victim = sorted(pods, key=lambda p: p["metadata"]["name"])[0]
    node = kjson("get", "node", victim["spec"]["nodeName"])
    zone = node["metadata"]["labels"]["topology.kubernetes.io/zone"]
    exclude = [p["metadata"]["name"] for p in pods]
    proc = prober_start(run_id, 1, exclude=exclude)
    time.sleep(2)
    t0 = time.time()
    log(f"{run_id}: t0, simulate-maintenance-event on {node['metadata']['name']} ({zone}), victim {victim['metadata']['name']}")
    sim = subprocess.Popen(["gcloud", "compute", "instances", "simulate-maintenance-event", node["metadata"]["name"],
                            "--zone", zone, "--project", ctx.project, "--async"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    # The replacement may wait on Spot capacity like any fresh node; a reclaim
    # that cannot be replaced within the timeout is itself the finding.
    stock = stockout_watch_replacement(ctx, run_id, t0, exclude, proc, max(a.capacity_timeout, 900))
    sim_out = sim.communicate(timeout=120)
    ctx.save_raw(run_id, "simulate.log", "".join(sim_out))
    if stock:
        record_nodes(ctx, run_id, seen)
        pool_to_zero(ctx, run_id, seen)
        return 2
    probes, plog = prober_collect(proc)
    record_nodes(ctx, run_id, seen)
    meta = dict(experiment="E4", run_id=run_id, n=1, rep=a.rep, t0=fl.iso(t0))
    rows = collect_run(ctx, meta, probes, plog, exclude=exclude)
    for r in rows:
        r["victim_pod"], r["victim_node"], r["victim_zone"] = victim["metadata"]["name"], node["metadata"]["name"], zone
    ctx.append_csv("reclaim.csv", ["run_id", "rep", "t0", "victim_pod", "victim_node", "victim_zone", "pod", "node",
                                   "zone", "fresh_node", "node_ready_s", "pull_s", "restored_s", "ready_s",
                                   "first_200_s", "restored", "restore_failure"], rows)
    pool_to_zero(ctx, run_id, seen)


def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return list(csv.DictReader(f))


def write_csv(path, rows):
    if not rows:
        return
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def cmd_report(a):
    pods = read_csv(os.path.join(a.out_dir, "pods.csv"))
    write_csv(os.path.join(a.out_dir, "summary.csv"), fl.summarize(pods))
    write_csv(os.path.join(a.out_dir, "collisions.csv"), fl.collisions(pods))
    cost_path = os.path.join(a.out_dir, "node_cost.csv")
    if a.node_hourly > 0:
        cost = fl.node_cost(read_csv(os.path.join(a.out_dir, "nodes.csv")), a.node_hourly,
                            fl.parse_region_rates(a.node_hourly_region))
        write_csv(cost_path, cost)
    else:
        # No rate given: keep the priced node_cost.csv rather than rewrite it at $0.
        cost = read_csv(cost_path)
    total = sum(float(r["usd"]) for r in cost)
    hours = sum(float(r["seconds"]) for r in cost) / 3600
    print(json.dumps({"gpu_node_hours": round(hours, 3), "gpu_node_usd": round(total, 2)}))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--project", default=os.environ.get("PROJECT"))
    p.add_argument("--cluster", default="act6-fanout")
    p.add_argument("--region", default="us-central1")
    p.add_argument("--bucket", default=os.environ.get("SNAP_BUCKET"))
    p.add_argument("--image", default=os.environ.get("VLLM_IMAGE"))
    p.add_argument("--raw-dir", default=os.environ.get("FANOUT_RAW", os.path.join(HERE, "raw")))
    p.add_argument("--out-dir", default=os.path.join(HERE, "data"))
    p.add_argument("--node-hourly", type=float, default=0.0,
                   help="spot g2-standard-8 USD/h; report reprices node_cost.csv only when > 0")
    p.add_argument("--node-hourly-region", default="",
                   help="per-region overrides of --node-hourly, e.g. europe-west1=0.534376")
    p.add_argument("--tag", default="", help="suffix for run IDs, e.g. -euw1 for runs in a second region")
    p.add_argument("--capacity-timeout", type=int, default=600,
                   help="seconds to wait for Spot capacity before logging a stockout and aborting the run")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup")
    sub.add_parser("snapshot")
    sub.add_parser("record-snapshot")
    r = sub.add_parser("run")
    r.add_argument("--experiment", required=True)
    r.add_argument("--n", type=int, required=True)
    r.add_argument("--rep", type=int, required=True)
    r.add_argument("--warm", action="store_true")
    rc = sub.add_parser("reclaim")
    rc.add_argument("--rep", type=int, required=True)
    sub.add_parser("report")
    a = p.parse_args(argv)
    if a.cmd == "report":
        return cmd_report(a)
    ctx = Ctx(a)
    cmds = {"setup": cmd_setup, "snapshot": cmd_snapshot, "record-snapshot": cmd_record_snapshot, "run": cmd_run,
            "reclaim": cmd_reclaim}
    try:
        rc = cmds[a.cmd](ctx)
    except BaseException:
        # Never leave GPU nodes billing behind a crashed or interrupted run.
        if a.cmd in ("snapshot", "run", "reclaim"):
            log("run failed; scaling vllm, gpu-hold and the GPU pool to 0")
            try:
                pool_to_zero(ctx, f"{a.cmd}-aborted", {})
            except Exception as e:  # noqa: BLE001 - report, keep the original error
                log(f"cleanup failed, check the pool by hand: {e}")
        raise
    return rc if isinstance(rc, int) else 0


if __name__ == "__main__":
    sys.exit(main())
