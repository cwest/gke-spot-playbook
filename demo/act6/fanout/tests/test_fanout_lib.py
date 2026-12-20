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

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import fanout_lib as fl  # noqa: E402

T0 = "2026-12-20T04:00:00.000Z"


def ts(sec):
    return fl.iso(fl.parse_ts(T0) + sec)


def event(reason, message, at, obj="vllm-a", kind="Pod"):
    return {"reason": reason, "message": message, "lastTimestamp": at,
            "involvedObject": {"name": obj, "kind": kind}}


def test_parse_ts_accepts_k8s_and_fractional_forms():
    assert fl.parse_ts("2026-12-20T04:00:00Z") == fl.parse_ts("2026-12-20T04:00:00.000Z")
    assert fl.parse_ts("2026-12-20T04:00:01.500000Z") - fl.parse_ts(T0) == 1.5
    assert fl.parse_ts(None) is None


def test_event_time_prefers_microsecond_event_time():
    ev = {"eventTime": "2026-12-20T04:00:02.250000Z", "lastTimestamp": "2026-12-20T04:00:02Z"}
    assert fl.event_time(ev) - fl.parse_ts(T0) == 2.25
    assert fl.event_time({"firstTimestamp": "2026-12-20T04:00:03Z"}) - fl.parse_ts(T0) == 3


def test_pull_seconds_reads_kubelet_message():
    msg = ('Successfully pulled image "us-central1-docker.pkg.dev/p/r/vllm:v" in 4.012s '
           '(4.012s including waiting). Image size: 9110652559 bytes.')
    assert fl.pull_seconds(msg) == 4.012
    assert fl.pull_seconds('Successfully pulled image "x" in 3m58.1s (3m58.2s including waiting)') == 238.1
    assert fl.pull_seconds("Pulling image x") is None


def test_cold_markers_counts_each_startup_line():
    log = "\n".join([
        "INFO Initializing a V1 LLM engine (v0.27.1)",
        "INFO Loading weights took 7.9 seconds",
        "INFO Model loading took 5.79 GiB",
        "INFO init engine (profile, create kv cache, warmup model) took 13.5 seconds",
        "INFO Application startup complete.",
        "INFO 200 OK",
    ])
    assert fl.cold_markers(log) == 5
    assert fl.cold_markers("INFO 200 OK\nINFO GET /health") == 0


def test_parse_collector_spans_reads_debug_exporter_blocks():
    text = """
ScopeSpans #0
Span #0
    Trace ID       : 0af7651916cd43dd8448eb211c80319c
    Parent ID      :
    ID             : b7ad6b7169203331
    Name           : llm_request
Attributes:
     -> gen_ai.response.model: Str(Qwen/Qwen2.5-3B-Instruct)
     -> gen_ai.request.id: Str(cmpl-run1-vllm-a-2)
Span #1
    Trace ID       : 1111111111111111aaaaaaaaaaaaaaaa
    ID             : 00f067aa0ba902b7
    Name           : something_else
Attributes:
     -> gen_ai.request.id: Str(cmpl-zzz)
"""
    spans = fl.parse_collector_spans(text)
    assert spans[0] == {"trace_id": "0af7651916cd43dd8448eb211c80319c", "span_id": "b7ad6b7169203331",
                        "name": "llm_request", "request_id": "cmpl-run1-vllm-a-2"}
    assert fl.trace_for(spans, "run1-vllm-a-2") == "0af7651916cd43dd8448eb211c80319c"
    assert fl.trace_for(spans, "cmpl-zzz") is None  # only llm_request spans count
    assert fl.trace_for(spans, "missing") is None


def test_trace_for_matches_response_id_inside_internal_request_id():
    spans = [{"trace_id": "t1", "span_id": "s", "name": "llm_request", "request_id": "cmpl-abc123-0"}]
    assert fl.trace_for(spans, "cmpl-abc123") == "t1"


def pod_fixture(name="vllm-a", node="node-a"):
    return {
        "metadata": {"name": name, "creationTimestamp": ts(1)},
        "spec": {"nodeName": node},
        "status": {
            "podIP": "10.0.0.5",
            "conditions": [
                {"type": "PodScheduled", "status": "True", "lastTransitionTime": ts(70)},
                {"type": "Ready", "status": "True", "lastTransitionTime": ts(110)},
            ],
            "containerStatuses": [{"state": {"running": {"startedAt": ts(80)}}}],
        },
    }


