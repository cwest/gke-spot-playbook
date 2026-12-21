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

"""Do vLLM clones restored from one Pod snapshot sample the same tokens?

Subcommands (run in order; see demo/act6/sampling-rng-after-restore.md):

  setup                  namespaces, hook ConfigMap, snapshot CRDs, Deployments (replicas 0)
  snapshot --arm A       cold-start one Pod in act6-rng, snapshot it before any request, scale to 0
  clones --arm A --n N   restore N fresh Pods from that snapshot, one at a time, and probe each
  cold --n N             N cold-started Pods in act6-rng-cold (no snapshot), probed the same way
  report                 compare outputs.csv and print the verdicts

Arms: baseline (hook only logs the restore), fix-cuda (hook reseeds the CUDA
generator on restore) and fix-all (hook reseeds random, NumPy, torch and CUDA).
Each probe sends the unseeded request REPS times, the seeded control REPS
times, then the unseeded request with top_k=-1 REPS times, from inside the Pod.
Raw evidence goes under --raw-dir; the sanitized CSVs under --out-dir.
"""

import argparse
import csv
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "fanout"))
import fanout_lib as fl  # noqa: E402
import rng_lib as rl  # noqa: E402

NS = "act6-rng"
NS_COLD = "act6-rng-cold"
SEL = "app=vllm-rng"
MODES = rl.ARMS
POD_FIELDS = ["phase", "arm", "replica", "pod", "node", "zone", "created", "ready_s", "restore_event",
              "cold_markers", "etime_s", "container_age_s", "restored", "cuda_state_at_restore", "reseeded"]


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


def wait_until(fn, timeout, interval=3, what="condition"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(interval)
    raise TimeoutError(f"timed out after {timeout}s waiting for {what}")


def render(path, **subs):
    with open(path) as f:
        text = f.read()
    for k, v in subs.items():
        text = text.replace(k, v)
    return text


class Ctx:
    def __init__(self, a):
        self.a = a
        self.number = sh(["gcloud", "projects", "describe", a.project, "--format=value(projectNumber)"]).strip()
        os.makedirs(a.raw_dir, exist_ok=True)
        os.makedirs(a.out_dir, exist_ok=True)

    def sanitize(self, v):
        if not isinstance(v, str):
            return v
        return v.replace(self.a.project, "example-sandbox").replace(self.number, "<PROJECT_NUMBER>")

    def append_csv(self, name, fields, rows):
        path = os.path.join(self.a.out_dir, name)
        new = not os.path.exists(path)
        with open(path, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            if new:
                w.writeheader()
            for r in rows:
                w.writerow({k: self.sanitize(r.get(k)) for k in fields})

    def save_raw(self, sub, name, data):
        d = os.path.join(self.a.raw_dir, sub)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, name), "w") as f:
            f.write(data if isinstance(data, str) else json.dumps(data, indent=1))


def live_pods(ns):
    return [p for p in kjson("-n", ns, "get", "pods", "-l", SEL)["items"] if not p["metadata"].get("deletionTimestamp")]


def ready_pod(ns, exclude=()):
    for p in live_pods(ns):
        if p["metadata"]["name"] in exclude:
            continue
        for c in p["status"].get("conditions", []) or []:
            if c["type"] == "Ready" and c["status"] == "True":
                return p
    return None


def scale(ns, n):
    kubectl("-n", ns, "scale", "deployment/vllm", f"--replicas={n}")
    if n == 0:
        wait_until(lambda: not kjson("-n", ns, "get", "pods", "-l", SEL)["items"], 600, what=f"{ns} pods gone")


# --------------------------------------------------------------------------- subcommands

