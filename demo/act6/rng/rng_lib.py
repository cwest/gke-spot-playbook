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

"""Pure helpers for the sampling-RNG-after-restore measurement (no cluster I/O)."""

import hashlib
import json

MODEL = "Qwen/Qwen2.5-3B-Instruct"
PROMPT = "Write one sentence about a lighthouse keeper who finds something unexpected."
SEED = 1234
REPS = 5

ROW_FIELDS = ["phase", "replica", "pod", "kind", "rep", "request_id", "sha256", "first80"]


def request_body(seed=None, top_k=None):
    """The exact /v1/completions body. No `seed` key unless one is given.

    top_k=None leaves the model's generation_config default in force (Qwen2.5:
    top_k=20, which routes sampling through FlashInfer); top_k=-1 disables it,
    which routes vLLM's V2 runner to its own Gumbel sampler.
    """
    body = {"model": MODEL, "prompt": PROMPT, "temperature": 1.0, "top_p": 1.0, "max_tokens": 64}
    if top_k is not None:
        body["top_k"] = top_k
    if seed is not None:
        body["seed"] = seed
    return body


ARMS = {
    "baseline": ("watch", "random,numpy,torch,torch.cuda"),
    "fix-cuda": ("1", "torch.cuda"),
    "fix-all": ("1", "random,numpy,torch,torch.cuda"),
}


def arm_env(arm):
    mode, targets = ARMS[arm]
    return {"RNG_RESEED_ON_RESTORE": mode, "RNG_RESEED_TARGETS": targets}


VLLM_ARGS = ["serve", MODEL, "--host", "0.0.0.0", "--port", "8000", "--max-model-len", "8192",
             "--gpu-memory-utilization", "0.5", "--enforce-eager"]


def vllm_args(seed=None):
    return VLLM_ARGS + (["--seed", str(seed)] if seed is not None else [])


def output_row(phase, replica, pod, kind, rep, text, request_id=None):
    return {
        "phase": phase, "replica": replica, "pod": pod, "kind": kind, "rep": rep,
        "request_id": request_id,
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
        "first80": text[:80].replace("\n", "\\n"),
    }


def _group(rows, phase, kind):
    return [r for r in rows if r["phase"] == phase and r["kind"] == kind]


def compare(rows, phase, kind):
    """Across replicas, per repeat index: one distinct output (MATCH) or one per replica (DIFFER)."""
    g = _group(rows, phase, kind)
    replicas = sorted({r["replica"] for r in g})
    if len(replicas) < 2:
        return {"verdict": "N/A", "replicas": len(replicas)}
    per_rep = {}
    for r in g:
        per_rep.setdefault(int(r["rep"]), set()).add(r["sha256"])
    distinct = {k: len(v) for k, v in sorted(per_rep.items())}
    within = {rep: len({r["sha256"] for r in g if r["replica"] == rep}) for rep in replicas}
    return {"verdict": _verdict(distinct, len(replicas)), "replicas": len(replicas), "distinct_per_rep": distinct,
            "distinct_within_replica": within}


def _verdict(distinct, n):
    if all(v == 1 for v in distinct.values()):
        return "MATCH"
    if all(v == n for v in distinct.values()):
        return "DIFFER"
    return "PARTIAL"


def compare_phases(rows, phases, kind):
    """Like compare(), but pools several phases (e.g. one cold replica per server --seed)."""
    g = [r for r in rows if r["phase"] in phases and r["kind"] == kind]
    replicas = {(r["phase"], r["replica"]) for r in g}
    per_rep = {}
    for r in g:
        per_rep.setdefault(int(r["rep"]), set()).add(r["sha256"])
    distinct = {k: len(v) for k, v in sorted(per_rep.items())}
    return {"replicas": len(replicas), "distinct_per_rep": distinct, "verdict": _verdict(distinct, len(replicas))}


def same_texts(rows, a, b, rep):
    """True when every replica of group a and group b produced the same output at this repeat."""
    hashes = {r["sha256"] for r in _group(rows, *a) + _group(rows, *b) if int(r["rep"]) == rep}
    return len(hashes) == 1


def probe_plan(reps=REPS, seed=SEED):
    plan = [{"kind": "unseeded", "rep": i, "body": request_body()} for i in range(1, reps + 1)]
    plan += [{"kind": "seeded", "rep": i, "body": request_body(seed)} for i in range(1, reps + 1)]
    plan += [{"kind": "unseeded-nofilter", "rep": i, "body": request_body(top_k=-1)} for i in range(1, reps + 1)]
    return plan


_PROBE = """
import json, time, urllib.request
PLAN = json.loads(%r)
for p in PLAN:
    req = urllib.request.Request("http://127.0.0.1:8000/v1/completions", data=json.dumps(p["body"]).encode(),
                                 headers={"Content-Type": "application/json"})
    t = time.time()
    with urllib.request.urlopen(req, timeout=120) as r:
        out = json.load(r)
    c = out["choices"][0]
    print(json.dumps({"kind": p["kind"], "rep": p["rep"], "text": c["text"], "id": out.get("id"),
                      "finish_reason": c.get("finish_reason"), "t": t}), flush=True)
"""


def probe_script(reps=REPS, seed=SEED):
    """Python run inside the vLLM container (`python3 -`): unseeded requests first, then the seeded control."""
    return _PROBE % json.dumps(probe_plan(reps, seed))


def parse_probe_output(text):
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            out.append(json.loads(line))
    return out