def test_pod_row_derives_every_phase_relative_to_t0():
    pod = pod_fixture()
    events = [
        event("Pulling", 'Pulling image "img"', ts(72)),
        event("Pulled", 'Successfully pulled image "img" in 3.5s (3.5s including waiting)', ts(76)),
        event("GKEPodRestoring", "Successfully restored the pod from PodSnapshot act6-fanout/abc", ts(100)),
        event("Started", "Started container vllm", ts(80)),
    ]
    node = {"metadata": {"name": "node-a", "creationTimestamp": ts(20),
                         "labels": {"topology.kubernetes.io/zone": "us-central1-b"}},
            "status": {"conditions": [{"type": "Ready", "status": "True", "lastTransitionTime": ts(60)}]}}
    probe = {"pod": "vllm-a", "first_200": ts(112), "req1_id": "cmpl-1", "req2_id": "cmpl-r-vllm-a-2"}
    execd = {"etime_s": 900, "container_age_s": 45, "gvisor_checkpoint": "restore", "hostname": "vllm-a",
             "cpu_platform": "Intel Cascade Lake", "gvisor_wakeup": fl.parse_ts(ts(100))}
    spans = [{"trace_id": "aa", "span_id": "1", "name": "llm_request", "request_id": "cmpl-1"},
             {"trace_id": "bb", "span_id": "2", "name": "llm_request", "request_id": "cmpl-r-vllm-a-2"}]
    row = fl.pod_row(dict(experiment="E1", run_id="E1-n1-r1", n=1, rep=1, t0=T0), pod, events, node,
                     probe, execd, spans, logs="INFO 200 OK")
    assert row["node_ready_s"] == 60
    assert row["scheduled_s"] == 70
    assert row["pull_s"] == 3.5
    assert row["restored_s"] == 100
    assert row["ready_s"] == 110
    assert row["first_200_s"] == 112
    assert row["zone"] == "us-central1-b"
    assert row["restore_event"] is True
    assert row["cold_markers"] == 0
    assert row["etime_gt_age"] is True
    assert row["restored"] is True
    assert (row["trace1_id"], row["trace2_id"]) == ("aa", "bb")
    assert row["fresh_node"] is True


def test_pod_row_flags_a_silent_cold_start_and_failure_text():
    pod = pod_fixture()
    events = [event("FailedRestore", "restore failed: CPU feature mismatch (avx512_vnni)", ts(90))]
    probe = {"pod": "vllm-a", "first_200": ts(250), "req1_id": "x", "req2_id": "y"}
    execd = {"etime_s": 30, "container_age_s": 31, "gvisor_checkpoint": "", "hostname": "vllm-a"}
    row = fl.pod_row(dict(experiment="E2", run_id="r", n=2, rep=1, t0=T0), pod, events, None, probe, execd, [],
                     logs="Loading weights took 8s\nApplication startup complete.")
    assert row["restored"] is False
    assert row["cold_markers"] == 2
    assert row["etime_gt_age"] is False
    assert "CPU feature mismatch" in row["restore_failure"]
    assert row["node_ready_s"] is None


def test_pod_row_marks_prewarmed_node_as_not_fresh():
    pod = pod_fixture()
    node = {"metadata": {"name": "node-a", "creationTimestamp": ts(-600)},
            "status": {"conditions": [{"type": "Ready", "status": "True", "lastTransitionTime": ts(-540)}]}}
    row = fl.pod_row(dict(experiment="E3", run_id="r", n=4, rep=1, t0=T0), pod, [], node,
                     {"pod": "vllm-a", "first_200": ts(40)}, {}, [], logs="")
    assert row["fresh_node"] is False
    assert row["node_ready_s"] == -540


def test_pod_row_uses_in_sandbox_restore_wakeup_time():
    pod = pod_fixture()
    execd = {"etime_s": 900, "container_age_s": 45, "hostname": "vllm-a",
             "gvisor_checkpoint": "restore", "gvisor_wakeup": fl.parse_ts(ts(95))}
    events = [event("GKEPodSnapshotting", "Successfully restored the pod from PodSnapshot act6-fanout/abc", ts(130))]
    row = fl.pod_row(dict(experiment="E1", run_id="r", n=1, rep=1, t0=T0), pod, events, None,
                     {"pod": "vllm-a", "first_200": ts(112)}, execd, [], logs="")
    assert row["restored_s"] == 95          # sandbox resumed (gVisor restore signal)
    assert row["restore_event_s"] == 130    # GKE emits its event after the Pod is already Ready
    assert row["restored"] is True