def cmd_setup(ctx):
    m = os.path.join(HERE, "manifests")
    kubectl("apply", "-f", os.path.join(m, "namespace.yaml"))
    for ns in (NS, NS_COLD):
        cm = kubectl("-n", ns, "create", "configmap", "rng-hook",
                     f"--from-file={os.path.join(HERE, 'hook', 'sitecustomize.py')}", "--dry-run=client", "-o", "yaml")
        kubectl("apply", "-f", "-", stdin=cm)
        dep = render(os.path.join(m, "deployment.yaml"), IMAGE_PLACEHOLDER=ctx.a.image, NAMESPACE_PLACEHOLDER=ns)
        kubectl("apply", "-f", "-", stdin=dep)
    snap = render(os.path.join(m, "podsnapshot.yaml"), SNAP_BUCKET_PLACEHOLDER=ctx.a.bucket)
    docs = [d for d in snap.split("\n---\n") if "kind: PodSnapshotManualTrigger" not in d]
    kubectl("apply", "-f", "-", stdin="\n---\n".join(docs))
    log("setup done")


def cmd_snapshot(ctx):
    arm = ctx.a.arm
    sub = f"snapshot-{arm}"
    scale(NS, 0)
    # A new arm must cold-start: drop every earlier snapshot first (env is not
    # in the snapshot spec hash, so the old one would otherwise be restored).
    for s in kjson("-n", NS, "get", "podsnapshots.podsnapshot.gke.io")["items"]:
        ctx.save_raw(sub, f"deleted-{s['metadata']['name']}.json", s)
        kubectl("-n", NS, "delete", "podsnapshots.podsnapshot.gke.io", s["metadata"]["name"], "--wait=true", timeout=900)
    for t in kjson("-n", NS, "get", "podsnapshotmanualtrigger")["items"]:
        kubectl("-n", NS, "delete", "podsnapshotmanualtrigger", t["metadata"]["name"])
    kubectl("-n", NS, "set", "env", "deployment/vllm", *[f"{k}={v}" for k, v in rl.arm_env(arm).items()])
    t0 = time.time()
    kubectl("-n", NS, "scale", "deployment/vllm", "--replicas=1")
    pod = wait_until(lambda: ready_pod(NS), 2400, interval=5, what="cold Pod Ready")
    name = pod["metadata"]["name"]
    log(f"cold Pod {name} Ready after {round(time.time() - t0, 1)} s; no request sent. Triggering snapshot")
    logs = kubectl("-n", NS, "logs", name, "-c", "vllm", check=False)
    ctx.save_raw(sub, "cold.pod.json", pod)
    ctx.save_raw(sub, "cold.log", logs)
    ctx.save_raw(sub, "cold.versions.txt", versions(NS, name))
    trig = render(os.path.join(HERE, "manifests", "podsnapshot.yaml"), SNAP_BUCKET_PLACEHOLDER=ctx.a.bucket,
                  TARGET_POD_PLACEHOLDER=name, TRIGGER_PLACEHOLDER=f"vllm-rng-{arm}")
    trig = [d for d in trig.split("\n---\n") if "kind: PodSnapshotManualTrigger" in d][0]
    ts = time.time()
    kubectl("apply", "-f", "-", stdin=trig)

    def created():
        t = kjson("-n", NS, "get", "podsnapshotmanualtrigger", f"vllm-rng-{arm}")
        ref = t.get("status", {}).get("snapshotCreated")
        return ref.get("name") if isinstance(ref, dict) else ref
    snap = wait_until(created, 1800, interval=5, what="snapshotCreated")
    snapobj = wait_until(lambda: (lambda s: s if fl.snapshot_ready_at(s) else None)(
        kjson("-n", NS, "get", "podsnapshot", snap)), 1800, interval=5, what=f"PodSnapshot {snap} available")
    ctx.save_raw(sub, "podsnapshot.json", snapobj)
    took = round(fl.snapshot_ready_at(snapobj) - ts, 1)
    scale(NS, 0)
    size = fl.du_bytes(sh(["gcloud", "storage", "du", "-s", fl.snapshot_uri(ctx.a.bucket, snap)], check=False))
    labels = snapobj["metadata"].get("labels", {})
    row = dict(arm=arm, snapshot=snap, cold_pod=name, trigger_to_available_s=took, snapshot_bytes=size,
               node_version=labels.get("podsnapshot.gke.io/node-version"),
               gpu_driver=labels.get("podsnapshot.gke.io/node-driver-version"), image=ctx.a.image)
    ctx.append_csv("snapshots.csv", list(row), [row])
    log(json.dumps(row))


