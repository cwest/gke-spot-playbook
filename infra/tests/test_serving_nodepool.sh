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

# Exercises 09-serving-nodepool.sh against a recording gcloud shim inside a
# throwaway SPOTDEMO_ROOT. PATH is reduced to the shim directory plus
# /usr/bin:/bin, so no real cloud API is reachable from this test.
# The predicate helpers are only ever called indirectly, through assert/refute.
# shellcheck disable=SC2329
set -euo pipefail
root="$(cd "$(dirname "$0")/../.." && pwd)"
fail=0

# assert DESC CMD... passes when CMD succeeds; refute passes when it fails.
assert() {
  local desc="$1"
  shift
  if "$@"; then
    printf 'ok   %s\n' "${desc}"
  else
    printf 'FAIL %s\n' "${desc}"
    fail=1
  fi
}
refute() {
  local desc="$1"
  shift
  if "$@"; then
    printf 'FAIL %s\n' "${desc}"
    fail=1
  else
    printf 'ok   %s\n' "${desc}"
  fi
}
has() { [[ "$1" == *"$2"* ]]; }
logged() { grep -qE -- "$1" "${log}"; }
said() { grep -qiE -- "$1" "${sandbox}/out.txt"; }

sandbox="$(mktemp -d "${TMPDIR:-/tmp}/serving-nodepool-test.XXXXXX")"
trap 'rm -rf "${sandbox}"' EXIT
mkdir -p "${sandbox}/infra/lib" "${sandbox}/bin"
cp "${root}/infra/09-serving-nodepool.sh" "${sandbox}/infra/09-serving-nodepool.sh"
cp "${root}/infra/lib/common.sh" "${sandbox}/infra/lib/common.sh"
log="${sandbox}/calls.log"

# SHIM_POOL_EXISTS=1 makes `node-pools describe` succeed (pool already there).
# SHIM_QUOTA is the "limit,usage" pair for PREEMPTIBLE_NVIDIA_L4_GPUS; the shim
# prints it among other metrics, as the real flattened describe does.
# SHIM_CLUSTER_STREAMING is the cluster-level gcfsConfig.enabled value.
# Like the real CLI, `describe` rejects --filter (it is a list-only flag).
cat >"${sandbox}/bin/gcloud" <<'SHIM'
#!/usr/bin/env bash
printf 'gcloud %s\n' "$*" >>"${SHIM_LOG}"
if [[ "$*" == *" describe "* && "$*" == *"--filter"* ]]; then
  echo "ERROR: (gcloud) unrecognized arguments: --filter" >&2
  exit 2
fi
case "$*" in
  *"node-pools describe"*) [[ "${SHIM_POOL_EXISTS:-0}" == 1 ]] || exit 1 ;;
  *"compute regions describe"*)
    printf 'NVIDIA_L4_GPUS,16.0,0.0\nPREEMPTIBLE_NVIDIA_L4_GPUS,%s\nPREEMPTIBLE_NVIDIA_T4_GPUS,8.0,0.0\n' \
      "${SHIM_QUOTA:-16.0,0.0}" ;;
  *"accelerator-types list"*)
    printf 'nvidia-l4,us-central1-a\nnvidia-l4,us-central1-b\nnvidia-l4,us-central1-c\nnvidia-l4-vws,us-central1-f\nnvidia-l4,europe-west1-b\nnvidia-l4,europe-west1-c\nnvidia-tesla-t4,europe-west1-d\n' ;;
  *"gcfsConfig"*) printf '%s\n' "${SHIM_CLUSTER_STREAMING:-True}" ;;
  *"currentMasterVersion"*) printf '1.37.2-gke.1325000\n' ;;
esac
exit 0
SHIM
chmod +x "${sandbox}/bin/gcloud"