def test_parse_checkpoint_log():
    assert fl.parse_checkpoint_log("1797741868.123 restore\n") == (1797741868.123, "restore")
    assert fl.parse_checkpoint_log("") == (None, None)
    assert fl.parse_checkpoint_log("1797741868.5 error:[Errno 2]\n") == (1797741868.5, "error:[Errno 2]")


def rows_for(exp, n, values):
    return [{"experiment": exp, "n": n, "run_id": f"{exp}-n{n}-r{i // n + 1}", "ready_s": r, "first_200_s": f,
             "restored": ok} for i, (r, f, ok) in enumerate(values)]


def test_summarize_reports_p50_and_max_per_experiment_and_n():
    rows = rows_for("E2", 2, [(100, 102, True), (110, 113, True), (90, 91, True), (130, 140, True)])
    rows += rows_for("E1", 1, [(80, 81, True)])
    out = {(s["experiment"], s["n"]): s for s in fl.summarize(rows)}
    e2 = out[("E2", 2)]
    assert e2["pods"] == 4 and e2["runs"] == 2
    assert e2["ready_p50_s"] == 105.0 and e2["ready_max_s"] == 130
    assert e2["first_200_p50_s"] == 107.5 and e2["first_200_max_s"] == 140
    assert e2["restored_pods"] == 4
    assert out[("E1", 1)]["ready_p50_s"] == 80


def test_summarize_ignores_missing_first_200_but_counts_the_pod():
    rows = rows_for("E2", 2, [(100, None, False), (110, 113, True)])
    s = fl.summarize(rows)[0]
    assert s["pods"] == 2 and s["restored_pods"] == 1
    assert s["first_200_p50_s"] == 113


def test_collisions_per_state_class():
    rows = [
        {"run_id": "r1", "experiment": "E2", "n": 2, "pod": "a", "hostname": "a", "pod_ip": "10.0.0.1",
         "req1_id": "cmpl-1", "req2_id": "cmpl-r1-a-2", "trace1_id": "T1", "trace2_id": "T2",
         "gvisor_checkpoint": "restore", "etime_s": 900, "container_age_s": 40, "container_started_s": 100},
        # Started 30 s later and probed 5 s later: same origin process start (100+40-900 == 130+15-905).
        {"run_id": "r1", "experiment": "E2", "n": 2, "pod": "b", "hostname": "b", "pod_ip": "10.0.0.2",
         "req1_id": "cmpl-9", "req2_id": "cmpl-r1-b-2", "trace1_id": "T1", "trace2_id": "T2",
         "gvisor_checkpoint": "restore", "etime_s": 905, "container_age_s": 15, "container_started_s": 130},
    ]
    out = {c["state_class"]: c for c in fl.collisions(rows)}
    assert out["hostname"]["collided"] is False
    assert out["pod_ip"]["collided"] is False
    assert out["request_id"]["collided"] is False and out["request_id"]["distinct"] == 2
    assert out["otel_trace_id_first_request"]["collided"] is True
    assert out["otel_trace_id_first_request"]["distinct"] == 1
    assert out["otel_trace_id_second_request"]["collided"] is True
    assert "gvisor_checkpoint" not in out  # a restore signal, identical by design, not clone state
    assert out["process_start_time"]["collided"] is True
    assert out["process_start_time"]["values"] == "origin spread 0.0 s"


def test_process_start_time_distinct_for_independent_cold_starts():
    rows = [
        {"run_id": "r", "experiment": "E2", "n": 2, "pod": "a", "etime_s": 50, "container_age_s": 50,
         "container_started_s": 100},
        {"run_id": "r", "experiment": "E2", "n": 2, "pod": "b", "etime_s": 50, "container_age_s": 50,
         "container_started_s": 160},
    ]
    out = {c["state_class"]: c for c in fl.collisions(rows)}
    assert out["process_start_time"]["collided"] is False