def versions(ns, pod):
    script = ("python3 -c 'import vllm, torch; print(\"vllm\", vllm.__version__); print(\"torch\", torch.__version__, "
              "\"cuda\", torch.version.cuda)'; nvidia-smi --query-gpu=name,driver_version --format=csv,noheader; "
              "uname -a; cat /proc/version")
    return kubectl("-n", ns, "exec", pod, "-c", "vllm", "--", "sh", "-c", script, check=False, timeout=120)


def probe(ctx, phase, arm, replica, ns, exclude):
    t0 = time.time()
    kubectl("-n", ns, "scale", "deployment/vllm", "--replicas=1")
    pod = wait_until(lambda: ready_pod(ns, exclude), 2400, interval=3, what=f"{replica} Ready")
    name = pod["metadata"]["name"]
    ready_s = round(time.time() - t0, 1)
    sub = f"{phase}-{arm}"
    out = kubectl("-n", ns, "exec", "-i", name, "-c", "vllm", "--", "python3", "-",
                  stdin=rl.probe_script(ctx.a.reps, rl.SEED), timeout=900)
    recs = rl.parse_probe_output(out)
    want_n = len(rl.probe_plan(ctx.a.reps))
    if len(recs) != want_n:
        raise RuntimeError(f"{name}: expected {want_n} completions, got {len(recs)}")
    ctx.save_raw(sub, f"{replica}.completions.jsonl", out)
    rows = [rl.output_row(phase=f"cold-{arm}" if phase == "cold" else f"restore-{arm}", replica=replica, pod=name,
                          kind=r["kind"], rep=r["rep"], text=r["text"], request_id=r.get("id")) for r in recs]
    ctx.append_csv("outputs.csv", rl.ROW_FIELDS, rows)
    # Restore proofs and the hook's view of the CUDA generator at restore.
    ex = kubectl("-n", ns, "exec", name, "-c", "vllm", "--", "sh", "-c",
                 "ps -o etimes= -p 1 | tr -d ' '; echo ---; cat /tmp/rng-reseed.log 2>/dev/null", check=False)
    etime_txt, _, hook_log = ex.partition("---\n")
    pod = kjson("-n", ns, "get", "pod", name)
    started = None
    for cs in pod["status"].get("containerStatuses", []) or []:
        started = fl.parse_ts((cs.get("state", {}).get("running") or {}).get("startedAt")) or started
    events = [e for e in kjson("-n", ns, "get", "events")["items"] if e["involvedObject"].get("name") == name]
    if phase != "cold":
        try:
            events = wait_until(lambda: (lambda evs: evs if any(fl.RESTORE_OK.search(e.get("message", "")) for e in evs)
                                         else None)([e for e in kjson("-n", ns, "get", "events")["items"]
                                                     if e["involvedObject"].get("name") == name]),
                                90, interval=5, what="restore event")
        except TimeoutError:
            pass
    logs = kubectl("-n", ns, "logs", name, "-c", "vllm", check=False)
    node = kjson("get", "node", pod["spec"]["nodeName"])
    for fname, data in (("pod", pod), ("events", events), ("node", node)):
        ctx.save_raw(sub, f"{replica}.{fname}.json", data)
    ctx.save_raw(sub, f"{replica}.log", logs)
    ctx.save_raw(sub, f"{replica}.hook.log", hook_log)
    ctx.save_raw(sub, f"{replica}.versions.txt", versions(ns, name))
    try:
        etime = int(etime_txt.strip())
    except ValueError:
        etime = None
    age = round(time.time() - started, 1) if started else None
    state = [ln.split("state at restore: ", 1)[1] for ln in hook_log.splitlines() if "state at restore: " in ln]
    reseeded = [ln.split("reseeded ", 1)[1] for ln in hook_log.splitlines() if " reseeded " in ln]
    restore_event = any(fl.RESTORE_OK.search(e.get("message", "")) for e in events)
    row = dict(phase=phase, arm=arm, replica=replica, pod=name, node=pod["spec"]["nodeName"],
               zone=node["metadata"]["labels"].get("topology.kubernetes.io/zone"),
               created=pod["metadata"]["creationTimestamp"], ready_s=ready_s, restore_event=restore_event,
               cold_markers=fl.cold_markers(logs), etime_s=etime, container_age_s=age,
               restored=bool(restore_event and etime and age and etime > age + 60),
               cuda_state_at_restore=" | ".join(sorted(set(state))), reseeded=" | ".join(sorted(set(reseeded))))
    ctx.append_csv("pods.csv", POD_FIELDS, [row])
    log(f"{replica} {name}: ready={ready_s}s restored={row['restored']} cold_markers={row['cold_markers']} "
        f"state={row['cuda_state_at_restore']!r} reseeded={row['reseeded']!r} "
        f"first={recs[0]['text'][:60]!r}")
    scale(ns, 0)
    return name


