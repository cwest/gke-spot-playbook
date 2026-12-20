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

# R3: HAMi-DRA leaks a ResourceClaim for every rejected generateName pod.
#
# Source: Project-HAMi/HAMi-DRA#260 (open on 2026-12-20; no fixed release).
# The HAMi-DRA mutating webhook turns nvidia.com/gpu into a ResourceClaim and
# creates that claim during admission, before the pod exists. When a later
# admission step (here PodSecurity "restricted") rejects the pod, the claim
# stays, and a generateName pod's retry gets a new random claim name. The
# leftovers count against a DRA device quota until valid pods are refused.
#
# The leak happens entirely in admission, so it needs no GPU: the claims are
# never allocated. What it needs a GPU for is running the pods afterwards:
# the webhook adds a selector on HAMi's own device attributes, which only
# HAMi's NVIDIA DRA driver publishes. So the workaround is judged on what the
# leak blocks, admission, and a compliant pod is expected to stay Pending.
#
# Phases, on one fresh kind cluster:
#   unfixed     HAMi-DRA chart 0.2.4 (latest release): two rejected pods,
#               then one compliant pod
#   workaround  sweep-orphan-claims.sh, then the compliant pod again, then a
#               second sweep that must leave the compliant pod's claim alone
#
# Usage: ./run.sh            (writes transcript.txt beside it)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=SCRIPTDIR/../lib/common.sh
source "${HERE}/../lib/common.sh"

HAMI_DRA_CHART_VERSION="0.2.4"
HAMI_DRA_CHART_REPO="https://project-hami.github.io/HAMi-DRA"
CERT_MANAGER_VERSION="v1.21.3"
CLUSTER="r3-hami"
SWEEP_GRACE=15

install_cert_manager() {
  run kubectl apply -f "https://github.com/cert-manager/cert-manager/releases/download/${CERT_MANAGER_VERSION}/cert-manager.yaml"
  run kubectl -n cert-manager rollout status deploy/cert-manager-webhook --timeout=300s
}

install_hami_dra() {
  # Webhook only: no NVIDIA driver (there is no GPU), no monitor.
  run helm upgrade --install hami-dra hami-dra \
    --repo "${HAMI_DRA_CHART_REPO}" --version "${HAMI_DRA_CHART_VERSION}" \
    --namespace hami-dra-system --create-namespace \
    --set drivers.nvidia.enabled=false \
    --set drivers.fake.enabled=false \
    --set monitor.enabled=false \
    --wait --timeout 300s
  run kubectl -n hami-dra-system get deploy \
    -o custom-columns='NAME:.metadata.name,IMAGE:.spec.template.spec.containers[0].image'
}

claim_count() {
  kubectl -n r3 get resourceclaims -o name | grep -c . || true
}

show_state() {
  run kubectl -n r3 get pods -o wide
  run kubectl -n r3 get resourceclaims \
    -o custom-columns='NAME:.metadata.name,RESERVED_FOR:.status.reservedFor[*].name,ALLOCATED:.status.allocation.devices.results[*].device'
  run kubectl -n r3 get resourcequota gpus -o jsonpath='used={.status.used}{"  hard="}{.status.hard}{"\n"}'
}

main() {
  require_tools
  trap 'kind delete cluster --name "${CLUSTER}" >/dev/null 2>&1 || true' EXIT
  start_transcript "${HERE}"
  printf 'pinned: kindest/node %s | dra-example-driver chart %s | hami-dra chart %s | cert-manager %s\n' \
    "${KIND_NODE_IMAGE}" "${DRA_DRIVER_CHART_VERSION}" "${HAMI_DRA_CHART_VERSION}" "${CERT_MANAGER_VERSION}"

  log "phase unfixed: HAMi-DRA chart ${HAMI_DRA_CHART_VERSION}"
  create_cluster "${CLUSTER}"
  install_device_plugin "${CLUSTER}-worker"
  install_dra_driver "${CLUSTER}-worker2"
  show_nodes
  install_cert_manager
  install_hami_dra
  run kubectl apply -f "${HERE}/setup.yaml"
  wait_for "quota status populated" 60 \
    "kubectl -n r3 get resourcequota gpus -o jsonpath='{.status.hard}' | grep -q devices"

  log "two device-plugin-style pods without a securityContext (PodSecurity rejects both)"
  local i
  for i in 1 2; do
    run kubectl create -f "${HERE}/rejected-pod.yaml" || true
  done
  show_state
  local leaked used_after_leak
  leaked="$(claim_count)"
  used_after_leak="$(kubectl -n r3 get resourcequota gpus -o jsonpath='{.status.used.hami-core-gpu\.project-hami\.io\.deviceclass\.resource\.k8s\.io/devices}')"
  printf 'claims left by 2 rejected pods: %s, quota used: %s of 2\n' "${leaked}" "${used_after_leak}"

  log "a compliant pod asking for one GPU"
  local refused=no
  if ! run kubectl create -f "${HERE}/compliant-pod.yaml"; then refused=yes; fi
  show_state

  log "phase workaround: sweep unreferenced claims older than ${SWEEP_GRACE}s"
  sleep $((SWEEP_GRACE + 5))
  run "${HERE}/sweep-orphan-claims.sh" -n r3 --grace "${SWEEP_GRACE}" --name-suffix -nvidia
  wait_for "quota used drops to 0" 60 \
    "[ \"\$(kubectl -n r3 get resourcequota gpus -o jsonpath='{.status.used.hami-core-gpu\.project-hami\.io\.deviceclass\.resource\.k8s\.io/devices}')\" = 0 ]" || true
  show_state
  local after_sweep admitted=no kept=no
  after_sweep="$(claim_count)"
  if run kubectl create -f "${HERE}/compliant-pod.yaml"; then admitted=yes; fi
  show_state

  log "second sweep: the admitted pod's claim is referenced and must survive"
  sleep $((SWEEP_GRACE + 5))
  run "${HERE}/sweep-orphan-claims.sh" -n r3 --grace "${SWEEP_GRACE}" --name-suffix -nvidia
  if [ "${admitted}" = yes ] && [ "$(claim_count)" -eq 1 ]; then kept=yes; fi
  show_state

  log "results"
  if [ "${leaked}" -eq 2 ] && [ "${refused}" = yes ]; then
    verdict "R3 unfixed chart ${HAMI_DRA_CHART_VERSION}: REPRODUCED without a GPU, 2 rejected pods left 2 claims, quota used ${used_after_leak} of 2, compliant pod refused"
  else
    verdict "R3 unfixed chart ${HAMI_DRA_CHART_VERSION}: NOT REPRODUCED, rejected pods left ${leaked} claims, compliant pod refused=${refused}"
  fi
  if [ "${after_sweep}" -eq 0 ] && [ "${admitted}" = yes ] && [ "${kept}" = yes ]; then
    verdict "R3 workaround on chart ${HAMI_DRA_CHART_VERSION} (sweep-orphan-claims.sh): HOLDS, leaked claims removed, compliant pod admitted, its claim kept by a second sweep"
  else
    verdict "R3 workaround on chart ${HAMI_DRA_CHART_VERSION} (sweep-orphan-claims.sh): FAILS, ${after_sweep} claims left after sweep, admitted=${admitted}, live claim kept=${kept}"
  fi
  delete_cluster "${CLUSTER}"
}

main "$@"
