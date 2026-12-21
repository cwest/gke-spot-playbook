# Sampling RNG after restore: do vLLM clones sample the same tokens?

**Short answer: MATCH.** Three vLLM replicas restored from one gVisor Pod
snapshot returned byte-identical completions to the same unseeded
`temperature=1.0` request, on every one of 5 repeats. The snapshot is not the
root cause, though. Two *cold-started* replicas with no snapshot matched the
clones byte for byte too. vLLM seeds every sampling RNG from `--seed`, which
defaults to `0`, so any two replicas with default flags draw the same "random"
tokens for the same request sequence. A snapshot only makes it certain: every
clone starts from the same frozen RNG state *and* the same request count.

A restore hook that reseeds the CUDA generator, NumPy, `random` and torch from
`os.urandom` makes clones diverge on every repeat. An explicit per-request
`seed` still matches across clones, as designed.

This is a companion measurement to Beat 6 of [the Act 6 runbook](runbook.md),
which found clones sharing OpenTelemetry trace IDs. The harness is
[`rng/rng.py`](rng/rng.py); the data is under [`rng/data/`](rng/data/).

## Verdicts

The verdicts come from `python3 demo/act6/rng/rng.py report`
([`rng/data/report.json`](rng/data/report.json)). MATCH means one distinct
output per repeat across all replicas; DIFFER means every replica gave a
different output at every repeat.

| Arm | Replicas | Unseeded, model defaults (top_k=20) | Unseeded, `top_k=-1` | Seeded control (`seed=1234`) |
|---|---|---|---|---|
| **Restore, no hook** (`restore-baseline`) | 3 clones | **MATCH** 5/5 | **MATCH** 5/5 | MATCH 5/5 |
| Cold start, default `--seed` (`cold-default-seed`) | 2 | **MATCH** 5/5, same text as the clones | **MATCH** 5/5, same text as the clones | MATCH 5/5 |
| Cold start, `--seed 1` vs `--seed 2` (`cold-seed1+cold-seed2`) | 2 | DIFFER 5/5 | DIFFER 5/5 | MATCH 5/5 |
| Restore + hook reseeding the CUDA generator only (`restore-fix-cuda`) | 3 clones | DIFFER 5/5 | **MATCH** 5/5 | MATCH 5/5 |
| Restore + hook reseeding `random`, NumPy, torch, CUDA (`restore-fix-all`) | 3 clones | **DIFFER** 5/5 | **DIFFER** 5/5 | MATCH 5/5 |

Within one replica, the 5 unseeded repeats always differed from each other
(5 distinct outputs per replica in every arm), so the generator does advance
between requests. Each replica walks the *same* sequence.

First completion of the unseeded request (model defaults), from
[`rng/data/outputs.csv`](rng/data/outputs.csv):

| Arm | Replica | sha256 (12) | First 80 chars |
|---|---|---|---|
| restore-baseline | clone-a, clone-b, clone-c | `1318d07b80a5` | ` The sea's gentle murmur was the only sound as the lighthouse keeper scanned the` |
| cold-default-seed | cold-a, cold-b | `1318d07b80a5` | (same) |
| cold-seed1 | a | `c445d23abe35` | ` Grumbling to himself over yet another stormy night and empty cups of t…` |
| cold-seed2 | a | `167547d5e9d5` | ` As the lighthouse keeper looked out to sea one stormy night, he stumbl…` |
| restore-fix-all | clone-a | `f563a0479502` | ` The keeper, with the gnarled fingers and weary eyes of many years, fou…` |
| restore-fix-all | clone-b | `cbdd56579462` | ` As the wind howled mournfully around him, the lighthouse keeper stumbl…` |
| restore-fix-all | clone-c | `89b0eabf2b63` | ` As the keeper surveyed the rugged coastline through his binoculars, he…` |

The control expectations in the card were (a) seeded requests match across
clones, which held in every arm, and (b) two cold replicas differ, which did
**not** hold with vLLM's default flags. Control (b) only differs when the two
replicas are started with different `--seed` values. That failed control is
the finding.

## Which RNG is frozen, and why it matches without a snapshot