def cmd_clones(ctx):
    scale(NS, 0)
    seen = []
    for i in range(ctx.a.n):
        seen.append(probe(ctx, "restore", ctx.a.arm, f"clone-{chr(ord('a') + i)}", NS, seen))


def cmd_cold(ctx):
    scale(NS_COLD, 0)
    # --seed on the server is the only knob vLLM offers for the global RNGs;
    # args are part of the snapshot spec hash, but act6-rng-cold has no policy.
    dep = kjson("-n", NS_COLD, "get", "deployment", "vllm")
    want = rl.vllm_args(ctx.a.server_seed)
    if dep["spec"]["template"]["spec"]["containers"][0].get("args") != want:
        patch = [{"op": "replace", "path": "/spec/template/spec/containers/0/args", "value": want}]
        kubectl("-n", NS_COLD, "patch", "deployment", "vllm", "--type=json", "-p", json.dumps(patch))
    arm = "default-seed" if ctx.a.server_seed is None else f"seed{ctx.a.server_seed}"
    seen = []
    for i in range(ctx.a.n):
        seen.append(probe(ctx, "cold", arm, f"cold-{arm}-{chr(ord('a') + i)}", NS_COLD, seen))


def cmd_report(a):
    with open(os.path.join(a.out_dir, "outputs.csv")) as f:
        rows = list(csv.DictReader(f))
    phases = sorted({r["phase"] for r in rows})
    kinds = ("unseeded", "seeded", "unseeded-nofilter")
    out = {f"{p}/{k}": rl.compare(rows, p, k) for p in phases for k in kinds}
    for p in phases:
        if p.startswith("cold-"):
            for k in kinds:
                out[f"{p}_vs_restore-baseline/{k}/rep1_same"] = rl.same_texts(rows, (p, k), ("restore-baseline", k), rep=1)
    seeded_cold = [p for p in phases if p.startswith("cold-seed")]
    if len(seeded_cold) >= 2:
        for k in kinds:
            out[f"{'+'.join(seeded_cold)}/{k}"] = rl.compare_phases(rows, seeded_cold, k)
    print(json.dumps(out, indent=1, default=str))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--project", default=os.environ.get("PROJECT"))
    p.add_argument("--bucket", default=os.environ.get("SNAP_BUCKET"))
    p.add_argument("--image", default=os.environ.get("VLLM_IMAGE"))
    p.add_argument("--raw-dir", default=os.environ.get("RNG_RAW", os.path.join(HERE, "raw")))
    p.add_argument("--out-dir", default=os.path.join(HERE, "data"))
    p.add_argument("--reps", type=int, default=rl.REPS)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup")
    s = sub.add_parser("snapshot")
    s.add_argument("--arm", choices=sorted(MODES), required=True)
    c = sub.add_parser("clones")
    c.add_argument("--arm", choices=sorted(MODES), required=True)
    c.add_argument("--n", type=int, default=3)
    k = sub.add_parser("cold")
    k.add_argument("--n", type=int, default=2)
    k.add_argument("--server-seed", type=int, default=None,
                   help="pass --seed to vllm serve (default: none, so vLLM's own default applies)")
    sub.add_parser("report")
    a = p.parse_args(argv)
    if a.cmd == "report":
        return cmd_report(a)
    ctx = Ctx(a)
    {"setup": cmd_setup, "snapshot": cmd_snapshot, "clones": cmd_clones, "cold": cmd_cold}[a.cmd](ctx)
    return 0


if __name__ == "__main__":
    sys.exit(main())