def test_collisions_skip_classes_with_no_values():
    rows = [{"run_id": "r1", "experiment": "E1", "n": 1, "pod": "a", "hostname": "a", "pod_ip": "1",
             "trace1_id": None, "trace2_id": None}]
    out = {c["state_class"]: c for c in fl.collisions(rows)}
    assert "otel_trace_id_first_request" not in out
    assert out["hostname"]["total"] == 1


def test_snapshot_ready_at_reads_the_live_ready_condition():
    # Shape observed on GKE 1.37.3 (PodSnapshot status, act6-fanout E0).
    snap = {"status": {"conditions": [
        {"lastTransitionTime": "2026-12-20T04:34:04Z", "reason": "Succeeded", "status": "True", "type": "Checkpoint"},
        {"lastTransitionTime": "2026-12-20T04:34:54Z", "reason": "Succeeded", "status": "True",
         "type": "StorageReplicated"},
        {"lastTransitionTime": "2026-12-20T04:34:54Z", "reason": "AllSnapshotsAvailable", "status": "True",
         "type": "Ready"}]}}
    assert fl.snapshot_ready_at(snap) == fl.parse_ts("2026-12-20T04:34:54Z")
    pending = {"status": {"conditions": [{"type": "Checkpoint", "status": "True", "reason": "Succeeded",
                                          "lastTransitionTime": "2026-12-20T04:34:04Z"}]}}
    assert fl.snapshot_ready_at(pending) is None
    assert fl.snapshot_ready_at({}) is None


def test_node_cost_prefers_gce_instance_creation_time():
    # The VM bills from instance creation, ~1 min before the Node object registers.
    lifetimes = [{"node": "n1", "run_id": "r", "created": ts(60), "gce_created": ts(0), "deleted": ts(3600)}]
    assert fl.node_cost(lifetimes, hourly_usd=1.0)[0]["seconds"] == 3600


def test_node_cost_uses_lifetime_and_rate():
    lifetimes = [{"node": "n1", "run_id": "r", "created": ts(0), "deleted": ts(3600)},
                 {"node": "n2", "run_id": "r", "created": ts(0), "deleted": ts(1800)}]
    rows = fl.node_cost(lifetimes, hourly_usd=0.5)
    assert [r["seconds"] for r in rows] == [3600, 1800]
    assert [r["usd"] for r in rows] == [0.5, 0.25]


def test_node_cost_prices_each_node_at_its_region_rate():
    lifetimes = [{"node": "n1", "run_id": "r", "zone": "us-central1-a", "created": ts(0), "deleted": ts(3600)},
                 {"node": "n2", "run_id": "r", "zone": "europe-west1-b", "created": ts(0), "deleted": ts(3600)}]
    rows = fl.node_cost(lifetimes, hourly_usd=0.5, by_region={"europe-west1": 0.75})
    assert [r["usd"] for r in rows] == [0.5, 0.75]
    assert [r["usd_per_hour"] for r in rows] == [0.5, 0.75]


def test_parse_region_rates():
    assert fl.parse_region_rates("") == {}
    assert fl.parse_region_rates("europe-west1=0.534376,us-east4=0.6") == {"europe-west1": 0.534376, "us-east4": 0.6}


def test_collisions_keep_retried_attempts_of_one_run_id_apart():
    # Two attempts reused run_id E4-r1-up (the first one hit a stockout). Each
    # attempt is its own Deployment rollout; IPs may repeat across them.
    base = {"run_id": "E4-r1-up", "experiment": "E4-up", "n": 2}
    rows = [dict(base, t0="2026-12-20T10:58:08.001Z", pod="a", pod_ip="10.48.1.4"),
            dict(base, t0="2026-12-20T10:58:08.001Z", pod="b", pod_ip="10.48.2.4"),
            dict(base, t0="2026-12-20T11:31:48.157Z", pod="c", pod_ip="10.48.1.4"),
            dict(base, t0="2026-12-20T11:31:48.157Z", pod="d", pod_ip="10.48.2.4")]
    ips = [c for c in fl.collisions(rows) if c["state_class"] == "pod_ip"]
    assert len(ips) == 2
    assert all(c["collided"] is False and c["total"] == 2 for c in ips)
    assert [c["run_id"] for c in ips] == ["E4-r1-up", "E4-r1-up@2026-12-20T11:31:48.157Z"]
