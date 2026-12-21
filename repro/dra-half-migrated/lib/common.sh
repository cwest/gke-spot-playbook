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

# shellcheck shell=bash disable=SC2034  # variables are read by the sourcing run.sh
# Shared helpers for repro/dra-half-migrated/*/run.sh. Source, don't execute.
#
# Every scenario builds the same half-migrated cluster from scratch:
#   control-plane
#   dp-worker   one device-plugin node: the Kubernetes e2e sample device
#               plugin publishes 2 x example.com/resource in node allocatable
#   dra-worker  one DRA node: dra-example-driver publishes 4 simulated GPUs
#               (driver gpu.example.com) in a ResourceSlice
# No real hardware and no cloud account are involved.

# Pinned versions shared by every scenario.
KIND_VERSION_REQUIRED="v0.33.0"
KIND_NODE_IMAGE="kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5"
DRA_DRIVER_CHART_VERSION="0.5.0"
DRA_DRIVER_CHART="oci://registry.k8s.io/dra-example-driver/charts/dra-example-driver"
SAMPLE_DEVICE_PLUGIN_IMAGE="registry.k8s.io/e2e-test-images/sample-device-plugin:1.8.0"
PAUSE_IMAGE="registry.k8s.io/pause:3.10"

REPRO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# log prints a timestamped narrative line into the transcript.
log() { printf '\n### %s  %s\n' "$(date -u +%H:%M:%SZ)" "$*"; }

# run echoes a command, then executes it, so the transcript shows both.
run() {
  printf '$ %s\n' "$*"
  "$@"
}

# verdict records a result line. The README table quotes these verbatim, and
# tests/test_repro_contract.sh fails if the two ever disagree.
verdict() { printf 'VERDICT %s\n' "$*"; }

require_tools() {
  local t missing=0
  for t in kind kubectl helm docker; do
    command -v "${t}" >/dev/null 2>&1 || { echo "missing tool: ${t}"; missing=1; }
  done
  [ "${missing}" -eq 0 ] || exit 1
  local kv
  kv="$(kind version | awk '{print $2}')"
  if [ "${kv}" != "${KIND_VERSION_REQUIRED}" ]; then
    echo "warning: kind ${kv}, recorded with ${KIND_VERSION_REQUIRED}"
  fi
}

# relativize copies stdin to stdout line by line, replacing this checkout's
# absolute path with repro/dra-half-migrated.
relativize() {
  local line
  while IFS= read -r line || [ -n "${line}" ]; do
    printf '%s\n' "${line//"${REPRO_ROOT}"/repro/dra-half-migrated}"
  done
}

# start_transcript tees everything the scenario prints into transcript.txt
# beside its run.sh, so the committed transcript is exactly what ran. Absolute
# checkout paths are rewritten to the repo-relative path on the way through.
start_transcript() {
  local dir="$1"
  exec > >(relativize | tee "${dir}/transcript.txt") 2>&1
  log "recorded $(date -u +%Y-%m-%dT%H:%M:%SZ) on $(uname -sm)"
  printf 'kind %s | kubectl client %s | helm %s | docker server %s\n' \
    "$(kind version | awk '{print $2}')" \
    "$(kubectl version --client -o json | sed -n 's/.*"gitVersion": "\(.*\)".*/\1/p' | head -1)" \
    "$(helm version --short)" \
    "$(docker version --format '{{.Server.Version}}')"
}

# create_cluster deletes any cluster of the same name and builds a fresh one.
create_cluster() {
  local name="$1"
  kind delete cluster --name "${name}" >/dev/null 2>&1 || true
  run kind create cluster --name "${name}" --image "${KIND_NODE_IMAGE}" \
    --config "${REPRO_ROOT}/lib/kind-config.yaml" --wait 120s
  run kubectl config use-context "kind-${name}"
  run kubectl label node "${name}-worker" repro.dev/role=device-plugin --overwrite
  run kubectl label node "${name}-worker2" repro.dev/role=dra --overwrite
}

# install_device_plugin runs the sample device plugin on nodes whose
# repro.dev/device-plugin label is "true" (the dp-worker by default).
install_device_plugin() {
  local node
  for node in "$@"; do
    run kubectl label node "${node}" repro.dev/device-plugin=true --overwrite
  done
  sed "s|SAMPLE_DEVICE_PLUGIN_IMAGE|${SAMPLE_DEVICE_PLUGIN_IMAGE}|" \
    "${REPRO_ROOT}/lib/sample-device-plugin.yaml" | run kubectl apply -f -
  run kubectl -n kube-system rollout status ds/sample-device-plugin --timeout=180s
  for node in "$@"; do
    wait_for "${node} publishes example.com/resource" 120 \
      "[ \"\$(kubectl get node ${node} -o jsonpath='{.status.allocatable.example\\.com/resource}')\" = 2 ]"
  done
}

# install_dra_driver installs dra-example-driver on the DRA node only.
# Extra args are passed to helm (e.g. --set deviceClass.extendedResourceName=...).
install_dra_driver() {
  local dra_node="$1"; shift
  run helm upgrade --install dra-example-driver "${DRA_DRIVER_CHART}" \
    --version "${DRA_DRIVER_CHART_VERSION}" \
    --namespace dra-example-driver --create-namespace \
    --set kubeletPlugin.numDevices=4 \
    --set-string kubeletPlugin.nodeSelector.repro\\.dev/role=dra \
    "$@" --wait --timeout 300s
  wait_for "ResourceSlice for ${dra_node}" 120 \
    "kubectl get resourceslices -o jsonpath='{.items[*].spec.nodeName}' | grep -qw ${dra_node}"
  run kubectl get resourceslices -o custom-columns='NODE:.spec.nodeName,DRIVER:.spec.driver,DEVICES:.spec.devices[*].name'
}

# show_nodes prints what each node publishes: device-plugin resources live in
# allocatable, DRA devices live in ResourceSlices.
show_nodes() {
  run kubectl get nodes \
    -o custom-columns='NAME:.metadata.name,ROLE:.metadata.labels.repro\.dev/role,EXAMPLE_RESOURCE:.status.allocatable.example\.com/resource,EXAMPLE_GPU:.status.allocatable.example\.com/gpu'
}

# wait_for polls a shell condition until it holds or the timeout expires.
wait_for() {
  local what="$1" timeout="$2" cond="$3" i
  printf 'waiting (<=%ss): %s\n' "${timeout}" "${what}"
  for ((i = 0; i < timeout; i += 2)); do
    if eval "${cond}" >/dev/null 2>&1; then return 0; fi
    sleep 2
  done
  echo "timed out after ${timeout}s waiting for: ${what}"
  return 1
}

delete_cluster() {
  run kind delete cluster --name "$1"
}
