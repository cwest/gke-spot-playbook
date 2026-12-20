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

# Delete ResourceClaims that nothing will ever use: no Pod references them, no
# Pod holds a reservation on them, nothing owns them, and they are older than
# a grace period well above the HAMi-DRA webhook's 10s admission timeout.
#
# This is the workaround for Project-HAMi/HAMi-DRA#260 (claims left behind by
# rejected generateName pods). It is deliberately conservative: a claim that a
# user created by hand and has not attached to a pod yet also matches, so run
# it only in namespaces where every claim comes from the webhook, or narrow it
# with --name-suffix (HAMi names its NVIDIA claims <ns>-<x>-<container>-nvidia).
#
# Usage: sweep-orphan-claims.sh -n NAMESPACE [--grace SECONDS] [--name-suffix S] [--dry-run]
set -euo pipefail

ns=""
grace=60
suffix=""
dry_run=0
while [ $# -gt 0 ]; do
  case "$1" in
    -n) ns="$2"; shift 2 ;;
    --grace) grace="$2"; shift 2 ;;
    --name-suffix) suffix="$2"; shift 2 ;;
    --dry-run) dry_run=1; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
[ -n "${ns}" ] || { echo "usage: $0 -n NAMESPACE [--grace SECONDS] [--name-suffix S] [--dry-run]" >&2; exit 2; }

# Claims any Pod in the namespace names, directly or through a template.
referenced="$(kubectl -n "${ns}" get pods -o jsonpath='{range .items[*]}{range .spec.resourceClaims[*]}{.resourceClaimName}{"\n"}{end}{range .status.resourceClaimStatuses[*]}{.resourceClaimName}{"\n"}{end}{end}' | sort -u)"

now="$(date -u +%s)"
deleted=0
# name, creation time, reservedFor count, ownerReferences count
while IFS=$'\t' read -r name created reserved owners; do
  [ -z "${name}" ] && continue
  if [ -n "${suffix}" ] && [[ "${name}" != *"${suffix}" ]]; then continue; fi
  if grep -qxF -- "${name}" <<<"${referenced}"; then continue; fi
  if [ -n "${reserved}" ] || [ -n "${owners}" ]; then continue; fi
  if date -j >/dev/null 2>&1; then
    born="$(date -j -u -f '%Y-%m-%dT%H:%M:%SZ' "${created}" +%s)"
  else
    born="$(date -u -d "${created}" +%s)"
  fi
  age=$((now - born))
  if [ "${age}" -lt "${grace}" ]; then continue; fi
  if [ "${dry_run}" -eq 1 ]; then
    echo "would delete resourceclaim/${name} (age ${age}s, unreferenced)"
  else
    echo "deleting resourceclaim/${name} (age ${age}s, unreferenced)"
    kubectl -n "${ns}" delete resourceclaim "${name}" --wait=false >/dev/null
  fi
  deleted=$((deleted + 1))
done < <(kubectl -n "${ns}" get resourceclaims -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.metadata.creationTimestamp}{"\t"}{.status.reservedFor[*].name}{"\t"}{.metadata.ownerReferences[*].name}{"\n"}{end}')

echo "orphaned claims swept in ${ns}: ${deleted}"
