#!/usr/bin/env bash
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

# R2: Kueue rejects a node that serves one resource from DRA and another from
# a device plugin.
#
# Source: kubernetes-sigs/kueue#19728, fixed by PR #19729 (merged 2026-11-26),
# shipped in v0.20.9 (2026-11-30). Only reachable with the alpha
# KueueDRADeviceFeasibility feature gate on, which only runs inside
# Topology-Aware Scheduling (TAS).
#
# The cluster: dp-worker runs only the sample device plugin
# (example.com/resource: 2). dra-worker is the MIXED node: it runs
# dra-example-driver (4 GPUs, DeviceClass extendedResourceName example.com/gpu)
# and the sample device plugin. A DeviceClass also maps example.com/resource
# to DRA, as a cluster partway through moving NICs to DRA would have.
# The Job's pod requests example.com/gpu: 1 and example.com/resource: 1.
# Only the mixed node can run it; kube-scheduler would place it there.
#
# Phases, each on a fresh kind cluster:
#   unfixed     Kueue v0.20.8, gate on, TAS flavor
#   fixed       Kueue v0.20.9, gate on, TAS flavor
#   gate-off    Kueue v0.20.8, gate off, TAS flavor (does turning the gate
#               off help?), then on the same cluster:
#   workaround  Kueue v0.20.8, gate off, flavor without a Topology and a
#               Job without the TAS annotation
#
# Usage: ./run.sh            (all phases; writes transcript.txt beside it)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=SCRIPTDIR/../lib/common.sh
source "${HERE}/../lib/common.sh"

KUEUE_UNFIXED_VERSION="0.20.8"
KUEUE_FIXED_VERSION="0.20.9"
KUEUE_CHART="oci://registry.k8s.io/kueue/charts/kueue"
CLUSTER="r2-kueue"
MIXED_NODE="${CLUSTER}-worker2"
ADMIT_TIMEOUT=120

install_kueue() {
  local version="$1" gate="$2"
  local gate_args=()
  if [ "${gate}" = "on" ]; then
    gate_args=(--set 'controllerManager.featureGates[0].name=KueueDRADeviceFeasibility'
      --set 'controllerManager.featureGates[0].enabled=true')
  fi
  run helm upgrade --install kueue "${KUEUE_CHART}" --version "${version}" \
    --namespace kueue-system --create-namespace "${gate_args[@]}" \
    --wait --timeout 300s
  run kubectl -n kueue-system get deploy kueue-controller-manager \
    -o jsonpath='{.spec.template.spec.containers[0].image}{"  args: "}{.spec.template.spec.containers[0].args}{"\n"}'
  # The webhook must answer before Kueue objects can be created.
  wait_for "Kueue webhook accepts objects" 120 \
    "kubectl apply --dry-run=server -f ${HERE}/queues.yaml"
}

setup_cluster() {
  create_cluster "${CLUSTER}"
  run kubectl label node "${CLUSTER}-worker" "${MIXED_NODE}" repro.dev/pool=workers --overwrite
  install_device_plugin "${CLUSTER}-worker" "${MIXED_NODE}"
  install_dra_driver "${MIXED_NODE}" --set deviceClass.extendedResourceName=example.com/gpu
  run kubectl apply -f "${HERE}/deviceclasses.yaml"
  run kubectl get deviceclass \
    -o custom-columns='NAME:.metadata.name,EXTENDED_RESOURCE:.spec.extendedResourceName'
  show_nodes
  run kubectl create ns r2
}

# submit applies a queue file and a Job file, then sets ADMITTED and POD_NODE.
submit() {
  local queues="$1" job="${2:-job.yaml}"
  run kubectl apply -f "${HERE}/${queues}"
  run kubectl get resourceflavor \
    -o custom-columns='NAME:.metadata.name,TOPOLOGY:.spec.topologyName'
  run kubectl apply -f "${HERE}/${job}"
  ADMITTED=no
  if wait_for "Workload admitted" "${ADMIT_TIMEOUT}" \
    "[ \"\$(kubectl -n r2 get workloads -o jsonpath='{.items[0].status.conditions[?(@.type==\"Admitted\")].status}')\" = True ]"; then
    ADMITTED=yes
  fi
  run kubectl -n r2 get workloads \
    -o jsonpath='{range .items[*]}{range .status.conditions[*]}{.type}={.status} reason={.reason} message={.message}{"\n"}{end}{end}'
  POD_NODE=""
  if [ "${ADMITTED}" = yes ]; then
    wait_for "Job pod Running" 120 \
      "[ \"\$(kubectl -n r2 get pods -l job-name=mixed -o jsonpath='{.items[0].status.phase}')\" = Running ]" || true
    POD_NODE="$(kubectl -n r2 get pods -l job-name=mixed -o jsonpath='{.items[0].spec.nodeName}' 2>/dev/null || true)"
    run kubectl -n r2 get pods -o wide
    run kubectl -n r2 get resourceclaims \
      -o custom-columns='NAME:.metadata.name,DEVICES:.status.allocation.devices.results[*].device,DRIVER:.status.allocation.devices.results[*].driver'
  fi
}

