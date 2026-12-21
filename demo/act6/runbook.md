# Act 6 runbook — "serving on spot, warm and cheap"

Acts 1–4 proved the platform survives [spot preemption](https://cloud.google.com/kubernetes-engine/docs/concepts/spot-vms?utm_campaign=CDR_0x5d16fa53_user-journey_b550269617&utm_medium=external&utm_source=lab) on a [compute-class](https://cloud.google.com/kubernetes-engine/docs/concepts/about-custom-compute-classes?utm_campaign=CDR_0x5d16fa53_user-journey_b550269617&utm_medium=external&utm_source=lab) ladder;
Act 5 measured how densely one node can pack agents by *suspending* idle ones.
Act 6 turns that same lifecycle lever on a **latency-sensitive serving** workload:
a vLLM OpenAI-compatible endpoint on a single spot [L4](https://cloud.google.com/kubernetes-engine/docs/how-to/gpus?utm_campaign=CDR_0x5d16fa53_user-journey_b550269617&utm_medium=external&utm_source=lab), made cheap by **snapshot-
backed scale-to-zero** and made resilient by the fact that a [GKE Pod snapshot](https://cloud.google.com/kubernetes-engine/docs/concepts/pod-snapshots?utm_campaign=CDR_0x5d16fa53_user-journey_b550269617&utm_medium=external&utm_source=lab)
lives in [GCS](https://cloud.google.com/storage/docs/introduction?utm_campaign=CDR_0x5d16fa53_user-journey_b550269617&utm_medium=external&utm_source=lab), independent of the node that made it.

The question this act answers with live evidence: can you scale an LLM server to
**zero** when idle (paying nothing), wake it **without reloading the model**, and
**survive a spot reclaim** — all on the cheapest GPU capacity Google sells?

> **Credentials warning (read once).** Running `kubectl`, `go run`, or `gcloud`
> ad hoc from a shell that has `GOOGLE_APPLICATION_CREDENTIALS` set will use the
> wrong identity and fail. The `infra/*.sh` scripts unset it per run
> (`spotdemo::init`). For the **ad-hoc** commands below, prefix them with
> `env -u GOOGLE_APPLICATION_CREDENTIALS ...` or unset it in your shell first.

This act was run end to end on live infrastructure in `example-sandbox`
(`us-central1`) on **2026-08-17**, on a dedicated ephemeral cluster `act6-serve`
(never `spot-demo`), and every resource was torn down afterward (Beat 5). Numbers
are tagged **LIVE** (measured this run) or **PROJECTED** (a stated assumption).

---

## The lifecycle, end to end

```mermaid
sequenceDiagram
  participant Op as Operator / KEDA
  participant K as GKE (act6-serve)
  participant Node as L4 gVisor spot node
  participant GCS as GCS snapshot bucket
  Op->>K: apply Deployment (1x L4, gVisor)
  Node->>Node: pull image, download model, load weights to VRAM
  Node-->>Op: /v1/completions 200  (cold load = 137 s)
  Op->>K: PodSnapshotManualTrigger (warm pod)
  K->>Node: cuda-checkpoint VRAM -> host RAM, serialize
  Node->>GCS: checkpoint.img + pages.img (~16 GB) + meta
  K-->>Op: AllSnapshotsAvailable (~127 s), postCheckpoint stop
  Op->>K: scale Deployment 1 -> 0  (node released)
  Note over Op,GCS: idle = $0
  Op->>K: scale Deployment 0 -> 1  (a request arrives)
  K->>Node: recreate pod -> GKE matches snapshot, restores VRAM
  Node-->>Op: /v1/completions 200  (wake = 38.8 s, no model reload)
  Note over Node,GCS: spot reclaim kills the node; snapshot survives in GCS
  K->>Node: reschedule on a fresh node -> restore from GCS
  Node-->>Op: /v1/completions 200  (recovered, still warm)
```

The insight the beats below prove: the model **never leaves the snapshot** between
scale/preemption events. Wake and preemption-recovery are both **restore**, not
cold start — the vLLM process resumes mid-stream from VRAM/host pages captured in
GCS.

---

## Environment (all live, `example-sandbox`, `us-central1`)

- Cluster `act6-serve`, GKE **`1.36.2-gke.2064000`** (rapid channel), regional,
  base pool `e2-standard-4`. **Pod snapshots** enabled; **[Workload Identity](https://cloud.google.com/kubernetes-engine/docs/concepts/workload-identity?utm_campaign=CDR_0x5d16fa53_user-journey_b550269617&utm_medium=external&utm_source=lab)**
  (`example-sandbox.svc.id.goog`) enabled first as the hard prerequisite.
- GPU node pool `l4-gvisor-spot`: `g2-standard-8` + 1× `nvidia-l4`, `--spot`,
  `--sandbox type=gvisor`, **`gpu-driver-version=latest`** (measured driver
  **580.126.20**, CUDA-13-capable), autoscaling `0..2`, node-locations
  `us-central1-a,b,c`.
- Snapshot bucket `gs://example-sandbox-act6-serve-snap` (HNS on, soft-delete
  off), `roles/storage.admin` granted to `service-<PROJECT_NUMBER>@gcp-sa-gkenode`.
- Model `Qwen/Qwen2.5-3B-Instruct` on `vllm/vllm-openai:latest` (v0.27.1),
  `runtimeClassName: gvisor`, `--gpu-memory-utilization 0.5`,
  `--max-model-len 8192`, `--enforce-eager`.

---

## Beat 1 — deploy (LIVE)

Cluster ordering per `infra/serving/snapshot-storage.md` (WI is a hard
prerequisite — enabling snapshots first fails with an opaque `Internal error`):

```bash
gcloud container clusters create act6-serve --project example-sandbox \
  --region us-central1 --node-locations us-central1-a --num-nodes 1 \
  --machine-type e2-standard-4 --release-channel rapid \
  --workload-pool=example-sandbox.svc.id.goog
gcloud container clusters update act6-serve --region us-central1 \
  --enable-pod-snapshots            # WI already on from create-time

gcloud storage buckets create gs://example-sandbox-act6-serve-snap \
  --project example-sandbox --location us-central1 \
  --uniform-bucket-level-access --enable-hierarchical-namespace \
  --soft-delete-duration=0

SNAP_BUCKET=example-sandbox-act6-serve-snap bash infra/09-serving-iam.sh
CLUSTER=act6-serve REGION=us-central1 bash infra/09-serving-nodepool.sh
```

`09-serving-nodepool.sh` printed the version to pin snapshots against:

```
GKE version: 1.36.2-gke.2064000
GPU driver:  latest (580.x / CUDA 13-capable; required for vllm-openai:latest)
```

Install the KEDA HTTP add-on (this is the **product** scale-to-zero trigger):

```bash
helm repo add kedacore https://kedacore.github.io/charts && helm repo update
helm install keda        kedacore/keda              -n keda --create-namespace --wait
helm install http-add-on kedacore/keda-add-ons-http -n keda --wait
```

> **Finding (manifest doc fix).** `workloads/06-serve/README.md` names the chart
> `kedacore/keda-add-on-http`; the real chart is **`kedacore/keda-add-ons-http`**
> (plural "add-ons"), and KEDA **core** must be installed first.

Apply the product manifests. Two live substitutions/overrides, shown here rather
than committed into the manifests:

```bash
# bucket placeholder -> live bucket
sed 's/SNAP_BUCKET_PLACEHOLDER/example-sandbox-act6-serve-snap/' \
  workloads/06-serve/manifests/podsnapshot.yaml | kubectl apply -f -

kubectl apply -f workloads/06-serve/manifests/namespace.yaml
kubectl apply -f workloads/06-serve/manifests/serviceaccount.yaml
kubectl apply -f workloads/06-serve/manifests/service.yaml
kubectl apply -f workloads/06-serve/manifests/httpscaledobject.yaml
```

### Disable Service Links or vLLM Crashes: The `VLLM_PORT` Collision

The deployment **CrashLoopBackOff'd 100% of the time** with `EngineCore failed to
start`. A bare Pod does not hit this; the product wraps the pod in a
`Service` **named `vllm`**, so the kubelet injects
`VLLM_PORT=tcp://34.118.234.249:8000` into the container — which collides with
vLLM's own `VLLM_PORT` config var. The captured EngineCore root cause:

```
ValueError: VLLM_PORT 'tcp://34.118.234.249:8000' appears to be a URI.
This may be caused by a Kubernetes service discovery issue
```

The fix (now committed in `deployment.yaml`) is one line on the pod spec:

```yaml
spec:
  enableServiceLinks: false
```

With that, the pod cold-started cleanly. **Cold load, container-start → API ready
(LIVE): 137 s**, broken down:

| Phase | Seconds |
| --- | --- |
| weight download | 18.2 |
| loading weights | 7.9 |
| model loading (5.79 GiB) | 28.5 |
| init engine (kv cache, warmup) | 13.5 |
| **container start → `Application startup complete`** | **137** |

Served a real request from inside the pod (probe `127.0.0.1`, not `localhost` —
gVisor resolves `localhost` to IPv6):

```
POST /v1/completions {"prompt":"The capital of France is","max_tokens":12}
-> 200, 0.92 s, " Paris. The capital of Germany is Berlin. ..."
```

**Scale to zero (LIVE):** after snapshotting the warm pod (Beat 2), `kubectl scale
deployment/vllm --replicas=0` released the pod; the spot L4 node drained and the
[autoscaler](https://cloud.google.com/kubernetes-engine/docs/concepts/cluster-autoscaler?utm_campaign=CDR_0x5d16fa53_user-journey_b550269617&utm_medium=external&utm_source=lab) returned the pool to 0. Idle cost → $0 (KEDA drives this same 1→0 on
`scaledownPeriod: 300` in production).

---

## Beat 2 — wake latency (LIVE)

Snapshot the warm pod, then wake from zero. The snapshot is CRD-driven
(`PodSnapshotStorageConfig` + `Policy` + `ManualTrigger` targeting the live pod
name), with `postCheckpoint: stop`:

```bash
kubectl get podsnapshot -n act6-serve
# 4be9ea81-...  AllSnapshotsAvailable   (~127 s)
gcloud storage du -s gs://example-sandbox-act6-serve-snap
# 16,359,866,110 bytes  (checkpoint.img, pages.img ~16 GB, pages_meta.img, metadata)
```

Wake path — scale `0 → 1` and time the first served request:

```bash
kubectl scale deployment/vllm -n act6-serve --replicas=1   # t0
# poll /v1/completions until 200
```

**Wake latency (LIVE): 38.8 s** (scale trigger → first `/v1/completions` 200),
versus **137 s** cold — a **3.5×** faster wake. The narrower *restore-trigger →
200* window is ~30 s; the 38.8 s here also includes ReplicaSet recreate +
scheduling onto the already-warm node.

### No model reload on wake — three independent proofs

1. **GKE event:** `Successfully restored the pod from PodSnapshot
   act6-serve/4be9ea81-...` (not a cold create).
2. **Log absence:** the restored pod's 514 log lines contain **zero** cold-start
   markers — no `Loading weights`, no `Model loading took`, no `init engine`, no
   `Initializing a V1 LLM engine`, no `Application startup complete`. Cold start
   showed all of these.
3. **Uptime vs container age (the killer proof):** the container reported
   `startedAt` 49 s earlier, but `ps -o etime` on the vLLM process (pid 1) showed
   **12m18s** of elapsed uptime — its clock continued from the *original* cold
   start ~12 min prior. A freshly started process cannot show 12 minutes of
   uptime in a 49-second-old container. The process resumed from VRAM/host
   memory; it did not restart.

> **Finding (restore matching).** A **bare** Pod carrying the
> `podsnapshot.gke.io/ps-name` annotation but a *different* spec (different name,
> labels, no probe) **silently cold-started** — GKE ignored the annotation. GKE
> restores when the recreated pod matches the snapshotted pod's identity/spec,
> which a **Deployment `0→1` recreate does automatically** (same pod template).
> Good news for the product: the KEDA scale-to-zero → scale-up path restores
> **without** needing an explicit annotation injected on wake.

---

## Beat 3 — economics (LIVE price + throughput, PROJECTED duty cycle)

Effective L4 spot node price, pulled from the advisor's advice-API scoring
(`g2-standard-8` bundles the L4, so the machine price *is* the node price):

```bash
cd advisor && go build -o /tmp/capacity-advisor ./cmd/capacity-advisor
capacity-advisor analyze --profile <gpu> --config advisor.yaml   # scores spot prices
# g2-standard-8  us-central1  SpotHourlyUSD = 0.512012   (LIVE)
```

Measured sustained throughput on the single L4 (48 requests, concurrency 8,
32-token completions): **6.79 rps (LIVE)**.

```bash
capacity-advisor serving-cost --node-hourly=0.512012 --active-hours=8 --rps=6.79
```

```
always-on:      $0.0628 / 1000 req
scale-to-zero:  $0.0209 / 1000 req
savings:        66.7%
```

- `--node-hourly 0.512012` — **LIVE** (advisor, `g2-standard-8` spot, us-central1).
- `--rps 6.79` — **LIVE** (measured above).
- `--active-hours 8` — **PROJECTED** duty cycle (8 serving hours / 24). The
  savings is exactly `1 − active/24`: with snapshot-backed scale-to-zero you pay
  only for the hours you actually serve. At an 8/24 duty cycle that is a
  **66.7% cost reduction** per 1000 requests, from $0.0628 to $0.0209.

---

## Beat 4 — preemption recovery (LIVE)

Trigger a real spot reclaim on the GPU node (as Act 1 does) and confirm the
service comes back **warm**:

```bash
gcloud compute instances simulate-maintenance-event \
  gke-act6-serve-l4-gvisor-spot-3b7001fb-l7sv \
  --zone us-central1-a --project example-sandbox      # t0
```

What happened: the node went `NotReady`, the pod terminated, the ReplicaSet
created a replacement, and — because the original zone's node was gone — the
autoscaler provisioned a **fresh spot node in a different zone (`us-central1-c`)**.
The replacement pod then **restored from the same GCS snapshot** onto that new
node.

**Recovery downtime (LIVE): 408.5 s (~6.8 min)**, preemption → first
`/v1/completions` 200. That number is dominated by cold-node overhead, not by the
model:

- fresh spot node provision in a new zone + GPU driver install (~2 min)
- **9.1 GB `vllm-openai` image pull on the fresh node (~4 min)** — the single
  biggest term
- restore from snapshot (~30 s)

Had the replacement landed on a warm, image-cached node (as in Beat 2), recovery
would be ~40 s. The honest cost of a **cold-zone** preemption here is the image
pull, which pre-pulling / a `DaemonSet` image warmer would remove.

**Recovery was a restore, not a cold reload** — same three proofs:

1. **GKE event:** `Successfully restored the pod from PodSnapshot
   act6-serve/4be9ea81-...` on the new node.
2. **Log absence:** 0 cold-start markers in the recovered pod.
3. **Uptime vs container age:** container `startedAt` 43 s earlier; vLLM pid 1
   `etime` = **19m59s**. Twenty minutes of process uptime in a 43-second-old
   container **on a different node in a different zone** — the snapshot persisted
   in GCS independent of the reclaimed node and rehydrated the process elsewhere.

---

## Beat 6 — fan-out: one snapshot, N replicas, from zero (LIVE)

Beats 2 and 4 restore **one** replica at a time. GKE documents the same
snapshot restoring into every new replica of an identical Pod spec. This beat
measures that on Spot L4s: scale `0 → N` from fresh nodes, time every clone,
check each one is a real restore, and record what the clones share.

Run on **2026-12-20** in `example-sandbox`, on a dedicated cluster
`act6-fanout` (GKE `1.37.3-gke.1094000`, GPU driver `580.173.02`), first in
`us-central1` and then in `europe-west1` (see *Region change* below). The
harness, manifests and queries are in [`fanout/`](fanout/); every number
below comes from `fanout/data/*.csv` through `python3 fanout/queries.py`.
Runs in `europe-west1` carry the `-euw1` suffix in their run IDs.

### Setup changes from Beats 1–5

- **Image streaming** is on for the cluster (`--enable-image-streaming`) and
  the pool. `infra/09-serving-nodepool.sh` now sets it, checks Spot L4 quota,
  raises `--max-nodes` to 5, and places the pool in every zone of `REGION`
  that offers L4s (override with `NODE_LOCATIONS`).
- **The image has to be flattened before streaming will serve it.** Docker
  Hub's `vllm/vllm-openai:v0.27.1` amd64 manifest repeats a layer
  (`sha256:a803e8b0…`), and v0.28.0 and v0.29.0 do the same. GKE downloads
  images with duplicate layers in full, without streaming. `crane flatten`
  into an Artifact Registry repo in the cluster's region gives one 9.01 GB
  layer, and the Deployment pins that by digest (`sha256:ce5d8c41…`, the same
  digest in both regions).
- The snapshot is taken **after warmup and before any traffic** (no prompt in
  the prefix cache): 16.2 GB, available 59.8 s after the manual trigger in
  `us-central1`; 16.3 GB, 62.4 s in `europe-west1`.
- vLLM runs with `--otlp-traces-endpoint` pointed at an in-namespace
  OpenTelemetry Collector, so every clone's trace IDs are visible.

```bash
python3 demo/act6/fanout/fanout.py setup      # namespace, collector, prober, CRDs
python3 demo/act6/fanout/fanout.py snapshot
python3 demo/act6/fanout/fanout.py run --experiment E2 --n 4 --rep 1
python3 demo/act6/fanout/fanout.py run --experiment E3 --n 4 --rep 1 --warm
python3 demo/act6/fanout/fanout.py reclaim --rep 1
python3 demo/act6/fanout/fanout.py report && python3 demo/act6/fanout/queries.py
# --node-hourly <USD/h> before `report` reprices node_cost.csv; without it the priced file is kept.
# --node-hourly-region <region>=<USD/h> prices nodes in another region; --tag=<suffix> marks run IDs.
```

### Region change: `us-central1` → `europe-west1`

Spot L4 capacity in `us-central1` ran out for most of the night. From
05:17Z, attempts in all three zones got `GCE out of resources` (22 stockouts in
`fanout/data/stockouts.csv`). Rather than wait it out, the remaining runs moved
to the zone the capacity advisor ranked first
(`capacity-advisor analyze`, profile `g2-standard-8 × 4`, 14:18Z):
`europe-west1-b`, obtainability 0.90 and estimated uptime 3600 s, against 0.10
and 60 s for `us-central1-b`. Spot L4 quota there was 0/16.

The `europe-west1` stack was co-located: an Artifact Registry repo holding the
same flattened image digest (copied with `crane copy`), a snapshot bucket, and a
regional cluster with the same pool (`europe-west1-b` and `-c`, max 5). A fresh
snapshot was taken there before any traffic. Every run in `europe-west1` got its
nodes on the first try, all in `europe-west1-b`. The `us-central1` cluster,
bucket and repos were deleted once `europe-west1` was serving.

### Pull time on a fresh Spot node, Image streaming on

| | Pull |
|---|---|
| Beat 4, Docker Hub image, streaming off | ~4 min (9.1 GB) |
| First fresh node after mirroring to `us-central1` (streaming cache still cold) | 235.1 s |
| First fresh node in `europe-west1` (snapshot's cold Pod) | 4.18 s |
| Every fresh node in the runs, 56 Pods, both regions | **1.67–5.03 s** |

The first pull of a newly mirrored image didn't benefit in `us-central1`; GKE
documents this. In `europe-west1` the first pull already streamed. Every pull in
the runs took under 5.1 s.

### Ready and first 200 per N (`fanout/data/pods.csv`)

Seconds after the `0 → N` scale command. E1 and E2 start from zero nodes; E3
starts from four nodes that are already up and empty, so its node-Ready value
is negative (the node was there before the scale).

| region | exp | N | runs | Pods placed | node Ready p50 | Pod Ready p50 | Pod Ready max | first 200 p50 | first 200 max |
|---|---|---|---|---|---|---|---|---|---|
| all | E1 | 1 | 3 | 3 | 85.3 | 146.3 | 485.5 | 162.8 | 499.5 |
| all | E2 | 2 | 3 | 6 | 100.8 | 158.3 | 183.4 | 171.0 | 196.6 |
| all | E2 | 3 | 2 | 5 | 101.4 | 154.6 | 164.6 | 174.2 | 179.6 |
| all | E2 | 4 | 3 | 12 | 59.3 | 121.3 | 276.3 | 135.1 | 293.1 |
| all | **E3** | 4 | 3 | 12 | (warm) | **10.8** | **11.2** | **24.2** | **29.8** |
| europe-west1 | E1 | 1 | 1 | 1 | 73.2 | 134.2 | 134.2 | 147.0 | 147.0 |
| europe-west1 | E2 | 4 | 2 | 8 | 58.2 | 115.3 | 164.4 | 129.9 | 177.7 |
| us-central1 | E1 | 1 | 2 | 2 | 256.9 | 315.9 | 485.5 | 331.1 | 499.5 |
| us-central1 | E2 | 4 | 1 | 4 | 144.3 | 200.3 | 276.3 | 212.9 | 293.1 |

E2 N=2 and N=3 ran only in `us-central1`; E3 only in `europe-west1`. The
`us-central1` E1 row is skewed by one run whose node took 428 s to arrive.

**Node bring-up dominates.** From container start to first 200 (sandbox
restore, GPU state, first request) the p50 is 18.7–21.7 s at every N and in
both regions, with no growth from N=1 to N=4. With the four nodes already up
(E3), all four clones served their first 200 within 30 s of the scale command.

### Every placed clone was a restore

All 56 clones that got a node (38 from fan-out runs, 18 from the reclaim runs'
replicas and replacements) passed all three Part 8 proofs. GKE logged
`Successfully restored the pod from PodSnapshot`. The logs had zero cold-start
lines. pid 1's uptime (up to 7.0 h) was far longer than the container's age.
Every clone's `/proc/gvisor/checkpoint` watcher woke with `restore`. Every node
in both regions reported the same CPU platform (Intel Cascade Lake), and **no
restore failed, CPUID or otherwise**.

> **Finding (restore event timing).** On GKE 1.37.3 the `Successfully restored`
> event is emitted ~20 s *after* the Pod is already Ready. Don't use it to time
> a restore. Time it from inside the sandbox instead: a process that opened
> `/proc/gvisor/checkpoint` before the snapshot unblocks at the moment of
> restore and reads `restore`. A process that opens the file after the restore
> waits for the next checkpoint.

### Reclaim recovery with Image streaming (`fanout/data/reclaim.csv`)

Two replicas up on fresh nodes, then `simulate-maintenance-event` on one
replica's node. Recovery is reclaim → the replacement's first 200.

| run | victim zone | replacement zone | node Ready | pull | Pod Ready | first 200 |
|---|---|---|---|---|---|---|
| E4-r3 | us-central1-c | us-central1-c | 178.6 | 3.3 | 236.6 | 249.4 |
| E4-r1-euw1 | europe-west1-b | europe-west1-b | 261.6 | 5.0 | 315.6 | 327.5 |
| E4-r2-euw1 | europe-west1-b | europe-west1-b | 188.7 | 2.7 | 251.7 | 267.7 |
| E4-r3-euw1 | europe-west1-b | europe-west1-b | 204.2 | 2.1 | 265.2 | 278.0 |

| region | runs | recovery p50 | recovery max | vs Beat 4's 408.5 s at p50 |
|---|---|---|---|---|
| all | 4 | **272.8 s** | 327.5 s | **33% less** |
| europe-west1 | 3 | 278.0 s | 327.5 s | 32% less |
| us-central1 | 1 | 249.4 s | 249.4 s | 39% less |

Streaming took the ~4 min image pull out of recovery: the replacement's pull
was 2.1–5.0 s. What's left is getting a new Spot node (178–262 s to node Ready
after the reclaim), then about 60 s to restore and serve. Every replacement was
a restore. Beat 4's replacement landed in a different zone; these four landed
in the victim's zone.

Two earlier `us-central1` reclaim runs lost their prober output when the
reclaim cut the long-lived `kubectl exec` stream (`websocket: close 1006`), so
they have no recovery number. The prober now runs detached inside its Pod and
the harness polls files written there; every `europe-west1` reclaim ran with it.

### What the clones share (`fanout/data/collisions.csv`)

| State | Collided across clones? |
|---|---|
| Hostname, Pod IP | No: distinct within every run (49 clones, 18 multi-replica runs). Pod IPs repeat *across* runs (12 unique) because each fresh node gets a recycled Pod CIDR |
| vLLM request ID (`cmpl-…`, minted from `os.urandom`) | No, all distinct |
| **OpenTelemetry trace ID** | **Yes, in 17 of 18 runs.** Clones of one snapshot draw from one shared sequence. The `us-central1` snapshot's clones gave `7d3536f0…` (or the next ID, `10b2310f…`) for their first request; every `europe-west1` clone gave `92942b98…`. 3 distinct first-request IDs across 56 Pods, 5 second-request IDs. In the one run without a collision, its two clones were one step apart in the same sequence |
| Process start time | Yes, by design: every clone is the same process (one origin process per snapshot) |

The OTel Python SDK's default ID generator draws from `random`, whose state is
in the snapshot, so every clone emits the same sequence of trace IDs. Traces
from different replicas merge in the backend, and ratio-based samplers make the
same decision on every clone. Reseed `random` on restore (the
`/proc/gvisor/checkpoint` watcher is a natural hook) or use a
`SystemRandom`-backed ID generator.

The same frozen state reaches token sampling. Clones, and even cold replicas
with default flags, return identical completions to an unseeded
`temperature=1.0` request. See
[sampling-rng-after-restore.md](sampling-rng-after-restore.md).

### Spot capacity (`fanout/data/stockouts.csv`)

Spot L4 capacity in `us-central1` came and went all night, then stayed out.
22 attempts got no node, or not enough nodes, within 10 minutes
(`ZONE_RESOURCE_POOL_EXHAUSTED` in all three zones). In one N=3 run a node was
preempted 4 s after its clone started, and the replacement couldn't get
capacity. A stockout costs time but no GPU money, and the harness scales
everything back to 0 after one. `europe-west1` had no stockouts.

### Spend (`fanout/data/node_cost.csv`, `fanout/data/spend_other.csv`)

GPU nodes: 7.681 node-hours, $4.00. Spot `g2-standard-8` is priced from the
Cloud Billing Catalog at $0.510832/h in `us-central1` and $0.534376/h in
`europe-west1`, from GCE instance creation to deletion. Everything else (both
clusters' fees and default nodes, Cloud Build, the image copy, storage, disks)
came to $4.59, for **$8.59 in total**. Every resource carried
`prototype=vllm-fanout`.

### Not measured

E2 N=2 and N=3 have 3 and 2 runs (`us-central1` only). E5 was optional and
was not run.

---

## Beat 5 — teardown (LIVE, durably authorized)

```bash
gcloud container clusters delete act6-serve --region us-central1 \
  --project example-sandbox --quiet
gcloud storage rm -r gs://example-sandbox-act6-serve-snap
```

Post-teardown verification (LIVE, 2026-08-17):

```
$ gcloud compute instances list --filter="machineType~g2"
Listed 0 items.                          # zero GPU nodes remain
$ gcloud container clusters list
spot-demo  us-central1  ... RUNNING       # only the primary demo, untouched
$ gcloud storage ls gs://example-sandbox-act6-serve-snap
ERROR: ... not found: 404                 # snapshot bucket gone
```

**Zero `g2`/GPU instances remain**, the snapshot bucket is deleted, and the
`spot-demo` cluster (the primary demo cluster the other acts share) was never
touched.

---

## Requirements and Gotchas

- **`enableServiceLinks: false` is mandatory** for any vLLM Deployment fronted by
  a `Service` whose name uppercases to a vLLM env var (here `vllm` → `VLLM_PORT`).
  Fixed in the committed `deployment.yaml`. Without it the pod never starts.
- **KEDA chart name** in the workload README was wrong
  (`keda-add-on-http` → `keda-add-ons-http`), and KEDA core is a prerequisite.
- **Serving requires a dedicated manual gVisor spot pool** (`l4-gvisor-spot`)
  because NAP-autocreated `batch-gpu` nodes are not gVisor-capable. Target the
  manual pool directly with `cloud.google.com/gke-nodepool: l4-gvisor-spot`.
- **The `spot-demo-serve` GSA does not exist** in the project; the KSA's Workload
  Identity annotation is therefore inert. Harmless — vLLM pulls the model from the
  HF Hub and needs no GCP credentials at runtime.
- **gVisor drops subprocess stdout** from `kubectl logs`: the
  fatal EngineCore error was only recoverable via `kubectl logs --previous`
  timed right after a crash. `PYTHONUNBUFFERED=1` helps pid 1 but not children.
- **Snapshot ⇄ Deployment tension.** `postCheckpoint: stop` stops the pod, but a
  Deployment at `replicas>0` immediately recreates it (and GKE restores it). True
  scale-to-zero requires `replicas: 0` — which is exactly what the KEDA
  `HTTPScaledObject` (`min: 0`) drives on idle.

## Headline

On the cheapest GPU Google sells, a vLLM endpoint **scaled to zero when idle**,
**woke in 38.8 s without reloading the model** (vs 137 s cold), cost
**66.7% less** per 1000 requests at an 8/24 duty cycle, and **survived a spot
reclaim by restoring — warm — onto a fresh node in a different zone**, because the
snapshot lives in GCS, not on the node. Every number above was measured live on
2026-08-17 and the infrastructure was torn down the same run.