Source: vLLM [`v0.27.1`](https://github.com/vllm-project/vllm/tree/v0.27.1)
(`6e448d0e`), FlashInfer `0.6.16.post3` (`9dc1b249`), both the versions inside
the image.

1. **The seed is always set, and defaults to 0.** `ModelConfig.seed: int = 0`
   (`vllm/config/model.py:177`). The worker calls `set_random_seed(seed)` at
   init (`vllm/v1/worker/gpu_worker.py:388`) and again after memory profiling
   "to ensure that the random state is not affected by the model
   initialization and profiling" (`gpu_worker.py:820`). `set_random_seed`
   seeds `random`, `np.random`, `torch.manual_seed` and every CUDA device's
   generator (`vllm/utils/torch_utils.py:404-411`). vLLM documents this in
   `docs/usage/reproducibility.md:28-33`: "the `seed` parameter defaults to
   `0` … so the results will remain consistent for each vLLM run even if
   `temperature > 0`. It is impossible to un-specify a seed for V1."
2. **This model runs the V2 model runner.** The rule is
   `is_default_v2_architecture or not model_config.is_moe`
   (`vllm/config/vllm.py:658`), and Qwen2.5-3B is dense. The cold log says
   `Using V2 Model Runner`.
3. **Requests that keep the model's top-k sample through FlashInfer, on the
   global CUDA generator.** Qwen2.5's `generation_config.json` sets `top_k=20`
   (and `top_p=0.8`, `temperature=0.7`); vLLM applies those whenever the
   request omits them (`vllm/entrypoints/openai/completion/protocol.py:320-323`,
   logged at startup as "Default vLLM sampling parameters have been
   overridden"). The request sets `top_p` and `temperature`, but not `top_k`.
   With top-k active, no explicit seed and no greedy request, the sampler takes
   the FlashInfer path (`vllm/v1/worker/gpu/sample/sampler.py:240-252`).
   FlashInfer's `get_seed_and_offset` takes its Philox seed and offset from
   `torch.cuda.default_generators[device]` when no generator is passed
   (`flashinfer/sampling.py:47-63`, `flashinfer/utils.py:1433-1435`). That
   generator was seeded with 0 in step 1.
4. **Requests with top-k disabled sample through vLLM's Gumbel kernel, with a
   per-request seed from NumPy.** `SamplingStates.add_request` draws the seed of
   an unseeded request from `np.random.randint` (`vllm/v1/worker/gpu/sample/states.py:50-54`).
   The Triton kernel derives its noise from that seed and the token position
   (`vllm/v1/worker/gpu/sample/gumbel.py:136-139`). `np.random` was also
   seeded with 0 in step 1.

So there are two frozen generators, one per sampling path, and the arms
separate them. Reseeding only `torch.cuda` (`restore-fix-cuda`) broke the
FlashInfer path's match but left the `top_k=-1` path matching. Reseeding NumPy
as well (`restore-fix-all`) broke both. The hook's log in each clone shows the
EngineCore process (pid 53, the one that owns the GPU) at restore with
`cuda0 initial_seed=0 offset=0`. That is the state `set_random_seed(0)` left,
since no request ran before the snapshot.

Python `random` and the torch CPU generator are seeded by the same call.
Neither sampling path above reads them, so this run doesn't test them. Beat 6
of the runbook already showed `random`
is shared by clones (OTel trace IDs).

### What this means for a vLLM operator

- **With or without snapshots, replicas started with the same flags produce
  the same unseeded samples for the same request sequence.** Behind a load
  balancer, a replica's Nth request draws the same noise as every other
  replica's Nth request. In practice that is noticed only when request
  sequences line up: on fresh replicas, in a benchmark, in an eval harness
  that fans one prompt out to N replicas for best-of-N or self-consistency, or
  in a restored fleet.
- **Snapshot restore makes the alignment certain.** Every clone resumes the
  same process with the same generator state and zero requests served, so the
  first request to every clone is identical. Clones in this run were restored
  minutes apart, onto two different nodes across the two passes.
- **Fix for cold replicas:** pass a distinct `--seed` per replica (for example,
  derived from the Pod name). The `cold-seed1+cold-seed2` arm shows that is
  enough.
- **Fix for restored replicas:** a per-replica `--seed` cannot work, because
  `--seed` is applied once at process start, before the snapshot. Reseed on
  restore instead, in the EngineCore process: the CUDA generator and NumPy at
  minimum, plus `random` for anything else in the process.
  [`rng/hook/sitecustomize.py`](rng/hook/sitecustomize.py) does this. It loads
  into every Python process through `PYTHONPATH`, blocks a thread on
  `/proc/gvisor/checkpoint`, and reseeds from `os.urandom` when the read
  returns `restore`.
- **Explicit per-request seeds keep working.** The seeded control matched
  across clones and across reseeded clones, because a seeded request uses its
  own generator.

## Setup

| | |
|---|---|
| Project / zone | `example-sandbox`, `northamerica-northeast1-b` (capacity-advisor `analyze`, profile `gpu-l4-1`, obtainability 0.90) |
| Cluster | GKE `1.37.3-gke.1094000` (rapid), Workload Identity, Pod snapshots enabled; `default-pool` 1 × `e2-standard-4` |
| GPU pool | `l4-gvisor-spot`: `g2-standard-8` Spot, 1 × NVIDIA L4, `sandboxConfig: GVISOR`, driver `LATEST` → **580.173.02**, COS kernel `6.12.105+`, containerd 2.2.7, autoscaling 0–3 |
| gVisor | `runsc version google-1030282097`, spec 1.3.0 (from the node; the sandbox reports kernel `4.19.0-gvisor`) |
| Image | `docker.io/vllm/vllm-openai:v0.27.1@sha256:c2f3b1b964e47809b722b5e75b61b1e7b39a50f70388cf2bf2418f16a9f31da2` |
| Versions in the image | vLLM 0.27.1, torch 2.13.0+cu130 (CUDA 13.0), FlashInfer 0.6.16.post3, NumPy 2.2.6 |
| Model | `Qwen/Qwen2.5-3B-Instruct` |
| Server args | `vllm serve Qwen/Qwen2.5-3B-Instruct --host 0.0.0.0 --port 8000 --max-model-len 8192 --gpu-memory-utilization 0.5 --enforce-eager` (cold-seed arms append `--seed 1` / `--seed 2`) |
| Snapshot | `PodSnapshotPolicy` whole-pod, manual trigger, `postCheckpoint: stop`, GCS bucket in `northamerica-northeast1`; ~16.3 GB per snapshot ([`rng/data/snapshots.csv`](rng/data/snapshots.csv)) |

The serving shape is Act 6's, without tracing and without a Service. Requests
go to `127.0.0.1:8000` from inside each Pod through `kubectl exec`, so nothing
else talks to the engine.

### Request bodies (`POST /v1/completions`)

```json
{"model": "Qwen/Qwen2.5-3B-Instruct", "prompt": "Write one sentence about a lighthouse keeper who finds something unexpected.", "temperature": 1.0, "top_p": 1.0, "max_tokens": 64}
{"model": "Qwen/Qwen2.5-3B-Instruct", "prompt": "Write one sentence about a lighthouse keeper who finds something unexpected.", "temperature": 1.0, "top_p": 1.0, "max_tokens": 64, "seed": 1234}
{"model": "Qwen/Qwen2.5-3B-Instruct", "prompt": "Write one sentence about a lighthouse keeper who finds something unexpected.", "temperature": 1.0, "top_p": 1.0, "max_tokens": 64, "top_k": -1}
```

Each probe sends 5 of the first (unseeded), then 5 seeded, then 5 unseeded
with `top_k=-1`, in that order, to one freshly Ready replica. The first body is
the card's request exactly. The third exists because the model's
`generation_config` silently adds `top_k=20` to the first, which changes the
sampling path (see above).

### Procedure

For each arm (`rng.py snapshot --arm A` then `rng.py clones --arm A --n 3`):

1. Delete any earlier PodSnapshot, set the arm's hook mode on the Deployment,
   and cold-start one Pod in `act6-rng`.
2. When it is Ready, trigger the snapshot **before any request**, so the
   snapshot holds no prompt and no sampling step. Scale to 0.
3. Restore 3 fresh Pods from that snapshot, one at a time. Probe each, then
   delete it before the next.

Every clone passed three checks that it was a restore, not a cold start
([`rng/data/pods.csv`](rng/data/pods.csv)): a GKE `Successfully restored the
pod from PodSnapshot` event, zero cold-start markers in its log, and PID 1
older than the container (`etime_s` > `container_age_s` + 60). Every cold
replica failed all three (5 cold markers each).

Cold replicas (`rng.py cold --n 2`, then `rng.py cold --n 1 --server-seed 1`
and `--server-seed 2`) run in `act6-rng-cold`. That namespace has no snapshot
policy, so a control Pod can't be silently restored.

Hook modes: `baseline` only logs what `/proc/gvisor/checkpoint` returns and the
CUDA generator's state; `fix-cuda` reseeds `torch.cuda` only; `fix-all` reseeds
`random`, NumPy, torch CPU and CUDA.

### Two passes

Pass 1 ran `baseline` and one cold replica. It gave the same verdict and the
same output hashes as pass 2, and its data is kept as-is in
[`rng/data/pass1/`](rng/data/pass1/). Midway through, I found the model's
`top_k=20` default and added the `top_k=-1` probe and the `fix-cuda` arm. Pass 2
then re-ran everything from a fresh snapshot. The pass-1 L4 node
(`…-klx6`) was removed by the cluster autoscaler between passes, and pass 2's
clones ran on a new node (`…-dg6s`). The verdicts and hashes were unchanged.

## Spend ([`rng/data/spend.csv`](rng/data/spend.csv))

Rates are from the Cloud Billing Catalog for `northamerica-northeast1`. Spot
`g2-standard-8` with 1 × L4 costs $0.559680/h (8 × $0.016380 vCPU + 32 GiB ×
$0.001920 + $0.367200 GPU), plus a 100 GB `pd-balanced` boot disk at $0.110
per GB-month. On-demand `e2-standard-4` costs $0.147540/h, and the GKE cluster
fee is $0.10/h. Node time runs from GCE instance insert to delete.

| Run | Window (UTC) | Spend |
|---|---|---|
| Pass 1 (cluster create, baseline, 1 cold replica) | 22:26:47 to 23:03:38 | $0.40 |
| Pass 2 (all five arms, plus the two `--seed` cold replicas) | 23:03:38 to 23:55:40 | $0.82 |
| **Total** | | **$1.22** (cap $25) |

Snapshot storage (three ~16 GB snapshots held for under an hour) came to under
$0.01 and is not itemized.

## Teardown

The cluster was deleted at 23:51:57 to 23:55:29Z and the bucket at 23:55:40Z.
Every resource carried `prototype=vllm-rng`. Listing afterwards, as
`sandbox-developer@`:

```
$ gcloud compute instances list --filter="labels.prototype=vllm-rng OR name~vllm-rng"
Listed 0 items.
$ gcloud container clusters list --filter="resourceLabels.prototype=vllm-rng OR name=vllm-rng"
$ gcloud container node-pools list --cluster vllm-rng --zone northamerica-northeast1-b
ERROR: (gcloud.container.node-pools.list) ResponseError: code=404, message=Not found: projects/example-sandbox/zones/northamerica-northeast1-b/clusters/vllm-rng.
$ gcloud compute disks list --filter="labels.prototype=vllm-rng OR name~vllm-rng"
Listed 0 items.
$ gcloud artifacts repositories list --location northamerica-northeast1 --filter="labels.prototype=vllm-rng"
Listed 0 items.
$ gcloud storage buckets list --filter="labels.prototype=vllm-rng OR name~vllm-rng" --format="value(name)"
$ gcloud compute instance-templates list --filter="name~vllm-rng"
Listed 0 items.
$ gcloud compute instance-groups list --filter="name~vllm-rng"
Listed 0 items.
```

No Artifact Registry repository was created; the image was pulled from Docker
Hub.

## Reproduce

```bash
export PROJECT=<project> SNAP_BUCKET=<project>-vllm-rng-snap
export VLLM_IMAGE=docker.io/vllm/vllm-openai:v0.27.1@sha256:c2f3b1b964e47809b722b5e75b61b1e7b39a50f70388cf2bf2418f16a9f31da2
# Cluster with Workload Identity, then Pod snapshots, then the gVisor L4 pool
# and the bucket IAM, as in runbook.md Beat 1.
python3 demo/act6/rng/rng.py setup
python3 demo/act6/rng/rng.py snapshot --arm baseline && python3 demo/act6/rng/rng.py clones --arm baseline --n 3
python3 demo/act6/rng/rng.py cold --n 2
python3 demo/act6/rng/rng.py cold --n 1 --server-seed 1 && python3 demo/act6/rng/rng.py cold --n 1 --server-seed 2
python3 demo/act6/rng/rng.py snapshot --arm fix-cuda && python3 demo/act6/rng/rng.py clones --arm fix-cuda --n 3
python3 demo/act6/rng/rng.py snapshot --arm fix-all && python3 demo/act6/rng/rng.py clones --arm fix-all --n 3
python3 demo/act6/rng/rng.py report
```

## Not measured

- Tensor-parallel or multi-GPU replicas, MoE models (which use the V1 model
  runner), and the V1 sampler path generally.
- Whether reseeding `random` and the torch CPU generator alone changes any
  output.
- Batches with more than one concurrent request. Each probe was sequential.
