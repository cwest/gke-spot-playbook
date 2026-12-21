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

import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import rng_lib as rl  # noqa: E402


def test_unseeded_body_has_exact_fields_and_no_seed():
    body = rl.request_body()
    assert body == {"model": rl.MODEL, "prompt": rl.PROMPT, "temperature": 1.0, "top_p": 1.0, "max_tokens": 64}
    assert "seed" not in body


def test_seeded_body_adds_only_the_seed():
    body = rl.request_body(seed=1234)
    assert body.pop("seed") == 1234
    assert body == rl.request_body()


def test_output_row_hashes_full_text_and_keeps_first_80_chars():
    text = "x" * 50 + "\n" + "y" * 100
    row = rl.output_row(phase="restore", replica="clone-a", pod="vllm-1", kind="unseeded", rep=1, text=text)
    assert row["sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert row["first80"] == (text[:80]).replace("\n", "\\n")
    assert len(row["first80"].replace("\\n", "\n")) == 80
    assert (row["phase"], row["replica"], row["pod"], row["kind"], row["rep"]) == (
        "restore", "clone-a", "vllm-1", "unseeded", 1)


def rows(phase, kind, table):
    """table: {replica: [text_rep1, text_rep2, ...]}"""
    out = []
    for replica, texts in table.items():
        for i, t in enumerate(texts, start=1):
            out.append(rl.output_row(phase=phase, replica=replica, pod=replica, kind=kind, rep=i, text=t))
    return out


def test_compare_reports_match_when_every_rep_is_identical_across_replicas():
    r = rows("restore", "unseeded", {"a": ["p", "q"], "b": ["p", "q"], "c": ["p", "q"]})
    c = rl.compare(r, "restore", "unseeded")
    assert c["verdict"] == "MATCH"
    assert c["replicas"] == 3
    assert c["distinct_per_rep"] == {1: 1, 2: 1}
    # Repeats inside one replica differ: the generator advances between requests.
    assert c["distinct_within_replica"] == {"a": 2, "b": 2, "c": 2}


def test_compare_reports_differ_when_every_rep_is_distinct_across_replicas():
    r = rows("cold", "unseeded", {"a": ["p1", "p2"], "b": ["q1", "q2"]})
    c = rl.compare(r, "cold", "unseeded")
    assert c["verdict"] == "DIFFER"
    assert c["distinct_per_rep"] == {1: 2, 2: 2}


def test_compare_reports_partial_for_a_mix():
    r = rows("restore", "unseeded", {"a": ["p", "q"], "b": ["p", "z"]})
    assert rl.compare(r, "restore", "unseeded")["verdict"] == "PARTIAL"


def test_compare_ignores_other_phases_and_kinds():
    r = rows("restore", "unseeded", {"a": ["p"], "b": ["p"]}) + rows("restore", "seeded", {"a": ["s"], "b": ["t"]}) \
        + rows("cold", "unseeded", {"x": ["u"], "y": ["v"]})
    assert rl.compare(r, "restore", "unseeded")["verdict"] == "MATCH"
    assert rl.compare(r, "restore", "seeded")["verdict"] == "DIFFER"


def test_compare_needs_two_replicas():
    r = rows("restore", "unseeded", {"a": ["p"]})
    assert rl.compare(r, "restore", "unseeded")["verdict"] == "N/A"


def test_cross_phase_first_rep_compares_two_groups():
    r = rows("restore", "unseeded", {"a": ["p", "q"]}) + rows("cold", "unseeded", {"x": ["p", "z"]})
    assert rl.same_texts(r, ("restore", "unseeded"), ("cold", "unseeded"), rep=1) is True
    assert rl.same_texts(r, ("restore", "unseeded"), ("cold", "unseeded"), rep=2) is False


def test_parse_probe_output_reads_json_lines_and_skips_noise():
    out = "warning: something\n" + json.dumps({"kind": "unseeded", "rep": 1, "text": "hi", "id": "cmpl-1"}) + "\n\n"
    recs = rl.parse_probe_output(out)
    assert recs == [{"kind": "unseeded", "rep": 1, "text": "hi", "id": "cmpl-1"}]


def test_probe_script_sends_unseeded_reps_before_the_seeded_control():
    script = rl.probe_script(reps=5, seed=1234)
    # The script is executed inside the vLLM container by `python3 -`.
    compile(script, "<probe>", "exec")
    plan = rl.probe_plan(reps=5, seed=1234)
    assert [p["kind"] for p in plan] == ["unseeded"] * 5 + ["seeded"] * 5 + ["unseeded-nofilter"] * 5
    assert all("seed" not in p["body"] for p in plan[:5])
    assert all(p["body"]["seed"] == 1234 for p in plan[5:10])
    assert json.dumps(plan) in script


def test_nofilter_body_disables_the_model_default_top_k_and_has_no_seed():
    body = rl.request_body(top_k=-1)
    assert body.pop("top_k") == -1
    assert body == rl.request_body()
    plan = rl.probe_plan(reps=2)
    assert [p["body"] for p in plan if p["kind"] == "unseeded-nofilter"] == [rl.request_body(top_k=-1)] * 2


def test_arm_env_sets_mode_and_targets():
    assert rl.arm_env("baseline") == {"RNG_RESEED_ON_RESTORE": "watch", "RNG_RESEED_TARGETS": "random,numpy,torch,torch.cuda"}
    assert rl.arm_env("fix-cuda") == {"RNG_RESEED_ON_RESTORE": "1", "RNG_RESEED_TARGETS": "torch.cuda"}
    assert rl.arm_env("fix-all") == {"RNG_RESEED_ON_RESTORE": "1", "RNG_RESEED_TARGETS": "random,numpy,torch,torch.cuda"}


def test_cold_args_append_a_seed_only_when_given():
    base = rl.vllm_args()
    assert "--seed" not in base
    assert rl.vllm_args(seed=77) == base + ["--seed", "77"]


def test_compare_phases_pools_single_replica_arms_per_rep():
    r = rows("cold-seed1", "unseeded", {"s1": ["p", "q"]}) + rows("cold-seed2", "unseeded", {"s2": ["x", "q"]})
    c = rl.compare_phases(r, ["cold-seed1", "cold-seed2"], "unseeded")
    assert c == {"replicas": 2, "distinct_per_rep": {1: 2, 2: 1}, "verdict": "PARTIAL"}
    r2 = rows("cold-seed1", "seeded", {"s1": ["s"]}) + rows("cold-seed2", "seeded", {"s2": ["s"]})
    assert rl.compare_phases(r2, ["cold-seed1", "cold-seed2"], "seeded")["verdict"] == "MATCH"