run() {
  : >"${log}"
  env -i HOME="${sandbox}" PATH="${sandbox}/bin:/usr/bin:/bin" \
    SHIM_LOG="${log}" REGION=us-central1 PROJECT=test-project "$@" \
    bash "${sandbox}/infra/09-serving-nodepool.sh" >"${sandbox}/out.txt" 2>&1
}
line_of() {
  local n
  n="$(grep -n -m1 -- "$1" "${log}" || true)"
  printf '%s' "${n%%:*}"
}
before() {
  local a b
  a="$(line_of "$1")"
  b="$(line_of "$2")"
  [[ -n "${a}" && -n "${b}" && "${a}" -lt "${b}" ]]
}

# --- fresh pool, defaults -------------------------------------------------
assert 'fresh pool: script exits 0' run
create="$(grep 'node-pools create l4-gvisor-spot' "${log}" || true)"
assert 'fresh pool: creates l4-gvisor-spot' test -n "${create}"
assert 'fresh pool: Image streaming on' has "${create}" '--enable-image-streaming'
assert 'fresh pool: max-nodes defaults to 5' has "${create}" '--max-nodes 5'
assert 'fresh pool: min-nodes 0 (scale to zero)' has "${create}" '--min-nodes 0'
assert 'fresh pool: still spot' has "${create}" '--spot'
assert 'fresh pool: still gvisor' has "${create}" '--sandbox type=gvisor'
refute 'fresh pool: no resource labels unless asked' has "${create}" '--labels'
assert 'quota: checks the region' logged 'compute regions describe us-central1'
assert 'quota: checked before the pool is created' before 'compute regions describe' 'node-pools create'

# --- overrides -------------------------------------------------------------
run MAX_NODES=3 RESOURCE_LABELS=prototype=vllm-fanout || true
create="$(grep 'node-pools create' "${log}" || true)"
assert 'MAX_NODES overrides the ceiling' has "${create}" '--max-nodes 3'
assert 'RESOURCE_LABELS become pool resource labels' has "${create}" '--labels prototype=vllm-fanout'

# --- quota too small: refuse before creating anything ------------------------
refute 'quota short: script fails' run SHIM_QUOTA='16.0,13.0'
refute 'quota short: no pool created' logged 'node-pools create'
assert 'quota short: names the quota metric' said 'PREEMPTIBLE_NVIDIA_L4_GPUS'

# --- existing pool: converge streaming + ceiling, never recreate --------------
run SHIM_POOL_EXISTS=1 || true
refute 'existing pool: not recreated' logged 'node-pools create'
assert 'existing pool: Image streaming turned on' logged 'node-pools update l4-gvisor-spot.*--enable-image-streaming'
assert 'existing pool: ceiling raised to MAX_NODES' logged 'node-pools update l4-gvisor-spot.*--enable-autoscaling.*--max-nodes 5'

# --- node locations follow the region ------------------------------------------
run || true
create="$(grep 'node-pools create' "${log}" || true)"
assert 'us-central1: keeps the three default zones' has "${create}" '--node-locations us-central1-a,us-central1-b,us-central1-c'
run REGION=europe-west1 || true
create="$(grep 'node-pools create' "${log}" || true)"
assert 'other region: looks up the zones that offer L4' logged 'compute accelerator-types list.*nvidia-l4'
assert 'other region: uses only zones in that region with L4' has "${create}" '--node-locations europe-west1-b,europe-west1-c'
refute 'other region: no us-central1 zone leaks in' has "${create}" 'us-central1'
run REGION=europe-west1 NODE_LOCATIONS=europe-west1-b || true
create="$(grep 'node-pools create' "${log}" || true)"
assert 'NODE_LOCATIONS overrides the zones' has "${create}" '--node-locations europe-west1-b '
refute 'region with no L4 zone: script fails' run REGION=nowhere-1
refute 'region with no L4 zone: no pool created' logged 'node-pools create'

# --- cluster-level streaming off: warn loudly, do not touch the cluster -------
run SHIM_CLUSTER_STREAMING=False || true
assert 'cluster streaming off: warns' said 'image streaming is off at the cluster level'
refute 'cluster streaming off: does not mutate the cluster' logged 'clusters update'

if [[ "${fail}" -eq 0 ]]; then echo "all serving node-pool checks passed"; fi
exit "${fail}"
