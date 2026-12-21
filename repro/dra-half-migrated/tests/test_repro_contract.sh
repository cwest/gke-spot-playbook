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

# Static contract for repro/dra-half-migrated. Needs no cluster, so CI runs it.
#
# Each scenario must:
#   - have an executable run.sh that pins every version (no floating tags),
#   - have a committed transcript.txt recorded by that run.sh,
#   - end its transcript with VERDICT lines, every one of which the README
#     table quotes verbatim (so the table cannot drift from the evidence).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCENARIOS=(r1-volcano-gang r2-kueue-mixed-node r3-hami-dra-claim-leak)
fail=0
err() { echo "FAIL: $*"; fail=1; }

[ -f "${ROOT}/README.md" ] || err "README.md missing"
[ -f "${ROOT}/lib/common.sh" ] || err "lib/common.sh missing"

# The kind node image is the one thing every scenario shares; pin it by digest.
if ! grep -qE '^KIND_NODE_IMAGE=.*@sha256:[0-9a-f]{64}' "${ROOT}/lib/common.sh" 2>/dev/null; then
  err "lib/common.sh must pin KIND_NODE_IMAGE by sha256 digest"
fi

for s in "${SCENARIOS[@]}"; do
  dir="${ROOT}/${s}"
  run="${dir}/run.sh"
  tr="${dir}/transcript.txt"
  if [ ! -x "${run}" ]; then err "${s}: run.sh missing or not executable"; continue; fi
  grep -q 'set -euo pipefail' "${run}" || err "${s}: run.sh must 'set -euo pipefail'"
  if grep -nE ':latest\b|--version[= ]+latest|@latest' "${run}" "${dir}"/*.yaml 2>/dev/null; then
    err "${s}: floating 'latest' reference"
  fi
  grep -qE '^[A-Z_]*VERSION[A-Z_]*=' "${run}" || err "${s}: run.sh must declare its pinned versions as *VERSION* variables"
  if [ ! -s "${tr}" ]; then err "${s}: transcript.txt missing or empty"; continue; fi
  verdicts="$(grep -E '^VERDICT ' "${tr}" || true)"
  [ -n "${verdicts}" ] || err "${s}: transcript has no VERDICT lines"
  while IFS= read -r v; do
    [ -z "${v}" ] && continue
    grep -qF -- "${v#VERDICT }" "${ROOT}/README.md" || err "${s}: README does not quote '${v}'"
  done <<<"${verdicts}"
done

if [ "${fail}" -ne 0 ]; then exit 1; fi
echo "ok: dra-half-migrated contract (${#SCENARIOS[@]} scenarios)"
