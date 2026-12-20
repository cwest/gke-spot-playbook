# The Half-Migrated DRA Cluster, Reproduced on kind

You don't move a cluster's GPUs from device plugins to Dynamic Resource
Allocation (DRA) in one go. You do it a node pool at a time. For months some pods get GPUs
from a device plugin (a number in `resources.limits`) and others from DRA (a
ResourceClaim). The schedulers and queues above them were written for the first
kind. This directory reproduces three of the bugs that come out of that on one
laptop, with no GPU and no cloud account. Each one is tried on the buggy version
and the fixed one, plus a workaround a platform team can apply today.

All the results below are quoted from a transcript committed next to the script
that produced it. `tests/test_repro_contract.sh` fails the build if this table
and the transcripts disagree.

## Results

| | Failure | Unfixed version | Fixed version | Workaround you can apply today |
|---|---|---|---|---|
| R1 | **Volcano starts part of a gang.** Six pods, `minMember: 6`, each asking for one GPU through a ResourceClaimTemplate and nothing else, on a node with four GPUs. ([volcano#6183](https://github.com/volcano-sh/volcano/issues/6183)) | `R1 unfixed v1.16.0: REPRODUCED, 4 of 6 gang pods bound on 4 GPUs`. The PodGroup sat `Inqueue` with 4 running, holding all four GPUs for a job that can't start. | `R1 fixed v1.16.1: GONE, 0 of 6 bound; control gang 4 of 4 bound` | Give every gang pod an ordinary request, e.g. `cpu: 10m`, next to its claim: `R1 workaround on v1.16.0 (cpu: 10m on each pod): HOLDS, 0 of 6 bound; control gang 4 of 4 bound`. Better: upgrade to v1.16.1, v1.15.4 or v1.14.7. |
| R2 | **Kueue rejects a node that serves one resource from DRA and another from a device plugin.** A pod asks for `example.com/gpu` (DRA on the mixed node) and `example.com/resource` (device plugin on the same node). Both names map to DRA through `extendedResourceName`. Needs the alpha `KueueDRADeviceFeasibility` gate. ([kueue#19728](https://github.com/kubernetes-sigs/kueue/issues/19728)) | `R2 unfixed v0.20.8 (gate on, TAS): REPRODUCED, Workload not admitted in 120s`. Kueue's reason: `excluded: draNoFit: 2`, both nodes, including the one kube-scheduler would pick. | `R2 fixed v0.20.9 (gate on, TAS): GONE, admitted and running on the mixed node`. The pod's claim holds only the GPU; the NIC came from the device plugin. | Turning the gate off isn't enough: `R2 gate off on v0.20.8 (TAS): NOT A WORKAROUND, Workload not admitted in 120s` (`excluded: resource "example.com/gpu": 2`). What works is admitting that workload through a ResourceFlavor with no Topology: `R2 workaround on v0.20.8 (gate off, no TAS): HOLDS, admitted and running on the mixed node`. Better: upgrade to v0.20.9 or later. |
| R3 | **HAMi-DRA leaks a ResourceClaim for every rejected `generateName` pod.** The webhook creates the claim during admission; PodSecurity then rejects the pod and the claim stays, counting against a DRA device quota. ([HAMi-DRA#260](https://github.com/Project-HAMi/HAMi-DRA/issues/260)) | `R3 unfixed chart 0.2.4: REPRODUCED without a GPU, 2 rejected pods left 2 claims, quota used 2 of 2, compliant pod refused` | None. #260 is open on 2026-12-20 and 0.2.4 is the latest release. | Sweep claims no pod references with [`sweep-orphan-claims.sh`](r3-hami-dra-claim-leak/sweep-orphan-claims.sh): `R3 workaround on chart 0.2.4 (sweep-orphan-claims.sh): HOLDS, leaked claims removed, compliant pod admitted, its claim kept by a second sweep` |

### What each result does and doesn't show

R1 is pretty much the upstream report: six pods, four GPUs and four of
them start. The fixed run and the workaround run also start a four-pod gang on
those same four GPUs. With that control in place "0 of 6 bound" means the
gang is held back (if the scheduler had just stopped placing DRA pods, the
control gang would be stuck as well).

R2 borrows `example.com/resource` from the Kubernetes e2e sample device plugin
and calls it the "NIC". It needs Topology-Aware Scheduling (TAS):
`KueueDRADeviceFeasibility` only fires there. Turning the gate off showed us a
second bug. Under TAS with the gate off, Kueue looks for the DRA-backed
`example.com/gpu` in node allocatable, doesn't find any on either node and
rejects the workload. On v0.20.8 a TAS flavor can't admit DRA-backed extended
resources with the gate on or off.

We haven't tried a later release with the gate off.

R3 shows the leak and the quota lockout with no hardware (they happen in
admission). What it can't show is a GPU pod *running* afterwards. The webhook's
claim picks devices by HAMi's own attributes and only HAMi's NVIDIA DRA driver
publishes those. Our compliant pod got admitted and then sat in Pending on a
cluster with no HAMi GPU. We judge the workaround on admission for that reason.

The sweep is picky about what it deletes. It only takes a claim when:

- no pod references it
- no pod has it reserved
- it has no owner
- it's older than a grace period

Narrow it further with `--name-suffix` (HAMi names NVIDIA claims
`<ns>-<x>-<container>-nvidia`) so it spares a claim someone made
themselves and hasn't attached to a pod.

Put it in a CronJob until #260 ships a fix.

The pitch also cites kube-scheduler
[kubernetes#144340](https://github.com/kubernetes/kubernetes/issues/144340)
(a pod with a user claim plus a device-plugin extended resource fails PreBind).
We didn't script it: upstream only got it to show up in a unit test.

## The cluster

```mermaid
flowchart LR
  subgraph kind["kind v0.33.0, Kubernetes v1.37.0"]
    cp["control-plane"]
    dp["worker: device-plugin node<br/>sample device plugin<br/>example.com/resource: 2 in allocatable"]
    dra["worker2: DRA node<br/>dra-example-driver 0.5.0<br/>4 simulated GPUs in a ResourceSlice<br/>(R2 adds the device plugin here too: the mixed node)"]
  end
```

Kubernetes 1.37 ships DRA and `DRAExtendedResource` (KEP-5004) as GA and on by
default. Our kind config doesn't set any feature gates.

## Running it

You need:

- Docker (or Colima) with about 4 CPUs and 8 GiB
- `kind` v0.33.0
- `kubectl`
- `helm` v3.8+ for the OCI charts

Each `run.sh` first deletes any cluster with its name. It builds a fresh
cluster for each phase, deletes it when it's done and rewrites its
`transcript.txt`. Stick to one scenario at a time: two kind clusters on 8 GiB
will starve the kubelet.

```bash
repro/dra-half-migrated/r1-volcano-gang/run.sh          # ~8 minutes
repro/dra-half-migrated/r2-kueue-mixed-node/run.sh      # ~8 minutes
repro/dra-half-migrated/r3-hami-dra-claim-leak/run.sh   # ~3 minutes
```

`make test` is just the static checks (shellcheck, kubeconform and the
README/transcript contract), no cluster needed.

## Pinned versions

| Component | Version | Where |
|---|---|---|
| kind node image | `kindest/node:v1.37.0@sha256:a1ed56cf…80ae5` | `lib/common.sh` |
| dra-example-driver | chart 0.5.0 (`oci://registry.k8s.io/dra-example-driver/charts`) | `lib/common.sh` |
| device plugin | `registry.k8s.io/e2e-test-images/sample-device-plugin:1.8.0` | `lib/common.sh` |
| Volcano | 1.16.0 (unfixed), 1.16.1 (fixed) | `r1-volcano-gang/run.sh` |
| Kueue | 0.20.8 (unfixed), 0.20.9 (fixed) | `r2-kueue-mixed-node/run.sh` |
| HAMi-DRA | chart 0.2.4 | `r3-hami-dra-claim-leak/run.sh` |
| cert-manager | v1.21.3 (the HAMi-DRA webhook's TLS) | `r3-hami-dra-claim-leak/run.sh` |

We recorded the transcripts on macOS arm64 with kind v0.33.0, kubectl v1.37.4,
helm v4.3.3 and Docker 29.5.2 under Colima with 4 CPUs and 8 GiB.

## Layout

```
lib/common.sh                 cluster build, device plugin, DRA driver, transcript helpers
lib/kind-config.yaml          control plane + two workers
lib/sample-device-plugin.yaml the Kubernetes e2e sample device plugin, pinned to a node label
r1-volcano-gang/              run.sh, gang.yaml, volcano-scheduler.conf, transcript.txt
r2-kueue-mixed-node/          run.sh, queues*.yaml, job*.yaml, deviceclasses.yaml, transcript.txt
r3-hami-dra-claim-leak/       run.sh, setup.yaml, *-pod.yaml, sweep-orphan-claims.sh, transcript.txt
tests/test_repro_contract.sh  static contract checked by `make test`
```
