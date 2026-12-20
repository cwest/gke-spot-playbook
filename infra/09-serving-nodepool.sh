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

# 09-serving-nodepool.sh — create the version-pinned gVisor GPU spot node pool
# for LLM serving with Pod snapshots (Act 6). Requires snapshot-enabled cluster
# (see infra/serving/snapshot-storage.md for the WI-first ordering).
#
# Image streaming is on for the pool. Without it a fresh spot node downloads the
# whole 9.1 GB vLLM image before the snapshot restore can start, which was the
# largest term in Act 6's cross-zone reclaim (Beat 4). Streaming needs the image
# in Artifact Registry in the nodes' region or on Docker Hub, and the image must
# have no duplicate layers (Beat 6 in demo/act6/runbook.md flattens it).
#
# Environment:
#   MAX_NODES        autoscaling ceiling (default 5: Beat 6 fans out 0->4 and
#                    keeps one spare node for a reclaim replacement)
#   RESOURCE_LABELS  optional GCE resource labels for the pool's VMs, e.g.
#                    prototype=vllm-fanout, so billing can attribute them
#   NODE_LOCATIONS   optional comma-separated zones; default is every zone in
#                    REGION that offers nvidia-l4
set -euo pipefail
# shellcheck disable=SC1091
source "$(dirname "$0")/lib/common.sh"
spotdemo::init

spotdemo::require gcloud

CLUSTER="${CLUSTER:-spot-demo}"
REGION="${REGION:?REGION must be set (sourced from out/cluster-config.env)}"
MAX_NODES="${MAX_NODES:-5}"
RESOURCE_LABELS="${RESOURCE_LABELS:-}"
POOL=l4-gvisor-spot

# Multi-zone node locations improve spot obtainability (spike observed
# g2/L4 on-demand region-stockout while spot had capacity). By default the pool
# spans every zone in REGION that offers L4s; NODE_LOCATIONS overrides that.
if [[ -z "${NODE_LOCATIONS:-}" ]]; then
  NODE_LOCATIONS=$(gcloud compute accelerator-types list --project "${PROJECT}" \
    --filter="name=nvidia-l4" --format='csv[no-heading](name,zone)' |
    awk -F, -v r="${REGION}-" '$1 == "nvidia-l4" && index($2, r) == 1 { print $2 }' |
    sort -u | paste -sd, -)
fi
if [[ -z "${NODE_LOCATIONS}" ]]; then
  spotdemo::log "no zone in ${REGION} offers nvidia-l4; pick another REGION or set NODE_LOCATIONS"
  exit 1
fi

spotdemo::log "checking spot L4 quota in ${REGION} covers ${MAX_NODES} GPUs"
# `regions describe` has no --filter; flatten to one CSV row per quota and pick
# the metric out here.
quota=$(gcloud compute regions describe "${REGION}" --project "${PROJECT}" \
  --flatten=quotas --format='csv[no-heading](quotas.metric,quotas.limit,quotas.usage)' |
  awk -F, '$1 == "PREEMPTIBLE_NVIDIA_L4_GPUS" { print $2, $3 }')
read -r quota_limit quota_usage <<<"${quota:-0 0}"
headroom=$(( ${quota_limit%.*} - ${quota_usage%.*} ))
if (( headroom < MAX_NODES )); then
  spotdemo::log "PREEMPTIBLE_NVIDIA_L4_GPUS in ${REGION}: limit ${quota_limit}, in use ${quota_usage}; need ${MAX_NODES} free, have ${headroom}"
  spotdemo::log "lower MAX_NODES or request a quota increase before creating ${POOL}"
  exit 1
fi
echo "  PREEMPTIBLE_NVIDIA_L4_GPUS: limit ${quota_limit}, in use ${quota_usage}, headroom ${headroom} >= ${MAX_NODES}"

streaming=$(gcloud container clusters describe "${CLUSTER}" \
  --region "${REGION}" --project "${PROJECT}" \
  --format='value(nodePoolDefaults.nodeConfigDefaults.gcfsConfig.enabled)')
if [[ "${streaming}" != "True" ]]; then
  spotdemo::log "WARNING: Image streaming is off at the cluster level on ${CLUSTER}."
  spotdemo::log "  ${POOL} turns it on for itself below. To cover the other pools, run:"
  spotdemo::log "  gcloud container clusters update ${CLUSTER} --region ${REGION} --enable-image-streaming"
fi

label_args=()
if [[ -n "${RESOURCE_LABELS}" ]]; then
  label_args=(--labels "${RESOURCE_LABELS}")
fi

if ! spotdemo::exists gcloud container node-pools describe "${POOL}" \
  --cluster "${CLUSTER}" --region "${REGION}" --project "${PROJECT}"; then
  spotdemo::log "creating ${POOL} node pool (g2-standard-8, 1x nvidia-l4, gvisor, spot, image streaming, 0..${MAX_NODES})"
  gcloud container node-pools create "${POOL}" \
    --cluster "${CLUSTER}" --region "${REGION}" --project "${PROJECT}" \
    --node-locations "${NODE_LOCATIONS}" \
    --machine-type g2-standard-8 \
    --accelerator type=nvidia-l4,count=1,gpu-driver-version=latest \
    --spot --sandbox type=gvisor \
    --enable-image-streaming \
    ${label_args[@]+"${label_args[@]}"} \
    --num-nodes 0 --enable-autoscaling --min-nodes 0 --max-nodes "${MAX_NODES}"
else
  spotdemo::log "${POOL} already exists; converging Image streaming and the ${MAX_NODES}-node ceiling"
  gcloud container node-pools update "${POOL}" \
    --cluster "${CLUSTER}" --region "${REGION}" --project "${PROJECT}" \
    --enable-image-streaming
  gcloud container node-pools update "${POOL}" \
    --cluster "${CLUSTER}" --region "${REGION}" --project "${PROJECT}" \
    --enable-autoscaling --min-nodes 0 --max-nodes "${MAX_NODES}"
fi

spotdemo::log "recording GKE version + GPU driver for restore-matching"
GKE_VERSION=$(gcloud container clusters describe "${CLUSTER}" \
  --region "${REGION}" --project "${PROJECT}" \
  --format='value(currentMasterVersion)')
echo "  GKE version: ${GKE_VERSION}"
echo "  GPU driver:  latest (580.x / CUDA 13-capable; required for vllm-openai:latest)"
echo ""
echo "Pod snapshots persist in GCS independent of node lifetime, so restore survives preemption."