# reset removes the Job and the queue objects so a second queue file can be tried.
reset() {
  run kubectl -n r2 delete job mixed --ignore-not-found --wait=true
  run kubectl -n r2 delete localqueue lq --ignore-not-found --wait=true
  run kubectl delete clusterqueue cq --ignore-not-found --wait=true
  run kubectl delete resourceflavor --all --wait=true
  run kubectl delete topology --all --wait=true
}

main() {
  require_tools
  trap 'kind delete cluster --name "${CLUSTER}" >/dev/null 2>&1 || true' EXIT
  start_transcript "${HERE}"
  printf 'pinned: kindest/node %s | dra-example-driver chart %s | sample-device-plugin %s | kueue %s (unfixed) / %s (fixed)\n' \
    "${KIND_NODE_IMAGE}" "${DRA_DRIVER_CHART_VERSION}" "${SAMPLE_DEVICE_PLUGIN_IMAGE}" \
    "${KUEUE_UNFIXED_VERSION}" "${KUEUE_FIXED_VERSION}"

  log "phase unfixed: Kueue v${KUEUE_UNFIXED_VERSION}, KueueDRADeviceFeasibility on, TAS flavor"
  setup_cluster
  install_kueue "${KUEUE_UNFIXED_VERSION}" on
  submit queues.yaml
  local unfixed_admitted="${ADMITTED}"
  delete_cluster "${CLUSTER}"

  log "phase fixed: Kueue v${KUEUE_FIXED_VERSION}, KueueDRADeviceFeasibility on, TAS flavor"
  setup_cluster
  install_kueue "${KUEUE_FIXED_VERSION}" on
  submit queues.yaml
  local fixed_admitted="${ADMITTED}" fixed_node="${POD_NODE}"
  delete_cluster "${CLUSTER}"

  log "phase gate-off: Kueue v${KUEUE_UNFIXED_VERSION}, KueueDRADeviceFeasibility off (default), TAS flavor"
  setup_cluster
  install_kueue "${KUEUE_UNFIXED_VERSION}" off
  submit queues.yaml
  local off_admitted="${ADMITTED}" off_node="${POD_NODE}"

  log "phase workaround: same cluster, flavor without a Topology (no TAS)"
  reset
  submit queues-no-tas.yaml job-no-tas.yaml
  local wa_admitted="${ADMITTED}" wa_node="${POD_NODE}"
  delete_cluster "${CLUSTER}"

  log "results"
  if [ "${unfixed_admitted}" = no ]; then
    verdict "R2 unfixed v${KUEUE_UNFIXED_VERSION} (gate on, TAS): REPRODUCED, Workload not admitted in ${ADMIT_TIMEOUT}s"
  else
    verdict "R2 unfixed v${KUEUE_UNFIXED_VERSION} (gate on, TAS): NOT REPRODUCED, Workload admitted"
  fi
  if [ "${fixed_admitted}" = yes ] && [ "${fixed_node}" = "${MIXED_NODE}" ]; then
    verdict "R2 fixed v${KUEUE_FIXED_VERSION} (gate on, TAS): GONE, admitted and running on the mixed node"
  else
    verdict "R2 fixed v${KUEUE_FIXED_VERSION} (gate on, TAS): STILL FAILS, admitted=${fixed_admitted} node=${fixed_node:-none}"
  fi
  if [ "${off_admitted}" = yes ] && [ "${off_node}" = "${MIXED_NODE}" ]; then
    verdict "R2 gate off on v${KUEUE_UNFIXED_VERSION} (TAS): admitted and running on the mixed node"
  else
    verdict "R2 gate off on v${KUEUE_UNFIXED_VERSION} (TAS): NOT A WORKAROUND, Workload not admitted in ${ADMIT_TIMEOUT}s"
  fi
  if [ "${wa_admitted}" = yes ] && [ "${wa_node}" = "${MIXED_NODE}" ]; then
    verdict "R2 workaround on v${KUEUE_UNFIXED_VERSION} (gate off, no TAS): HOLDS, admitted and running on the mixed node"
  else
    verdict "R2 workaround on v${KUEUE_UNFIXED_VERSION} (gate off, no TAS): FAILS, admitted=${wa_admitted} node=${wa_node:-none}"
  fi
}

main "$@"
