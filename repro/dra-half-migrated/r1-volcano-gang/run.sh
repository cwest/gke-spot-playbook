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

# R1: Volcano starts part of a gang whose GPUs come only from DRA claims.
#
# Source: volcano-sh/volcano#6183 (fixed by PR #6184, shipped in v1.16.1,
# v1.15.4 and v1.14.7). A six-pod gang (minMember 6), each pod asking for one
# GPU through a ResourceClaimTemplate and nothing else, on a node with four
# GPUs. Correct gang behaviour: no pod binds until all six fit.
#
# Three phases, each on a fresh kind cluster:
#   unfixed     Volcano v1.16.0
#   fixed       Volcano v1.16.1
#   workaround  Volcano v1.16.0, with a 10m CPU request on every gang pod
# The fixed and workaround phases also run a four-pod gang as a control, to
# show the scheduler still places a gang that does fit.
#
# Usage: ./run.sh            (all phases; writes transcript.txt beside it)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=SCRIPTDIR/../lib/common.sh
source "${HERE}/../lib/common.sh"

VOLCANO_UNFIXED_VERSION="1.16.0"
VOLCANO_FIXED_VERSION="1.16.1"
VOLCANO_CHART_REPO="https://volcano-sh.github.io/helm-charts"
CLUSTER="r1-volcano"
SETTLE_SECONDS=60

install_volcano() {
  local version="$1"
  run helm upgrade --install volcano volcano \
    --repo "${VOLCANO_CHART_REPO}" --version "${version}" \
    --namespace volcano-system --create-namespace \
    --set basic.image_tag_version="v${version}" \
    --set basic.image_pull_policy=IfNotPresent \
    --set-file custom.scheduler_config_override="${HERE}/volcano-scheduler.conf" \
    --wait --timeout 300s
  run kubectl -n volcano-system get deploy \
    -o custom-columns='NAME:.metadata.name,IMAGE:.spec.template.spec.containers[0].image'
  # The admission webhook rejects PodGroups until the queue reports Open.
  wait_for "default Queue is Open" 120 \
    "[ \"\$(kubectl get queue default -o jsonpath='{.status.state}')\" = Open ]"
}

# gang_pods prints N bare Pods in the gang. cpu="" means no ordinary request
# at all (DRA-only, the failing shape); cpu="10m" is the workaround.
gang_pods() {
  local n="$1" cpu="$2" i
  for ((i = 1; i <= n; i++)); do
    cat <<EOF
---
apiVersion: v1
kind: Pod
metadata:
  name: member-${i}
  namespace: r1
  annotations:
    scheduling.k8s.io/group-name: gang
spec:
  schedulerName: volcano
  terminationGracePeriodSeconds: 0
  resourceClaims:
  - name: gpu
    resourceClaimTemplateName: one-gpu
  containers:
  - name: pause
    image: ${PAUSE_IMAGE}
    resources:
      claims:
      - name: gpu
EOF
    if [ -n "${cpu}" ]; then
      printf '      requests:\n        cpu: %s\n' "${cpu}"
    fi
  done
}

# run_gang submits a gang of N members and prints how many were bound.
# Result goes to the global BOUND.
run_gang() {
  local n="$1" cpu="$2"
  run kubectl delete ns r1 --ignore-not-found --wait=true
  run kubectl create ns r1
  sed "s/minMember: 6/minMember: ${n}/" "${HERE}/gang.yaml" | run kubectl apply -f -
  gang_pods "${n}" "${cpu}" | run kubectl apply -f -
  printf 'settling %ss so every scheduling cycle has run\n' "${SETTLE_SECONDS}"
  sleep "${SETTLE_SECONDS}"
  run kubectl -n r1 get pods -o wide
  run kubectl -n r1 get podgroup gang \
    -o custom-columns='NAME:.metadata.name,MIN:.spec.minMember,PHASE:.status.phase,RUNNING:.status.running'
  run kubectl -n r1 get resourceclaims \
    -o custom-columns='NAME:.metadata.name,ALLOCATED:.status.allocation.devices.results[*].device'
  BOUND="$(kubectl -n r1 get pods -o jsonpath='{range .items[*]}{.spec.nodeName}{"\n"}{end}' | grep -c . || true)"
  printf 'bound: %s of %s\n' "${BOUND}" "${n}"
}

phase() {
  local name="$1" version="$2" cpu="$3"
  log "phase ${name}: Volcano v${version}, gang pod cpu request '${cpu:-none}'"
  create_cluster "${CLUSTER}"
  install_device_plugin "${CLUSTER}-worker"
  install_dra_driver "${CLUSTER}-worker2"
  install_volcano "${version}"
  show_nodes
  log "six-pod gang, four GPUs"
  run_gang 6 "${cpu}"
  SIX_BOUND="${BOUND}"
  if [ "${name}" != "unfixed" ]; then
    log "control: four-pod gang, four GPUs (should bind all four)"
    run_gang 4 "${cpu}"
    FOUR_BOUND="${BOUND}"
  fi
  delete_cluster "${CLUSTER}"
}

main() {
  require_tools
  trap 'kind delete cluster --name "${CLUSTER}" >/dev/null 2>&1 || true' EXIT
  start_transcript "${HERE}"
  printf 'pinned: kindest/node %s | dra-example-driver chart %s | volcano %s (unfixed) / %s (fixed)\n' \
    "${KIND_NODE_IMAGE}" "${DRA_DRIVER_CHART_VERSION}" "${VOLCANO_UNFIXED_VERSION}" "${VOLCANO_FIXED_VERSION}"

  phase unfixed "${VOLCANO_UNFIXED_VERSION}" ""
  local unfixed_six="${SIX_BOUND}"

  phase fixed "${VOLCANO_FIXED_VERSION}" ""
  local fixed_six="${SIX_BOUND}" fixed_four="${FOUR_BOUND}"

  phase workaround "${VOLCANO_UNFIXED_VERSION}" "10m"
  local wa_six="${SIX_BOUND}" wa_four="${FOUR_BOUND}"

  log "results"
  if [ "${unfixed_six}" -gt 0 ] && [ "${unfixed_six}" -lt 6 ]; then
    verdict "R1 unfixed v${VOLCANO_UNFIXED_VERSION}: REPRODUCED, ${unfixed_six} of 6 gang pods bound on 4 GPUs"
  else
    verdict "R1 unfixed v${VOLCANO_UNFIXED_VERSION}: NOT REPRODUCED, ${unfixed_six} of 6 gang pods bound on 4 GPUs"
  fi
  if [ "${fixed_six}" -eq 0 ] && [ "${fixed_four}" -eq 4 ]; then
    verdict "R1 fixed v${VOLCANO_FIXED_VERSION}: GONE, 0 of 6 bound; control gang 4 of 4 bound"
  else
    verdict "R1 fixed v${VOLCANO_FIXED_VERSION}: STILL FAILS, ${fixed_six} of 6 bound; control gang ${fixed_four} of 4 bound"
  fi
  if [ "${wa_six}" -eq 0 ] && [ "${wa_four}" -eq 4 ]; then
    verdict "R1 workaround on v${VOLCANO_UNFIXED_VERSION} (cpu: 10m on each pod): HOLDS, 0 of 6 bound; control gang 4 of 4 bound"
  else
    verdict "R1 workaround on v${VOLCANO_UNFIXED_VERSION} (cpu: 10m on each pod): FAILS, ${wa_six} of 6 bound; control gang ${wa_four} of 4 bound"
  fi
}

main "$@"
